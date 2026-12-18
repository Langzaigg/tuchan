import asyncio
import base64
import copy
import importlib
import io
import json
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image


def load_openai_func():
    """加载真实 openai_func，避免启动 NoneBot 与工具注册表。"""
    name = "_naturel_stream_fixture"
    package = types.ModuleType(name)
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "ATRI" / "plugins" / "nonebot_plugin_naturel_gpt")]
    llm_tools = types.ModuleType(f"{name}.llm_tools")
    llm_tools.execute_tool = Mock()
    llm_tools.get_tool_schemas = Mock(return_value=[])
    stubs = {
        "logger": {"logger": Mock()},
        "llm_tools": llm_tools,
    }
    modules = {name: package, f"{name}.llm_tools": llm_tools}
    for part, fields in stubs.items():
        key = f"{name}.{part}"
        if key not in modules:
            modules[key] = types.ModuleType(key)
            vars(modules[key]).update(fields)
    patcher = patch.dict(sys.modules, modules)
    patcher.start()  # 常驻：函数体内有延迟 import
    return importlib.import_module(f"{name}.openai_func")


of = load_openai_func()


def make_generator(timeout: float = 180.0):
    tg = object.__new__(of.TextGenerator)
    tg._completion_kwargs = lambda *a, **k: {"timeout": timeout, "model": "test"}
    return tg


def chunk(*, reasoning="", content="", tool_calls=None):
    delta = {}
    if reasoning:
        delta["reasoning_content"] = reasoning
    if content:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = tool_calls
    return {"choices": [{"delta": delta, "index": 0}]}


def scripted_stream(schedule):
    """schedule: [(delay_before_yield, chunk), ...]，播完即 StopAsyncIteration。"""
    async def gen():
        for delay, item in schedule:
            await asyncio.sleep(delay)
            yield item
    return gen


class ProviderHeaderTests(unittest.IsolatedAsyncioTestCase):
    base = "https://API.CommandCode.ai:443/provider/v1"

    def test_exact_hosts_and_fallback_session(self):
        token = of._CURRENT_CHAT_KEY.set("")
        self.addCleanup(of._CURRENT_CHAT_KEY.reset, token)
        headers = of._build_provider_headers(self.base)
        self.assertEqual(headers, of._build_provider_headers(self.base))
        self.assertRegex(headers["CommandCode-Session-Id"], r"^atri-[a-f0-9]{32}$")
        self.assertNotIn("x-opencode-session", headers)
        for base in ("https://notcommandcode.ai", "https://opencode.ai.example",
                     "https://commandcode.ai@example.com/opencode.ai", "https://[", ""):
            self.assertEqual(of._build_provider_headers(base), {"User-Agent": of._USER_AGENT})

    async def test_concurrent_chats_stream_nonstream_and_native(self):
        import httpx

        requests = []
        client = httpx.AsyncClient

        def handle(request):
            requests.append((of._CURRENT_CHAT_KEY.get(), request))
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
            if json.loads(request.content).get("stream"):
                return httpx.Response(200, text="data: [DONE]\n\n")
            return httpx.Response(200, json={})

        async def conversation(key):
            tg = make_generator()
            tg._current_chat_key = key
            await asyncio.sleep(0)
            args = {"base_url": self.base, "api_key": "test", "model": "test",
                    "messages": [{"role": "user", "content": "test"}]}
            await tg._request_openai_compatible(args)
            async for _ in tg._stream_iter_openai(args):
                pass
            await tg._request_anthropic(args)
            go = of._build_provider_headers("https://opencode.ai/zen/go/v1")
            self.assertNotIn("CommandCode-Session-Id", go)
            return go["x-opencode-session"]

        with patch.object(httpx, "AsyncClient", side_effect=lambda **kw: client(
                transport=httpx.MockTransport(handle), **kw)):
            keys = ("group_123", "private_123")
            ids = dict(zip(keys, await asyncio.gather(*(conversation(key) for key in keys))))
        self.assertNotEqual(*ids.values())
        self.assertEqual(len(requests), 6)
        for key, request in requests:
            self.assertEqual(request.headers["CommandCode-Session-Id"], ids[key])
            self.assertNotIn("x-opencode-session", request.headers)
            self.assertNotIn(key, ids[key])
            self.assertEqual(request.headers["User-Agent"], of._USER_AGENT)


class StreamTimeoutTests(unittest.IsolatedAsyncioTestCase):
    def test_timeout_diagnostic_omits_credentials(self):
        diag = of._first_token_diag(
            {"proxy": "http://user:private@localhost:1234"},
            {"url": "https://user:private@example.test/private?key=private"},
            time.monotonic(),
        )
        self.assertIn("host=example.test", diag)
        self.assertNotIn("private", diag)

    async def test_first_token_timeout(self):
        """首 token 30s（测试时缩到 0.2s）无任何 chunk → FirstTokenTimeoutError。"""
        tg = make_generator()
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([(1.0, chunk(content="晚"))])()
        with patch.object(of, "FIRST_TOKEN_TIMEOUT_SECONDS", 0.2):
            t0 = time.monotonic()
            with self.assertRaises(of.FirstTokenTimeoutError):
                await tg._stream_once([], "chat", None, None, None)
        self.assertLess(time.monotonic() - t0, 0.8)

    async def test_think_phase_timeout(self):
        """只有 reasoning 没有正文，累计超过 profile timeout → ThinkPhaseTimeoutError。"""
        tg = make_generator(timeout=0.4)
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([
            (0.0, chunk(reasoning="想")),
            (0.6, chunk(reasoning="还在想")),
            (0.6, chunk(content="晚")),
        ])()
        with self.assertRaises(of.ThinkPhaseTimeoutError):
            await tg._stream_once([], "chat", None, None, None)

    async def test_content_start_stops_the_clock(self):
        """正文开始输出后停表：后续流再慢也不计超时，正常完成。"""
        tg = make_generator(timeout=0.5)
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([
            (0.0, chunk(reasoning="想")),
            (0.3, chunk(content="第一句")),   # 0.3s 正文开始，停表
            (0.8, chunk(content="，第二句")),  # 已超 0.5s 保底，但不应超时
        ])()
        text, tool_calls, reasoning = await tg._stream_once([], "chat", None, None, None)
        self.assertEqual(text, "第一句，第二句")
        self.assertEqual(reasoning, "想")

    async def test_tool_calls_count_as_output(self):
        """tool_calls 增量同样视为输出开始（纯工具轮无正文也不超时）。"""
        tg = make_generator(timeout=0.5)
        tc = [{"index": 0, "id": "call_1", "type": "function",
               "function": {"name": "f", "arguments": "{}"}}]
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([
            (0.0, chunk(reasoning="想")),
            (0.3, chunk(tool_calls=tc)),
            (0.8, chunk(tool_calls=tc)),
        ])()
        text, tool_calls, reasoning = await tg._stream_once([], "chat", None, None, None)
        self.assertEqual(text, "")
        self.assertEqual(len(tool_calls), 1)

    async def test_normal_fast_stream(self):
        """正常快速流式：不触发任何超时，内容完整。"""
        tg = make_generator()
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([
            (0.0, chunk(content="你")),
            (0.05, chunk(content="好")),
        ])()
        text, _, _ = await tg._stream_once([], "chat", None, None, None)
        self.assertEqual(text, "你好")

    async def test_first_token_retry_budget_override(self):
        """重试时经 request_state 放宽首 token 预算：默认预算会超时，放宽后成功。"""
        tg = make_generator()
        tg._stream_iter_openai = lambda kwargs, sink=None: scripted_stream([
            (0.4, chunk(content="来了")),
        ])()
        with patch.object(of, "FIRST_TOKEN_TIMEOUT_SECONDS", 0.2):
            # 默认 0.2s 预算 → 超时
            with self.assertRaises(of.FirstTokenTimeoutError):
                await tg._stream_once([], "chat", None, None, None, request_state={})
            # 重试放宽到 0.6s → 成功
            state = {"_first_token_timeout": 0.6}
            text, _, _ = await tg._stream_once([], "chat", None, None, None, request_state=state)
            self.assertEqual(text, "来了")


class ImageFormatRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        package = of.__package__
        tools = types.ModuleType(f"{package}.llm_tool_plugins")
        tools.anima_generate = types.SimpleNamespace(current_send_context=lambda: {})
        tools.external_draw = types.SimpleNamespace(is_enabled=lambda: False)
        self.enterContext(patch.dict(sys.modules, {
            tools.__name__: tools,
            f"{package}.config": types.SimpleNamespace(config=types.SimpleNamespace()),
        }))
        self.image_cache = importlib.import_module(f"{package}.image_cache")
        self.enterContext(patch.object(self.image_cache, "_provider_failed_images", {}))
        with io.BytesIO() as image:
            Image.new("RGB", (4, 4), "red").save(image, "GIF")
            self.gif = "data:image/gif;base64," + base64.b64encode(image.getvalue()).decode("ascii")

    async def request_with_image_error(self, image_url, failures=1, stream=False):
        generator = object.__new__(of.TextGenerator)
        generator.init(["test"], {"model": "test", "enable_stream": stream})
        prompt = [
            {"role": "user", "content": [
                {"type": "text", "text": "前文 [图片1]"},
                {"type": "image_url", "image_url": {"url": image_url, "detail": "low"}},
            ]},
            {"role": "user", "content": "继续刚才的话题"},
        ]
        message = (
            "messages[0].content[1]: An image is taken as a public https URL, or inline as a base64 "
            "data URL of a PNG, JPEG or WebP: data:image/png;base64,..., data:image/jpeg;base64,... "
            "or data:image/webp;base64,..."
        )
        error = json.dumps({"error": {"message": json.dumps({"error": {"message": message}})}})
        requests = []

        def record_request(kwargs):
            requests.append(kwargs["messages"][0]["content"])
            if len(requests) <= failures:
                raise RuntimeError(f"HTTP 400: {error}")

        async def stream_api(kwargs, sink=None):
            record_request(kwargs)
            yield chunk(content="继续聊。")

        async def complete_api(kwargs):
            record_request(kwargs)
            return {"choices": [{"message": {"content": "继续聊。"}}]}

        generator._stream_iter_openai = stream_api
        generator._request_openai_compatible = complete_api
        on_reply_complete = AsyncMock()
        reply, success, _, _ = await generator.stream_response(prompt, on_reply_complete=on_reply_complete)
        self.assertTrue(success)
        self.assertEqual(reply, "继续聊。")
        on_reply_complete.assert_awaited_once()
        self.assertEqual(prompt[0]["content"][1]["image_url"]["url"], image_url)
        return requests

    async def test_inline_gif_is_reencoded_in_place(self):
        original, retried = await self.request_with_image_error(self.gif, stream=True)
        self.assertEqual(retried[0], original[0])
        image = retried[1]["image_url"]
        self.assertEqual(image["detail"], "low")
        self.assertTrue(image["url"].startswith("data:image/jpeg;base64,"))
        with Image.open(io.BytesIO(base64.b64decode(image["url"].split(",", 1)[1]))) as decoded:
            self.assertEqual((decoded.format, decoded.size), ("JPEG", (4, 4)))

    async def test_public_url_is_retried_inline(self):
        url = "https://example.test/photo.gif"
        with patch.object(self.image_cache, "resolve_url", AsyncMock(return_value=self.gif)) as resolve:
            _, retried = await self.request_with_image_error(url)
        resolve.assert_awaited_once_with(url, force_base64=True)
        self.assertTrue(retried[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    async def test_unreadable_image_falls_back_to_text(self):
        _, retried = await self.request_with_image_error("data:image/jpeg;base64,invalid!")
        self.assertEqual(retried, "前文 [图片1]")

    async def test_second_format_rejection_falls_back_to_text(self):
        _, converted, retried = await self.request_with_image_error(self.gif, failures=2)
        self.assertTrue(converted[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(retried, "前文 [图片1]")


class VideoFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_400_is_replaced_by_sheet_in_place(self):
        package = of.__package__
        tools = types.ModuleType(f"{package}.llm_tool_plugins")
        tools.anima_generate = types.SimpleNamespace(current_send_context=lambda: {})
        tools.external_draw = types.SimpleNamespace(is_enabled=lambda: False)
        self.enterContext(patch.dict(sys.modules, {
            tools.__name__: tools,
            f"{package}.config": types.SimpleNamespace(config=types.SimpleNamespace()),
        }))
        self.image_cache = importlib.import_module(f"{package}.image_cache")
        generator = object.__new__(of.TextGenerator)
        generator.init(["test"], {"model": "MiniMax-M4", "enable_stream": True})
        generator.__dict__.pop("_completion_kwargs", None)  # 清除前序单例测试遗留的实例 mock
        video = {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,YQ==", "fps": 2}}
        prompt = [{"role": "user", "content": [{"type": "text", "text": "[图片1]"}, video]}]
        sheet = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,Yg=="}}
        fallback_messages = [{"role": "user", "content": [prompt[0]["content"][0], sheet]}]
        fallback = AsyncMock(return_value=(fallback_messages, True))
        self.enterContext(patch.object(self.image_cache, "fallback_videos_to_sheets", fallback))
        requests = []

        async def stream_api(kwargs, sink=None):
            requests.append(kwargs["messages"])
            if len(requests) == 1:
                raise RuntimeError("HTTP 400: video_url is unsupported")
            yield chunk(content="看到了")

        async def complete_api(kwargs):
            requests.append(kwargs["messages"])
            return {"choices": [{"message": {"content": "看到了"}}]}

        generator._stream_iter_openai = stream_api
        generator._request_openai_compatible = complete_api
        reply, success, _, _ = await generator.stream_response(prompt)
        self.assertTrue(success, reply)
        self.assertEqual(reply, "看到了")
        fallback.assert_awaited_once()
        self.assertEqual(requests[1][0]["content"][1], sheet)
        self.assertEqual(prompt[0]["content"][1], video)


class ContentReviewRetryTests(unittest.IsolatedAsyncioTestCase):
    review_error = "流式响应错误 HTTP data_inspection_failed: Output data may contain inappropriate content."

    def setUp(self):
        package = of.__package__
        plugins = types.ModuleType(f"{package}.llm_tool_plugins")
        plugins.anima_generate = types.SimpleNamespace(current_send_context=lambda: {})
        plugins.external_draw = types.SimpleNamespace(is_enabled=lambda: False)
        image_cache = types.ModuleType(f"{package}.image_cache")
        image_cache.is_provider_image_failed = lambda _url: False
        stats = types.ModuleType(f"{package}.stats")
        stats.stats = types.SimpleNamespace(record_model_usage=Mock(), inc_tool_call=Mock())
        self.enterContext(patch.dict(sys.modules, {
            plugins.__name__: plugins,
            image_cache.__name__: image_cache,
            stats.__name__: stats,
        }))
        self.execute_tool = self.enterContext(patch.object(
            of, "execute_tool", AsyncMock(return_value=("2 + 3 = 5", [])),
        ))

    def make_generator(self):
        generator = object.__new__(of.TextGenerator)
        generator.init(["test"], {"model": "main", "model_mini": "mini", "enable_stream": True})
        return generator

    @staticmethod
    def plugin_config():
        return types.SimpleNamespace(
            LLM_MAX_TOOL_ROUNDS=3,
            LLM_MAX_TOTAL_TOOL_CALLS=15,
            LLM_TOOL_LOOP_MAX_SECONDS=180,
            TOOL_CONTEXT_TOKEN_BUDGET=16384,
            MULTIMODAL_ENABLE=True,
        )

    def record(self, requests, kwargs, stream):
        requests.append({
            "stream": stream,
            "model": kwargs["model"],
            "messages": copy.deepcopy(kwargs["messages"]),
        })

    async def test_same_model_retry_success_does_not_use_mini(self):
        generator = self.make_generator()
        prompt = [
            {"role": "user", "content": "根据工具结果回答"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_add", "type": "function",
                "function": {"name": "calculator", "arguments": '{"a": 2, "b": 3}'},
            }]},
            {"role": "tool", "tool_call_id": "call_add", "name": "calculator", "content": "2 + 3 = 5"},
        ]
        requests = []

        async def stream_api(kwargs, sink=None):
            self.record(requests, kwargs, True)
            raise RuntimeError(self.review_error)
            yield

        async def complete_api(kwargs):
            self.record(requests, kwargs, False)
            return {"choices": [{"message": {"content": "原模型重试成功：5"}}]}

        generator._stream_iter_openai = stream_api
        generator._request_openai_compatible = complete_api
        reply, success, _, _ = await generator.stream_response(prompt)

        self.assertTrue(success)
        self.assertEqual(reply, "原模型重试成功：5")
        self.assertEqual([(r["stream"], r["model"]) for r in requests], [(True, "main"), (False, "main")])
        self.assertEqual(requests[1]["messages"][1]["tool_calls"][0]["id"], "call_add")
        self.assertEqual(requests[1]["messages"][2]["role"], "tool")
        self.assertEqual(len(prompt), 3)

    async def test_tool_execution_round_retries_without_replaying_tool(self):
        generator = self.make_generator()
        requests = []
        streamed_text = []
        review_raised = False

        async def stream_api(kwargs, sink=None):
            self.record(requests, kwargs, True)
            if kwargs["model"] == "main":
                yield chunk(tool_calls=[{
                    "index": 0, "id": "call_add", "type": "function",
                    "function": {"name": "calculator", "arguments": '{"a": 2, "b": 3}'},
                }])
                return
            yield chunk(content="摘要模型根据工具结果回答：5")

        async def complete_api(kwargs):
            self.record(requests, kwargs, False)
            raise RuntimeError(self.review_error)

        async def on_text(text):
            nonlocal review_raised
            streamed_text.append(text)
            if text == "\n\n" and not review_raised:
                review_raised = True
                raise RuntimeError(self.review_error)

        generator._stream_iter_openai = stream_api
        generator._request_openai_compatible = complete_api
        on_reply_complete = AsyncMock()
        reply, success, tool_messages, _ = await generator.stream_response(
            [{"role": "user", "content": "用工具算 2 + 3，再告诉我结果"}],
            plugin_config=self.plugin_config(),
            on_text=on_text,
            on_reply_complete=on_reply_complete,
        )

        self.assertTrue(success)
        self.assertEqual(reply, "摘要模型根据工具结果回答：5")
        self.assertEqual(
            [(r["stream"], r["model"]) for r in requests],
            [(True, "main"), (False, "main"), (True, "mini")],
        )
        self.execute_tool.assert_awaited_once()
        self.assertEqual([m["role"] for m in tool_messages], ["assistant", "tool"])
        for request in requests[1:]:
            self.assertEqual(request["messages"][-2]["tool_calls"][0]["id"], "call_add")
            self.assertEqual(request["messages"][-1]["tool_call_id"], "call_add")
            self.assertEqual(request["messages"][-1]["content"], "2 + 3 = 5")
        self.assertTrue(review_raised)
        self.assertEqual(streamed_text[-1], "摘要模型根据工具结果回答：5")
        on_reply_complete.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
