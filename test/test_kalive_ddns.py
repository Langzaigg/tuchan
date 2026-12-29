import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import nonebot
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message


def load_kalive():
    """隔离本地配置、NoneBot 注册和定时任务。"""
    config = Mock()
    config.KaLiveConfig.config = {
        "log_path": "", "interval": 5, "live_group": "10", "live_admin": ["20"],
        "live_url": "", "watch_url": "",
        "ddns_url": "http://demo:p%40ss@example.invalid/ph/update?hostname=test.invalid",
    }
    modules = {name: Mock() for name in (
        "ATRI", "ATRI.log", "ATRI.utils.apscheduler", "nonebot_plugin_apscheduler", "winreg",
    )}
    modules["ATRI.config"] = config
    path = Path(__file__).resolve().parents[1] / "ATRI/plugins/kalive.py"
    spec = importlib.util.spec_from_file_location("_kalive", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.object(nonebot, "require"), \
            patch.object(nonebot, "on_command") as command:
        command.return_value.handle.return_value = lambda fn: fn
        spec.loader.exec_module(module)
    return module


kalive = load_kalive()


class DDNSCommandTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, handler, session="group_10_20"):
        event = Mock(spec=GroupMessageEvent)
        event.get_session_id.return_value = session
        bot = AsyncMock()
        client = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient", side_effect=lambda **kw: client(
                transport=httpx.MockTransport(handler), **kw)) as factory:
            await kalive.response_sbhsk(bot, event, Message("ddns"))
        if session != "group_10_20":
            factory.assert_not_called()
            bot.send_private_msg.assert_not_awaited()
            return
        self.assertIs(factory.call_args.kwargs["trust_env"], False)
        bot.send_private_msg.assert_awaited_once()
        reply = bot.send_private_msg.await_args.kwargs
        self.assertEqual(reply["user_id"], "20")
        return reply["message"]

    async def test_direct_update(self):
        def handle(request):
            self.assertEqual(str(request.url), "http://example.invalid/ph/update?hostname=test.invalid")
            self.assertEqual(request.headers["Authorization"], "Basic ZGVtbzpwQHNz")
            self.assertGreater(request.extensions["timeout"]["read"], 1)
            return httpx.Response(200, text="good 192.0.2.1\r\n")

        self.assertEqual(await self.invoke(handle), "IP:192.0.2.1\nDDNS已更新")

    async def test_provider_replies(self):
        for code, body, expected in (
            (200, "nochg 192.0.2.1", "IP:192.0.2.1\nDDNS未变化"),
            (200, "badauth", "认证失败"),
            (401, "", "认证失败"),
            (503, "unavailable", "HTTP 503"),
            (200, "nohost", "nohost"),
            (200, "  ", "空响应"),
            (200, "<html>private</html>", "无法识别"),
            (200, "good invalid", "IP 地址无效"),
        ):
            with self.subTest(code=code, body=body):
                reply = await self.invoke(lambda req: httpx.Response(code, text=body))
                self.assertIn(expected, reply)
                self.assertNotIn("private", reply)

    async def test_network_errors_are_private_and_redacted(self):
        for error, expected in ((httpx.ReadTimeout, "超时"), (httpx.ConnectError, "无法连接")):
            reply = await self.invoke(Mock(side_effect=error(kalive.ddns_url)))
            self.assertIn(expected, reply)
            self.assertNotIn("demo", reply)

    async def test_scope(self):
        await self.invoke(Mock(), "group_10_21")
        await self.invoke(Mock(), "group_11_20")
