import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections import OrderedDict, deque
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from tiktoken import Encoding, encoding_for_model

from .llm_tools import execute_tool, get_tool_schemas
from .logger import logger
from .singleton import Singleton

# 工具调用限制常量（从配置读取，这些是默认值）
MAX_TOTAL_TOOL_CALLS = 15  # 单轮总工具调用次数限制，实际值从 LLM_MAX_TOTAL_TOOL_CALLS 配置读取
MAX_SEARCH_TOOL_CALLS = 3  # 单轮搜索工具调用次数限制
TERMINAL_TOOLS = {"generate_anima_image", "generate_external_image", "remember"}  # 终端工具：超限后仍允许最后一次调用
SEARCH_TOOL_NAMES = {"bocha_search", "tavily_search"}  # 搜索工具名称
# 仅在画图场景下暴露的工具：画图工具本体 + 为它确定作画标签的 danbooru_search / 参考图反推的 anima_reverse_tag
_DRAW_ONLY_TOOLS = {"generate_anima_image", "generate_external_image", "danbooru_search", "anima_reverse_tag"}

# 单次工具返回最多注入多少张图进上下文（与多模态容量上限一致，防 token 爆炸）
_TOOL_CONTEXT_IMAGE_LIMIT = 4

# 思考泄漏重试的默认正文阈值（字符）：profile 设 think_leak_retry=true 后，
# 「本轮没收到 reasoning_content，但正文超过这个长度」就判定思考混进了正文
_THINK_LEAK_RETRY_MIN_CHARS = 100

# ---- 思考前缀剥离（profile `strip_thought_prefix`）----
# 部分网关（实测 TeamoRouter 的 gemini-4-hydrogen / carbon）把 Gemini 的 thought summary
# 当普通 content 下发：既没有 `<think>` 标签，也没有 reasoning_content / reasoning 字段，
# 所以 `_strip_think_tags` 与 `LLM_SHOW_REASONING` 全都拦不到，思考会跟着正文发进群。
# 判据只看「块」（以空行分段）：块内几乎不含 CJK、ASCII 字母占比高 → 候选思考块。
# 候选块先压住不发，**等后面真的出现中文正文才确认丢弃**；整条都是英文则原样回放，绝不吞正文。
_THOUGHT_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
_THOUGHT_MAX_DROP_CHARS = 1200  # 连续丢弃上限：超过就判定不是思考，整段回放
_THOUGHT_MAX_BLOCKS = 6
_THOUGHT_BODY_CJK_RATIO = 0.12  # 块内 CJK 占比超过它 = 正文（思考里可能零星引用中文原话）


def _cjk_ratio(text: str) -> float:
    if not text:
        return 0.0
    return len(_THOUGHT_CJK_RE.findall(text)) / len(text)


def _looks_like_thought_block(block: str) -> bool:
    """候选思考块：够长、基本没有 CJK、且以 ASCII 字母为主。"""
    stripped = block.strip()
    if len(stripped) < 12:
        return False
    if _cjk_ratio(stripped) > 0.02:
        return False
    letters = sum(1 for ch in stripped if ch.isalpha() and ch.isascii())
    return letters / len(stripped) >= 0.45


class _ThoughtPrefixStripper:
    """流式剥离「英文思考前缀」。

    只有在后续出现中文正文时，前面压住的候选块才会被真正丢弃；流结束时仍未确认的
    候选块由 `finish()` 原样回放。因此最坏情况是「思考没剥干净」，不会是「正文被吞」。
    """

    def __init__(self) -> None:
        self.buf = ""
        self.pending: List[str] = []
        self.pending_chars = 0
        self.done = False

    def _release(self, out: List[str], keep_pending: bool) -> str:
        if keep_pending:
            out.extend(self.pending)
        out.append(self.buf)
        self.pending.clear()
        self.pending_chars = 0
        self.buf = ""
        self.done = True
        return "".join(out)

    def feed(self, chunk: str) -> str:
        """吃一段增量，返回本次可以向下游发送的文本（可能为空）。"""
        if self.done:
            return chunk
        if not chunk:
            return ""
        self.buf += chunk
        out: List[str] = []
        while True:
            idx = self.buf.find("\n\n")
            if idx < 0:
                break
            block = self.buf[:idx]
            sep = 2
            while self.buf[idx + sep: idx + sep + 1] == "\n":
                sep += 1
            if _cjk_ratio(block.strip()) > _THOUGHT_BODY_CJK_RATIO:
                # 正文开始 → 前面压住的候选块确认为思考，丢弃
                return self._release(out, keep_pending=False)
            if not _looks_like_thought_block(block):
                # 不像思考（短句/符号块/中文混排）→ 全部原样放行
                return self._release(out, keep_pending=True)
            self.pending.append(self.buf[: idx + sep])
            self.pending_chars += idx + sep
            self.buf = self.buf[idx + sep:]
            if len(self.pending) > _THOUGHT_MAX_BLOCKS or self.pending_chars > _THOUGHT_MAX_DROP_CHARS:
                # 太多/太长 → 判定不是思考，整段回放
                return self._release(out, keep_pending=True)
        if _cjk_ratio(self.buf) > _THOUGHT_BODY_CJK_RATIO:
            return self._release(out, keep_pending=False)
        if len(self.buf) > _THOUGHT_MAX_DROP_CHARS:
            return self._release(out, keep_pending=True)
        return "".join(out)

    def finish(self, drop_pending: bool = False) -> str:
        """流结束：未确认的候选块默认原样回放，保证不丢内容。

        `drop_pending=True`（本轮带 tool_calls）时把候选块丢掉——工具轮的 content
        往往整段都是思考，正文在下一轮才出来，此时回放等于把思考直接发进群。
        候选块都经过 `_looks_like_thought_block` 判定，丢掉不会伤到中文正文。
        """
        if self.done:
            return ""
        if drop_pending:
            self.pending.clear()
            self.pending_chars = 0
            text = self.buf
            # 尾部没成块的残片同样可能是思考（工具轮的 content 整段都是思考）
            if text and _looks_like_thought_block(text):
                text = ""
        else:
            text = "".join(self.pending) + self.buf
        self.pending.clear()
        self.pending_chars = 0
        self.buf = ""
        self.done = True
        return text


def strip_thought_prefix_text(text: str, allow_empty: bool = False) -> str:
    """一次性版本（非流式 / 摘要 / 收尾兜底）。逻辑与 `_ThoughtPrefixStripper` 一致。"""
    if not text or not text.strip():
        return text
    blocks = text.split("\n\n")
    drop = 0
    dropped_chars = 0
    for block in blocks:
        if _cjk_ratio(block.strip()) > _THOUGHT_BODY_CJK_RATIO:
            break
        if not _looks_like_thought_block(block):
            break
        drop += 1
        dropped_chars += len(block)
        if drop > _THOUGHT_MAX_BLOCKS or dropped_chars > _THOUGHT_MAX_DROP_CHARS:
            return text
    if drop == 0:
        return text
    rest = "\n\n".join(blocks[drop:]).lstrip("\n")
    if not rest.strip():
        # 整条 content 都是思考（工具轮常见）：有 tool_calls 时允许留空
        return "" if allow_empty else text
    if _cjk_ratio(rest) <= _THOUGHT_BODY_CJK_RATIO:
        return text
    return rest


_CURRENT_CHAT_KEY: ContextVar[str] = ContextVar("naturel_gpt_current_chat_key", default="")
_CURRENT_TRIGGER_USERID: ContextVar[str] = ContextVar("naturel_gpt_current_trigger_userid", default="")
# 视觉工具专用快照：本次请求可见图片表 {显示编号: 原始URL}，由 chat_prompt 的图片策略生成，
# 覆盖历史 / context_only / 触发消息（供 vision、anime_trace 把 [图片N] 映射回真实 URL）
# 用 default=None + getter 兜底，避免 list/dict 可变默认值跨上下文共享
_VISIBLE_IMAGES: ContextVar[Optional[Dict[int, str]]] = ContextVar("naturel_gpt_visible_images", default=None)
# 视觉工具专用快照：视觉模型配置 {model, base_url, api_key, max_tokens, proxy, use_socket_proxy, timeout}
_CURRENT_VISION_CONFIG: ContextVar[Optional[Dict[str, Any]]] = ContextVar("naturel_gpt_current_vision_config", default=None)

# 进程级兜底会话 ID：chat_key 不可用时（如启动期健康检查）保持本进程内稳定
_PROVIDER_FALLBACK_SESSION = uuid.uuid4().hex

_USER_AGENT = "ATRI-NaturelGPT/1.0 (QQ chatbot)"


def _build_provider_headers(base_url: str) -> Dict[str, str]:
    """构造 provider 专属请求头。

    1) **恒定带自定义 User-Agent**：httpx 默认 UA（`python-httpx/x.y`）会被部分网关的 WAF
       直接 403 —— 实测 `api.commandcode.ai`（Cloudflare）返回 `error code: 1010`，
       换成任意自定义 UA 即放行。对标准 OpenAI-compatible 接口无副作用。
    2) Command Code 和 OpenCode Go 使用各自的会话头。沿用 OpenCode 原有的
       chat_key 派生方式，跨工具轮、重试和重启保持稳定，无会话任务用进程级 UUID。
    """
    headers: Dict[str, str] = {"User-Agent": _USER_AGENT}
    try:
        host = (urlsplit(base_url or "").hostname or "").rstrip(".")
    except ValueError:
        return headers
    if host == "commandcode.ai" or host.endswith(".commandcode.ai"):
        session_header = "CommandCode-Session-Id"
    elif host == "opencode.ai" or host.endswith(".opencode.ai"):
        session_header = "x-opencode-session"
    else:
        return headers
    chat_key = _CURRENT_CHAT_KEY.get()
    if chat_key:
        session_id = hashlib.md5(chat_key.encode("utf-8")).hexdigest()[:24]
    else:
        session_id = _PROVIDER_FALLBACK_SESSION
    headers[session_header] = f"atri-{session_id}"
    return headers


# ---- 上游瞬时故障（值得原样重发同一轮）----
# 网关 5xx / Cloudflare Worker 资源超限 / 连接被断开等：provider 侧抖动，与请求内容无关。
# 实测 api.commandcode.ai 会返回 503 "Worker exceeded resource limits | Cloudflare" 整页 HTML。
_TRANSIENT_UPSTREAM_STATUS_MARKERS = (
    "http 500", "http 502", "http 503", "http 504", "http 505",
    "http 520", "http 521", "http 522", "http 523", "http 524",
    "http 525", "http 526", "http 527", "http 530",
)
_TRANSIENT_UPSTREAM_TEXT_MARKERS = (
    "worker exceeded resource limits",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "gateway time-out",
    "server disconnected without sending a response",  # httpx RemoteProtocolError
    "connection reset",
    "connection aborted",
    "temporarily unavailable",
    "readtimeout",
    "connecttimeout",
    "connecterror",
    # httpx 传输层异常**类名**兜底：这几个的 str(e) 经常是空串（与 ConnectError 同款），
    # 只能靠 err_text 里的类名识别。ReadError = 读响应体时连接被对端关闭（复用到已被服务端
    # 单方面关掉的 keep-alive 连接、网关/代理中途掐断流式响应），原样重发一次基本就过；
    # WriteError 是上传阶段断连，PoolTimeout 是连接池排队超时，同样值得退避后重发。
    "readerror",
    "writeerror",
    "remoteprotocolerror",
    "pooltimeout",
    "overloaded",
)
# 同一轮请求的瞬时错误重试退避（共 len() 次）：先等一下看是否抖过去，第二次拉长到 5s
_TRANSIENT_RETRY_DELAYS = (1.5, 5.0)


class FirstTokenTimeoutError(RuntimeError):
    """流式首 token 超时（默认 30s 内无任何 chunk）：判为上游挂起，走瞬时错误原样重试。"""


class ThinkPhaseTimeoutError(RuntimeError):
    """思考阶段保底超时（含 reasoning，默认取 profile timeout）：正文/工具输出开始即停表。
    超时后同样按瞬时错误原样重试——此时尚无任何对外副作用。"""


# 流式首 token 超时（秒）：超过则判定上游挂起，原样重发本轮
FIRST_TOKEN_TIMEOUT_SECONDS = 30.0
# 首 token 首次超时后的专属重试预算（秒）：放宽到 60s 原样重发一次，再失败即放弃
FIRST_TOKEN_RETRY_TIMEOUT_SECONDS = 60.0


def _first_token_diag(kwargs: Dict[str, Any], sink: Dict[str, Any], start: float) -> str:
    """流式超时的事实诊断。

    这类超时是本地 `asyncio.wait_for` 触发的，**上游不会有任何报错**，所以只能靠
    传输层事实判断卡在哪一段：
    - 没有 `http_status` → 尚未收到响应头，不能断言上游是否已收到请求；
    - 有 200 但 `sse_lines` 为 0 → 请求已受理、响应头已到，是模型侧迟迟不出第一个 chunk；
    - 有 `sse_lines` → 收到了 SSE 行但没解析出 chunk（上游在发心跳/注释行）。
    """
    parts: List[str] = []
    try:
        parts.append(f"model={kwargs.get('model')}")
        parts.append(f"protocol={kwargs.get('protocol') or 'openai'}")
        parts.append("proxy=已启用" if kwargs.get("proxy") else "proxy=直连")
        parts.append(f"read_timeout={kwargs.get('timeout')}")
        msgs = kwargs.get("messages") or []
        n_img = 0
        for m in msgs:
            c = m.get("content") if isinstance(m, dict) else None
            if isinstance(c, list):
                n_img += sum(
                    1 for it in c
                    if isinstance(it, dict) and it.get("type") in ("image_url", "image", "image_file")
                )
        parts.append(f"messages={len(msgs)} images={n_img}")
        parts.append(f"tools={len(kwargs.get('tools') or [])}")
        if sink.get("url"):
            # 自定义 URL 可包含用户凭据、密钥路径或签名参数，仅记录主机。
            parts.append(f"host={urlsplit(sink['url']).hostname}")
        if "http_status" in sink:
            parts.append(f"http={sink['http_status']}")
            parts.append(f"headers_ms={sink.get('headers_ms')}")
            hdrs = sink.get("resp_headers") or {}
            if hdrs:
                parts.append("resp_headers=" + ",".join(f"{k}={v}" for k, v in hdrs.items()))
        else:
            parts.append("http=未收到响应头")
        parts.append(f"sse_lines={sink.get('sse_lines', 0)}")
    except Exception:
        pass
    parts.append(f"elapsed={time.monotonic() - start:.1f}s")
    return " | " + " ".join(parts)

# 内容审查拦截的降级阶梯（见 stream_response 的 except 分支）：
#   ① 流式请求先关流式，用原模型重试当前请求一次；
#   ② 仍被拦则保留图片和已有工具消息，改走本群 profile 的 `model_mini`（摘要模型）；
#   ③ 仍不放行且消息带图 → 剥离图片、换回原模型再试一次；
#   ④ 仍被拦 → 放弃（matcher 侧只落 error log + 控制台，不入群、不清上下文）。
# 已执行的工具轮也走这套恢复：只重发当前模型请求，不重放工具或重建整个对话。

# 内容审查拦截特征：阿里云 DashScope/百炼 的内容合规（DataInspectionFailed），
# 聚合网关把请求路由到阿里系模型时会出现；OpenAI 系叫 content_filter / flagged。
_CONTENT_REVIEW_MARKERS = (
    "data_inspection_failed",
    "datainspectionfailed",
    "inappropriate content",
    "content_filter",
    "content filter",
    "flagged",
    "content_policy",
)


def is_content_review_error(text: Optional[str]) -> bool:
    """是否为上游内容审查拦截（非请求参数问题，重发仍可能通过）。"""
    if not text:
        return False
    lower_text = str(text).lower()
    return any(marker in lower_text for marker in _CONTENT_REVIEW_MARKERS)


_IMAGE_FORMAT_ERROR_MARKER = "an image is taken as a public https url, or inline as a base64 data url"
_IMAGE_FORMAT_ERROR_LOCATION = re.compile(
    r"messages\[([0-9]+)\]\.content\[([0-9]+)\]:\s*" + re.escape(_IMAGE_FORMAT_ERROR_MARKER)
)

_IMAGE_DOWNLOAD_ERROR_MARKERS = (
    "failed to download",
    "cannot download image",
    "download url data",
    "download multimodal file",  # 聚合网关拉取多模态文件超时："Download multimodal file timed out"
    "download image",
    "image download failed",
    "text` is not set",  # Xiaomi proxy 图片处理失败
    "unsupported image",
    "not a valid image",
    "does not represent a valid image",
    "unsupported media type",
    _IMAGE_FORMAT_ERROR_MARKER,
)


def is_image_download_error(text: Optional[str]) -> bool:
    """provider 拉不到图 / 拉图超时 / 收到的图它不认（格式不受支持）。

    图片属于可选上下文：这类错误把图去掉重试就能过，不该让整条请求失败。
    """
    if not text:
        return False
    lower_text = str(text).lower()
    if any(marker in lower_text for marker in _IMAGE_DOWNLOAD_ERROR_MARKERS):
        return True
    # 泛指超时只认「下载」语境，避免把普通请求超时误判成图片问题
    return "download" in lower_text and ("timed out" in lower_text or "timeout" in lower_text)


async def _retry_rejected_image_format(messages: List[Dict[str, Any]], err_text: str) -> bool:
    """按 OpenAI 兼容接口报告的位置，仅替换被拒绝的图片部件。"""
    location = _IMAGE_FORMAT_ERROR_LOCATION.search(err_text)
    if location is None:
        return False
    message_idx, part_idx = map(int, location.groups())
    if message_idx >= len(messages):
        return False
    message = messages[message_idx]
    content = message.get("content")
    if not isinstance(content, list) or part_idx >= len(content):
        return False
    part = content[part_idx]
    if not isinstance(part, dict) or part.get("type") != "image_url":
        return False
    image = part.get("image_url") or {}
    url = image.get("url") or ""

    from . import image_cache

    if url.startswith(("http://", "https://")):
        replacement = await image_cache.resolve_url(url, force_base64=True)
    else:
        replacement = url
    if replacement == url or not replacement.startswith(
        ("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")
    ):
        replacement = image_cache.reencode_image_data_uri_as_jpeg(replacement)
    if not replacement or replacement == url:
        return False

    new_content = list(content)
    new_content[part_idx] = {**part, "image_url": {**image, "url": replacement}}
    message["content"] = new_content
    return True


def _drop_provider_failed_images(messages: List[Dict[str, Any]]) -> int:
    """把临时黑名单里的图片从**请求副本**里剥掉（只影响本次请求，不动历史与编号表）。

    这些图片已被确认会让 provider 拉取超时：留着它们，每轮都要先吃一次 400 再剥图。
    文本里的 `[图片N]` 占位保留，`_visible_images` 编号表照旧，vision 工具仍能按编号取图。
    """
    from . import image_cache

    dropped = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        kept: List[Any] = []
        changed = False
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image_url":
                url = (item.get("image_url") or {}).get("url") or ""
                if image_cache.is_provider_image_failed(url):
                    dropped += 1
                    changed = True
                    continue
            kept.append(item)
        if not changed:
            continue
        # content 变成空列表部分 provider 会 400，留个文字占位
        message["content"] = kept if kept else "[图片获取失败，已省略]"
    return dropped


def is_transient_upstream_error(text: Optional[str]) -> bool:
    """判断是否为上游瞬时故障（值得原样重发同一轮请求）。

    刻意与另外两类错开：① key 级错误（401/402/403/429）——换 key 才有意义；
    ② 请求本身的问题（400 参数错、上下文超限、图片被拒）——重试只会再失败一次。
    整体超时（"流式响应超过总时间上限"）也不算：那说明模型确实慢，重试等于再等一遍。
    """
    if not text:
        return False
    if "总时间上限" in text:
        return False
    lower_text = str(text).lower()
    if any(marker in lower_text for marker in _TRANSIENT_UPSTREAM_STATUS_MARKERS):
        return True
    return any(marker in lower_text for marker in _TRANSIENT_UPSTREAM_TEXT_MARKERS)

# ---- 多 API Key 轮换策略 ----
# 铁律：恒定从**第一顺位 key** 开始用。只有当失败明确归因于该 key 自身（鉴权失败 / 额度耗尽 /
# 限流）时才顺延到下一个 key，并把失败的 key 打进冷却；冷却到期自动回到第一顺位。
# 参数错误（400）、超时、上下文超限、图片被拒等与 key 无关，换 key 也救不回来——以前对任何
# 异常都推进索引且成功不回退，导致一次偶发失败就把该 profile 的流量永久钉在第二个 key 上。
KEY_FAILURE_COOLDOWN_SECONDS = 300  # 单个 key 失败后的冷却时长（秒）
_KEY_ERROR_STATUS_CODES = ("http 401", "http 402", "http 403", "http 429")
_KEY_ERROR_MARKERS = (
    "invalid api key", "invalid_api_key", "incorrect api key", "api key is invalid",
    "unauthorized", "authentication error", "authentication_error",
    "no permission", "permission denied", "insufficient_quota", "insufficient balance",
    "exceeded your current quota", "you exceeded your quota", "quota exceeded",
    "rate limit", "rate_limit", "too many requests", "billing", "out of credit",
    "账号余额", "余额不足", "欠费", "配额", "限流",
)


def _is_key_level_error(err_text: Optional[str]) -> bool:
    """错误是否归因于当前 API key（鉴权 / 额度 / 限流）——只有这类错误才值得换 key。"""
    if not err_text:
        return False
    text = str(err_text).lower()
    if any(code in text for code in _KEY_ERROR_STATUS_CODES):
        return True
    return any(marker in text for marker in _KEY_ERROR_MARKERS)


_TOTAL_TOOL_LIMIT_TEXT = f"工具调用次数已达上限（{MAX_TOTAL_TOOL_CALLS}次）。停止继续调用工具，基于已有工具结果直接回答当前用户。"
_SEARCH_TOOL_LIMIT_TEXT = f"搜索工具调用次数已达上限（{MAX_SEARCH_TOOL_CALLS}次），请基于已有搜索结果回复，不要再调用搜索工具。"
_TOOL_LOOP_TIMEOUT_TEXT = "工具调用总耗时超限。停止继续调用工具，基于已有工具结果直接回答当前用户。"
# force 模式强制画图提示：主流 provider 的思考模式均不兼容 tool_choice 强制指定（400），
# force 模式改为在消息尾部追加该提示（尾部追加不破坏历史前缀缓存；仅注入一次，
# 模型仍不调用则由 matcher 的伪造编号拦截/漫画强制画图兜底）
_FORCE_DRAW_HINT_TEXT = "当前用户明确要求作画。你必须通过 tool_calls 调用 generate_anima_image 工具完成作画。"
_FORCE_MANGA_DRAW_HINT_TEXT = "当前用户明确要求作画。请按漫画模式的画图规则选择工具，并通过 tool_calls 完成作画。"


def _force_xdraw_hint_text(model_key: str) -> str:
    """点名了某个画图模型（moss / seed / nb3c …）时的强制提示。"""
    return (
        f"当前用户明确要求用 {model_key} 作画。你必须通过 tool_calls 调用 generate_external_image 工具完成作画，"
        f"model 填 {model_key}，不要改调 generate_anima_image。"
    )

# 轮数上限的最后一轮：除 tool_choice="none" 外再明说一句。DeepSeek 系模型在 tool_choice="none"
# 下仍会"想"调工具，服务端不再解析，原生 DSML 标记就原样落进 content（群里出现一串
# <｜DSML｜calls>…）；明确告知"不能再调了、直接说结果"能显著降低这种泄漏。
_ROUND_LIMIT_TEXT = (
    "工具调用轮数已达上限，本轮不能再调用任何工具。请基于已有工具结果直接用文字回复当前用户；"
    "若还有没查到的内容，直接说明查到哪一步、缺什么即可，不要再输出任何工具调用标记。"
)
# 正文里泄漏工具调用标记后的重试提示（本轮禁止调工具 / 允许调工具 两种情况）
_MARKUP_LEAK_NO_TOOLS_TEXT = (
    "你刚才把工具调用标记直接写进了回复正文，这是无效的，也不会被执行。"
    "本轮不能调用工具，请只用自然语言回复用户，说明已查到的结果和还缺的信息。"
)
_MARKUP_LEAK_WITH_TOOLS_TEXT = (
    "你刚才把工具调用写进了回复正文而不是通过 tool_calls 接口，这样不会被执行。"
    "需要调用工具就使用 tool_calls；否则请只用自然语言回复。"
)
_INTERNAL_CONTROL_PATTERNS = (
    re.compile(r"单轮?工具调用次数已达上限（?\d+次）?[。，,]?\s*请基于已有结果回复[。.]?"),
    re.compile(r"工具调用次数已达上限（?\d+次）?[。，,]?\s*停止继续调用工具，基于已有工具结果直接回答当前用户[。.]?"),
    re.compile(r"博查搜索工具调用次数已达上限（?\d+次）?[。，,]?\s*请基于已有搜索结果回复，不要再调用搜索工具[。.]?"),
    re.compile(r"搜索工具调用次数已达上限（?\d+次）?[。，,]?\s*请基于已有搜索结果回复，不要再调用搜索工具[。.]?"),
    # assistant 空 content 的 API 占位符（见 _completion_kwargs）：模型看到自己"说过"它就会照抄，
    # 一旦混进正文会随中间轮文本合并进回复与历史，之后越滚越多
    re.compile(r"\[无内容\]"),
)
_MODEL_REQUEST_ERROR_PREFIX = "请求大模型时发生错误:"

# 上游/网关内容审核拒绝文案（HTTP 200 返回，content 就是拒绝文本，
# 如 "The request was rejected because it was considered high risk"）。
# 只匹配英文网关措辞：中文「审核/违规」类词汇正常聊天也会说，误伤面太大。
_PROVIDER_REJECTION_RE = re.compile(
    r"(request was rejected|considered high risk|high[\s-]?risk (content|request)|"
    r"content.?policy|cannot (fulfill|comply with)|unable to (fulfill|process) (this|your) request)",
    re.I,
)
# 改判失败时使用的错误文本：以 _MODEL_REQUEST_ERROR_PREFIX 开头并带 content_filter 标记，
# 保证走 matcher 失败路径时被 is_model_request_error_text / is_content_review_error 同时识别——
# 不进群、不进历史、静默落 error log
PROVIDER_REJECTION_ERROR_TEXT = f"{_MODEL_REQUEST_ERROR_PREFIX} 上游内容审核拒绝了本次请求 (content_filter)"


def is_provider_rejection_text(content: Optional[str]) -> bool:
    """判断模型回复文本是否整体就是上游/网关的内容审核拒绝文案（而非正常回复）。
    要求整条文本较短（≤300 字），避免误伤正常讨论中引用这类短语的长回复。"""
    if not content:
        return False
    text = str(content).strip()
    if len(text) > 300:
        return False
    return bool(_PROVIDER_REJECTION_RE.search(text))

# 工具调用标记泄漏检测：模型把工具调用写进了 content 而非 tool_calls。
# 1) Anthropic/通用 XML：<function_calls>…</function_calls>、<tool_call>…</tool_call>
# 2) DeepSeek 原生 DSML：<｜DSML｜calls> <｜DSML｜invoke name="x"> <｜DSML｜parameter …>…</｜DSML｜calls>
#    竖线为全角 U+FF5C，实际泄漏样例里会重复并带空格（<｜｜DSML｜｜ calls>），正则一律宽松匹配
# 3) DeepSeek 旧版：<｜tool▁calls▁begin｜>…<｜tool▁calls▁end｜>（▁ 为 U+2581）
_TOOL_CALL_XML_RE = re.compile(
    r'<(?:function_calls|tool_call)[\s>].*?</(?:function_calls|tool_call)>',
    re.DOTALL,
)
_DSML_TAG_RE = re.compile(r'</?\s*[｜|]+\s*DSML\s*[｜|]+[^>]*>')
_DSML_BLOCK_RE = re.compile(
    r'<\s*[｜|]+\s*DSML\s*[｜|]+\s*(calls|invoke)\b[^>]*>.*?'
    r'(?:</\s*[｜|]+\s*DSML\s*[｜|]+\s*\1\s*>|\Z)',
    re.DOTALL,
)
_DS_LEGACY_TAG_RE = re.compile(r'<[｜|]\s*tool[▁_ ][^｜|>]*[｜|]>')
_DS_LEGACY_BLOCK_RE = re.compile(
    r'<[｜|]\s*tool[▁_ ]calls[▁_ ]begin\s*[｜|]>.*?(?:<[｜|]\s*tool[▁_ ]calls[▁_ ]end\s*[｜|]>|\Z)',
    re.DOTALL,
)


def contains_tool_call_xml(content: str) -> bool:
    """检测文本中是否包含工具调用标记（XML / DeepSeek DSML / DeepSeek 旧版 tool 标记）。"""
    if not content:
        return False
    return bool(
        _TOOL_CALL_XML_RE.search(content)
        or _DSML_TAG_RE.search(content)
        or _DS_LEGACY_TAG_RE.search(content)
    )


def strip_tool_call_xml(content: str) -> str:
    """移除文本中的工具调用标记（整块、未闭合的截断块、零散标签）及其残留。"""
    if not content:
        return content
    content = _TOOL_CALL_XML_RE.sub('', content)
    # DSML / 旧版标记：先整块删到底（未闭合的块删到文本末尾），再清零散标签
    content = _DSML_BLOCK_RE.sub('', content)
    content = _DSML_TAG_RE.sub('', content)
    content = _DS_LEGACY_BLOCK_RE.sub('', content)
    content = _DS_LEGACY_TAG_RE.sub('', content)
    content = re.sub(r'</?(?:invoke|parameter)[^>]*>', '', content)
    return _normalize_draw_cleanup(content)


# 历史上下文中隐去单号的占位符（与 chat_prompt.py 一致）
_TASK_ID_PLACEHOLDER = '[请调用 generate_anima_image 画图工具获取编号]'
_TASK_ID_PLACEHOLDER_RE = re.compile(
    r'\[[^\]\n]*(?:编号已隐藏|请调用\s*generate_anima_image|generate_anima_image\s*画图工具'
    r'|请调用\s*generate_external_image|generate_external_image\s*画图工具)[^\]\n]*\]'
)


def _normalize_draw_cleanup(content: str) -> str:
    content = re.sub(r'[，,]\s*[，,]+', '，', content)
    content = re.sub(r'\s+([，。,.!?！？])', r'\1', content)
    content = re.sub(r'([，,])\s*([。.!?！？])', r'\2', content)
    content = re.sub(r'\n{3,}', '\n\n', content)
    return content.strip()


_IMG_MARKER_RE = re.compile(r"\[图片(\d+)\]")


def _next_image_index(messages: List[Dict[str, Any]]) -> int:
    """扫描 messages 文本中已有的 [图片N] 标记，返回下一张可用编号（最大值+1）。"""
    max_n = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            texts: Tuple[str, ...] = (content,)
        elif isinstance(content, list):
            texts = tuple(
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            )
        else:
            continue
        for t in texts:
            for match in _IMG_MARKER_RE.finditer(t):
                max_n = max(max_n, int(match.group(1)))
    return max_n + 1


# 尾部触发标记的文本头（chat_prompt 在触发消息前注入的 ephemeral system，不落库）
TRIGGER_MARKER_PREFIX = "[当前触发]"


def _drop_stale_trigger_marker(messages: List[Dict[str, Any]]) -> None:
    """循环邮箱插入新消息前，去掉原触发消息前的 [当前触发] 标记行：它指向的消息已经答过，
    留着会把"只回应那条、其余只作背景"的指令错套到新插入的消息上。同一条 system 里合并的
    [记忆提醒] 等其他行保留；只剩标记行时整条移除。"""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") != "system":
            continue
        content = m.get("content")
        if not isinstance(content, str) or not content.startswith(TRIGGER_MARKER_PREFIX):
            continue
        rest = "\n".join(line for line in content.split("\n") if not line.startswith(TRIGGER_MARKER_PREFIX)).strip()
        if rest:
            messages[i] = {**m, "content": rest}
        else:
            del messages[i]


def _user_text_already_in_messages(messages: List[Dict[str, Any]], text: str) -> bool:
    """检查与该文本完全一致的 user 消息（或合并批次消息中的某一行）是否已在 messages 中。
    用于循环邮箱 entry 去重：entry 的消息在任务进入循环前已落库时，
    可能已被本轮 prompt 快照纳入，重复插入会让模型看到两条相同消息。
    邮箱批次合并为一条多行 user 消息后，按行比对。"""
    target = text.strip()
    if not target:
        return False
    for m in messages:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
        else:
            continue
        for t in texts:
            if t.strip() == target or any(line.strip() == target for line in t.split("\n")):
                return True
    return False


def sanitize_internal_control_text(content: str) -> str:
    """清理仅供模型内部遵循的控制提示，防止其进入群消息和历史。"""
    if not content:
        return content
    content = content.replace(_TOTAL_TOOL_LIMIT_TEXT, "")
    content = content.replace(_SEARCH_TOOL_LIMIT_TEXT, "")
    content = content.replace(_TOOL_LOOP_TIMEOUT_TEXT, "")
    content = content.replace(_FORCE_MANGA_DRAW_HINT_TEXT, "")
    content = content.replace(_ROUND_LIMIT_TEXT, "")
    content = content.replace(_MARKUP_LEAK_NO_TOOLS_TEXT, "")
    content = content.replace(_MARKUP_LEAK_WITH_TOOLS_TEXT, "")
    for pattern in _INTERNAL_CONTROL_PATTERNS:
        content = pattern.sub("", content)
    # 过滤 LLM 输出的工具调用标记（XML / DSML / 旧版 tool 标记）
    content = strip_tool_call_xml(content)
    return _normalize_draw_cleanup(content)


def is_model_request_error_text(content: str) -> bool:
    """判断文本是否为插件内部的大模型请求异常，而不是可进入对话历史的 assistant 回复。"""
    if not content:
        return False
    text = str(content).strip()
    lower_text = text.lower()
    return (
        text.startswith(_MODEL_REQUEST_ERROR_PREFIX)
        or ("runtimeerror('http " in lower_text and "error from provider" in lower_text)
        or ("runtimeerror(\"http " in lower_text and "error from provider" in lower_text)
    )


def _clean_placeholder_echo(content: str) -> str:
    """静默清理占位符回显（始终调用）。返回清理后的文本。"""
    if not content:
        return content
    content = content.replace(_TASK_ID_PLACEHOLDER, '')
    content = _TASK_ID_PLACEHOLDER_RE.sub('', content)
    return _normalize_draw_cleanup(content)


def sanitize_draw_reply_text(content: str, allow_task_ids: bool = True) -> str:
    """清理不应直接出现在聊天中的画图占位符与内部控制文本。
    allow_task_ids 保留用于调用方兼容：伪造编号检测链已删除（force 模式改由 tool_choice 约束），
    输出侧只保留占位符回显与内部控制提示的兜底清洗。"""
    content = _clean_placeholder_echo(content)
    content = sanitize_internal_control_text(content)
    return content.strip()


# ---- 群聊回复的 Markdown 后处理 ----
# 规则层只写「不用 Markdown」压不住部分模型（尤其代码向模型爱出加粗清单），
# 在发送/落库收口处统一把 Markdown 语法降级为纯文本；ENABLE_MSG_TO_IMG 时不调用（该模式允许 Markdown）。
_MD_BOLD_RE = re.compile(r'\*\*(.+?)\*\*|__(.+?)__', re.S)
_MD_HEADER_RE = re.compile(r'^\s{0,3}#{1,6}\s+', re.M)
_MD_BULLET_RE = re.compile(r'^\s*[-*+]\s+', re.M)  # 要求标记后有空白，"-40度"、"——" 不受影响
_MD_NUMBERED_RE = re.compile(r'^\s*\d{1,2}[.、)]\s+', re.M)  # 要求数字+分隔符后有空白，"1.5"、"2026.9" 不受影响
_MD_INLINE_CODE_RE = re.compile(r'`([^`\n]+?)`')
_MD_QUOTE_RE = re.compile(r'^\s{0,3}>\s?', re.M)


_EDGE_COMMA_HEAD_RE = re.compile(r'^\s*[，,][\s，,]*')
_EDGE_COMMA_TAIL_RE = re.compile(r'[\s，,]*[，,]\s*$')


def strip_edge_commas(text: str) -> str:
    """去掉回复（或单个分段）首尾的逗号：分段恰好切在逗号处、或剥掉「名字：」前缀后，
    常留下孤零零的「，」开头/结尾。只动首尾，句中逗号不碰。"""
    if not text:
        return text
    return _EDGE_COMMA_TAIL_RE.sub("", _EDGE_COMMA_HEAD_RE.sub("", text))


def strip_chat_markdown(content: str) -> str:
    """把回复文本中的 Markdown 语法降级为纯文本（加粗/斜体标记、标题、清单符号、行内代码反引号、引用符）。
    只去语法不去内容；用于群聊纯文本发送路径，保证模型偶发的清单体/加粗不原样进群。"""
    if not content:
        return content
    content = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", content)
    content = _MD_HEADER_RE.sub("", content)
    content = _MD_BULLET_RE.sub("", content)
    content = _MD_NUMBERED_RE.sub("", content)
    content = _MD_INLINE_CODE_RE.sub(lambda m: m.group(1), content)
    content = _MD_QUOTE_RE.sub("", content)
    return content


# 分段符：模型（尤其带思考的模型）习惯用 `---` / `***` / `___` / `===` 这类整行分隔线标记
# 「换一段话说」，但群聊分段只认双换行，这些符号会原样发进群。统一替换成 `\n\n`，
# 交给分段逻辑切成多条消息。只匹配「整行只由分隔符字符组成」的行，表格分隔线（|---|---|）
# 和正文里的破折号（——、「-40」）不受影响。
_SEPARATOR_LINE_RE = re.compile(r'^[ \t]*(?:[-—–_*=][ \t]*){3,}$', re.M)


_MANGA_SENTENCE = re.compile(r"([^\n。！？!?]+)[。！？!?]*")


def strip_repeated_manga_text(text: str, spoken_parts: List[str]) -> str:
    """去掉续话里与图前已发送内容完全相同的句子。"""
    spoken_sentences = {
        sentence[1].strip() for part in spoken_parts
        for sentence in _MANGA_SENTENCE.finditer(part) if sentence[1].strip()
    }
    return _MANGA_SENTENCE.sub(
        lambda sentence: "" if sentence[1].strip() in spoken_sentences else sentence[0], text,
    ).strip()


def normalize_reply_separators(content: str) -> str:
    """把整行分隔线（---、***、___、=== 等）替换为双换行，便于后续按 `\\n\\n` 自动分段。
    替换后顺手把连续空行压到最多一个空行，避免出现三段空行被拆成空消息。"""
    if not content:
        return content
    replaced = _SEPARATOR_LINE_RE.sub("\n\n", content)
    if replaced == content:
        return content
    return re.sub(r'\n{3,}', "\n\n", replaced)


def build_mailbox_notice(count: int, reply_completed: bool) -> str:
    """循环邮箱插入新消息时的 ephemeral 提醒（不落历史）。
    点名要求「在句子里自然称呼对方」：若写成「开头点名对象」，模型会执行成「名字：」前缀的
    聊天记录格式（历史消息本就是 [HH:MM] 名字: 内容 样式，模型有样学样）。提取为模块级函数便于离线测试复用。"""
    if reply_completed:
        return (
            f"[新消息提醒] 你上一条回复之后新到 {count} 条消息，见下一条。"
            "请逐条分别回应：每条各自成段，在句子里自然称呼对方来表明在回应谁（不要用「名字：」开头）；"
            "不要把不同人的话题并进同一句；与新消息无关的旧上下文不要牵扯。"
        )
    return (
        "[新消息提醒] 你上一条消息的回复尚未完成，请先完成它并单独成段；"
        f"之后对下一条中的 {count} 条新消息逐条分别回应，每条各自成段，在句子里自然称呼对方（不要用「名字：」开头）。"
    )

enc_cache: Dict[str, Encoding] = {}
os.environ["TOKENIZERS_PARALLELISM"] = "false"

# 单张图片的 token 估算（OpenAI vision 高分辨率约 765~1105，取保守值让预算裁剪留有余量）
IMAGE_TOKEN_ESTIMATE = 1000

# 文本 token 计数 LRU：token 裁剪的 while 循环会反复编码同一批消息文本，缓存消除 O(n²) 重编码
_TEXT_TOKEN_CACHE_MAX = 2048
_text_token_cache: "OrderedDict[Tuple[str, str], int]" = OrderedDict()

ChunkCallback = Callable[[str], Awaitable[None]]


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _format_stream_error(err: Any) -> str:
    """把 SSE body 内的 error 对象格式化为异常文本。

    部分网关（如 opencode zen）在 HTTP 200 的流里以 `data: {"error":{...}}` 下发上游错误，
    例如 `Streaming response failed: [400] At most 4 image(s) may be provided in one prompt.`。
    状态码优先取 error 自带字段，取不到则从 message 里的 [NNN] 提取，统一拼成 `HTTP <code>`，
    使上层按错误文本分流的判定（is_ctx_error / _is_image_limit_error 等）能够命中。
    """
    if isinstance(err, dict):
        message = str(err.get("message") or err.get("msg") or err)
        code = err.get("code") or err.get("status") or err.get("status_code")
    else:
        message = str(err)
        code = None
    if code is None:
        matched = re.search(r"\[(\d{3})\]", message)
        if matched:
            code = matched.group(1)
    return f"流式响应错误 HTTP {code}: {message}" if code else f"流式响应错误: {message}"


def _message_to_dict(message: Any) -> Dict[str, Any]:
    if isinstance(message, dict):
        d = dict(message)
    elif hasattr(message, "model_dump"):
        d = message.model_dump(exclude_none=True)
    elif hasattr(message, "dict"):
        d = message.dict(exclude_none=True)
    else:
        d = {
            "role": _get(message, "role", "assistant"),
            "content": _get(message, "content", ""),
            "tool_calls": _get(message, "tool_calls", None),
        }
        # 保留 reasoning_content（thinking 模式需要）
        reasoning_content = _get(message, "reasoning_content", None)
        if reasoning_content:
            d["reasoning_content"] = reasoning_content
    # 确保 content 不是 None；OpenAI API 要求 assistant 消息必须有 content
    if d.get("content") is None:
        d["content"] = ""
    # 修复 content 列表中 text 项缺失 text 字段的问题（Xiaomi/mimo 等 provider 可能返回 {"type":"text"} 无 text）
    # 纯文本列表简化为字符串，避免 provider 兼容性问题
    if isinstance(d.get("content"), list):
        has_non_text = any(
            isinstance(item, dict) and item.get("type") != "text"
            for item in d["content"]
        )
        for item in d["content"]:
            if isinstance(item, dict) and item.get("type") == "text" and "text" not in item:
                item["text"] = ""
        if not has_non_text:
            d["content"] = "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in d["content"]
            )
    return d


class TextGenerator(Singleton["TextGenerator"]):
    def init(self, api_keys: list, config: dict, proxy=None, base_url="", extra_prompt: str = ""):
        self.api_keys = api_keys or [""]
        # key 冷却表：scope（profile 名 / "__singleton__"）→ {key 索引: 冷却截止 monotonic 时间}。
        # 不用「粘性索引」——索引一旦前移成功也不回退，会把流量永久钉在备用 key 上。
        self._key_cooldowns: Dict[str, Dict[int, float]] = {}
        self.config = config
        self.proxy = proxy
        self.base_url = base_url
        self.extra_prompt = extra_prompt or ""
        self.protocol = ""  # "" / "openai" = OpenAI 兼容；"anthropic" = /v1/messages 原生协议
        self.last_tool_outputs: List[Dict[str, Any]] = []
        self._last_tool_outputs_by_chat: Dict[str, List[Dict[str, Any]]] = {}
        self._current_chat_key: str = ""  # 当前会话的chat_key，供工具使用
        self._current_trigger_userid: str = ""  # 当前触发用户的userid，供工具使用
        # 循环邮箱：chat_key → 待插入的新触发消息队列（插入式打断，由运行中的 stream_response 循环在轮边界批量消费）
        self._loop_mailbox: Dict[str, Deque[Dict[str, Any]]] = {}
        # chat_key → 最近一次 stream_response 工具循环的最终消息列表引用（循环内原地 append/pop，
        # matcher 在请求结束后可读到的完整状态：含邮箱插入的新触发消息、assistant tool_calls、tool 响应）
        self._last_loop_messages_by_chat: Dict[str, List[Dict[str, Any]]] = {}
        self._last_stream_usage: Optional[Dict[str, Any]] = None  # 最近一次流式请求的 usage 信息
        # 本轮 profile 是否原生多模态：决定「工具附图」要不要注入 messages
        #（纯文本 profile 会在 _completion_kwargs 里剥 image_url，注入了既白占位又白下载）
        self._current_request_multimodal: bool = True

    _SINGLETON_KEY_SCOPE = "__singleton__"  # 无 profile 快照的兼容路径使用的 key 冷却作用域

    @property
    def _current_chat_key(self) -> str:
        return _CURRENT_CHAT_KEY.get()

    @_current_chat_key.setter
    def _current_chat_key(self, value: str) -> None:
        _CURRENT_CHAT_KEY.set(str(value or ""))

    @property
    def _current_trigger_userid(self) -> str:
        return _CURRENT_TRIGGER_USERID.get()

    @_current_trigger_userid.setter
    def _current_trigger_userid(self, value: str) -> None:
        _CURRENT_TRIGGER_USERID.set(str(value or ""))

    @property
    def _key_cooldowns(self) -> Dict[str, Dict[int, float]]:
        """key 冷却表：scope（profile 稳定标识 / "__singleton__"）→ {key 索引: 冷却截止 monotonic 时间}。
        懒初始化，避免 init() 之外的代码路径（测试、启动期健康检查）拿到空属性。"""
        store = getattr(self, "_key_cooldown_store", None)
        if store is None:
            store = {}
            self._key_cooldown_store = store
        return store

    @_key_cooldowns.setter
    def _key_cooldowns(self, value: Dict[str, Dict[int, float]]) -> None:
        self._key_cooldown_store = value or {}

    @property
    def _visible_images(self) -> Dict[int, str]:
        """本次请求可见图片表 {显示编号: 原始URL}（供 vision / anime_trace 读取，ContextVar 天然并发安全）。"""
        return dict(_VISIBLE_IMAGES.get() or {})

    @_visible_images.setter
    def _visible_images(self, value: Dict[int, str]) -> None:
        table: Dict[int, str] = {}
        for k, v in (value or {}).items():
            try:
                table[int(k)] = str(v)
            except (TypeError, ValueError):
                continue
        _VISIBLE_IMAGES.set(table)

    @property
    def _current_vision_config(self) -> Dict[str, Any]:
        """视觉模型配置快照 {model, base_url, api_key, max_tokens, ...}，由 stream_response 按 profile 写入。"""
        return dict(_CURRENT_VISION_CONFIG.get() or {})

    @_current_vision_config.setter
    def _current_vision_config(self, value: Dict[str, Any]) -> None:
        _CURRENT_VISION_CONFIG.set(dict(value or {}))

    # ======== 循环邮箱（插入式打断）========
    def push_loop_input(self, chat_key: str, entry: Dict[str, Any]) -> None:
        """推入一条循环邮箱输入。entry 字段：text（按 prompt 用户消息格式预格式化，
        [HH:MM] sender: 正文，含 [回复xxx]/[图片N] 标记）、raw_text、sender、userid、
        image_urls、recorded_msg（matcher 已写入 prompt_messages 的 ChatMessageData）。"""
        if not hasattr(self, "_loop_mailbox"):
            self._loop_mailbox = {}
        self._loop_mailbox.setdefault(chat_key, deque()).append(entry)

    def drain_loop_inputs(self, chat_key: str) -> List[Dict[str, Any]]:
        """一次性取空指定会话的循环邮箱，按顺序返回全部待处理 entry。"""
        if not hasattr(self, "_loop_mailbox"):
            return []
        box = self._loop_mailbox.pop(chat_key, None)
        return list(box) if box else []

    def has_loop_inputs(self, chat_key: str) -> bool:
        """检查指定会话的循环邮箱是否有待处理输入"""
        return bool(getattr(self, "_loop_mailbox", None) and self._loop_mailbox.get(chat_key))

    async def _build_loop_batch_message(
        self,
        entries: List[Dict[str, Any]],
        img_index: int,
        multimodal_enabled: bool = True,
        profile: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], int, Dict[int, str]]:
        """把一个打断点取空的全部邮箱 entries 合并为一条 user 消息：各行 [HH:MM] sender: 正文
        按到达顺序换行拼接；[图片N] 从 img_index 起对整批连续续编，image 部件按行顺序追加
        （含图片时经 image_cache 转 data URI 组装 multipart content）。
        返回 (message, 下一张图片编号, {编号: 原始URL})，编号表供并入 _visible_images。"""
        lines: List[str] = []
        all_images: List[str] = []
        numbered: Dict[int, str] = {}
        for entry in entries:
            text = str(entry.get("text") or "").strip()
            images = [str(u) for u in (entry.get("image_urls") or []) if u]
            if images:
                base = img_index
                found = len(_IMG_MARKER_RE.findall(text))
                text = _IMG_MARKER_RE.sub(lambda m: f"[图片{int(m.group(1)) + base - 1}]", text)
                # 文本中的占位符比图片少（异常数据/纯图片消息）：追加缺失的标记
                for i in range(found, len(images)):
                    text = f"{text} [图片{base + i}]".strip()
                for i, url in enumerate(images):
                    numbered[base + i] = url
                img_index += len(images)
                all_images.extend(images)
            if text:
                lines.append(text)
        text = "\n".join(lines) or "[图片]"
        message: Dict[str, Any] = {"role": "user", "content": text}
        if all_images and multimodal_enabled:
            from . import image_cache
            media_profile = dict(profile or {})
            media_profile.setdefault("model", (getattr(self, "config", {}) or {}).get("model", ""))
            media_profile.setdefault("protocol", str(getattr(self, "protocol", "") or ""))
            # Gemini 原生协议只认 inlineData，必须 base64（http 地址会被上游 400）
            media_profile["force_base64"] = str(media_profile.get("protocol") or "").lower() == "gemini"
            resolved, media_meta = await image_cache.resolve_chat_media(all_images, profile=media_profile)
            parts: List[Dict[str, Any]] = []
            seen = set()
            for url in all_images:
                if url in seen:
                    continue
                seen.add(url)
                parts.extend(resolved.get(url) or [])
            notes = []
            noted_urls = set()
            for number, url in sorted(numbered.items()):
                if url in noted_urls or not media_meta.get(url):
                    continue
                noted_urls.add(url)
                note = image_cache.format_gif_note(number, media_meta[url])
                if note:
                    notes.append(note)
            if notes:
                text = (text + "\n" + "\n".join(notes)).strip()
            if parts:
                message["content"] = [{"type": "text", "text": text}] + parts
        return message, img_index, numbered

    def switch_profile(self, profile_name: str, profile: Dict[str, Any]) -> str:
        """切换 OpenAI 配置 profile，返回切换结果描述"""
        self.api_keys = profile.get("api_keys", [""]) or [""]
        # 显式切换 profile（如 rg model）时清掉该 profile 的 key 冷却，
        # 让新配置乖乖从第一顺位 key 开始试
        self._reset_key_cooldowns(str(profile_name or self._profile_key_id(profile)))
        self._reset_key_cooldowns(self._profile_key_id(profile))
        self.base_url = profile.get("base_url", "")
        self.use_socket_proxy = profile.get("use_socket_proxy", False)
        self.proxy = profile.get("proxy") or None
        self.protocol = str(profile.get("protocol", "") or "").strip().lower()
        self.multimodal = profile.get("multimodal", True)
        self.extra_prompt = profile.get("extra_prompt", "") or ""
        # 后处理开关统一解析（postprocess 数组 + 旧布尔字段兼容），无 profile 快照的路径也从这里读。
        # 局部导入：openai_func 在插件加载早期就被 import，模块级取 config 有循环风险。
        from .config import config as _cfg
        _flags = _cfg.profile_flags(profile)
        self.config = {
            "model": profile.get("model", ""),
            "model_mini": profile.get("model_mini", ""),
            "max_tokens": profile.get("max_tokens"),
            "temperature": profile.get("temperature"),
            "top_p": profile.get("top_p"),
            "frequency_penalty": profile.get("frequency_penalty"),
            "presence_penalty": profile.get("presence_penalty"),
            "max_summary_tokens": profile.get("max_summary_tokens", 800),
            "timeout": profile.get("timeout", 60),
            "enable_stream": _cfg.profile_enable_stream(profile),
            "reasoning_effort": profile.get("reasoning_effort"),
            "strip_thought_prefix": _flags["strip_thought_prefix"],
            "think_leak_retry": _flags["think_leak_retry"],
            "no_think": _flags["no_think"],
            "keep_reasoning": _flags["keep_reasoning"],
            "anthropic_thinking": profile.get("anthropic_thinking"),
            # 摘要/印象（model_mini）专用思考强度：**默认不配 = 请求里完全不传**，
            # 与主对话的 reasoning_effort 解耦（主对话调高不影响后台摘要）。
            "reasoning_effort_mini": profile.get("reasoning_effort_mini"),
        }
        proxy_info = f"socks:{self.proxy}" if self.use_socket_proxy and self.proxy else ("直连" if not self.proxy else self.proxy)
        protocol_info = f" | 协议: {self.protocol}" if self.protocol and self.protocol != "openai" else ""
        return f"模型: {self.config['model']} | mini: {self.config['model_mini']} | base_url: {self.base_url or '默认'} | 代理: {proxy_info}{protocol_info}"

    @staticmethod
    def _profile_key_id(profile: Dict[str, Any]) -> str:
        """profile 快照的稳定标识，用于 per-profile 的 key 冷却表"""
        name = profile.get("name")
        if name:
            return str(name)
        return f"{profile.get('base_url', '')}|{profile.get('model', '')}"

    def _prune_key_cooldowns(self, scope: str) -> Dict[int, float]:
        """清理 scope 下已到期的冷却记录，返回仍在冷却中的 {key 索引: 截止时间}"""
        cooldowns = self._key_cooldowns.get(scope)
        if not cooldowns:
            return {}
        now = time.monotonic()
        for index in [i for i, until in cooldowns.items() if until <= now]:
            cooldowns.pop(index, None)
        return cooldowns

    def _key_plan(self, scope: str, api_keys: List[str], tried: Optional[Set[int]] = None) -> Tuple[str, int]:
        """选定本次请求使用的 key，返回 (key, 索引)。

        选择顺序**恒定从第一顺位开始**：跳过仍在冷却中的 key 和本次请求内已经试过的 key。
        全部不可用时退回第一顺位（宁可复用也不要无 key 可用）。"""
        if not api_keys:
            return "", 0
        count = len(api_keys)
        if count == 1:
            return api_keys[0], 0
        cooldowns = self._prune_key_cooldowns(scope)
        tried = tried or set()
        for index in range(count):
            if index in cooldowns or index in tried:
                continue
            if index != 0:
                logger.info(
                    f"API key 顺延使用第 {index + 1}/{count} 个 | scope: {scope} | "
                    f"前序 key 冷却中或本次请求内已失败"
                )
            return api_keys[index], index
        return api_keys[0], 0

    def _mark_key_failed(self, scope: str, index: int) -> None:
        """把失败的 key 打进冷却：后续请求自动顺延，冷却到期自动回到第一顺位。"""
        self._key_cooldowns.setdefault(scope, {})[int(index)] = time.monotonic() + KEY_FAILURE_COOLDOWN_SECONDS

    def _reset_key_cooldowns(self, scope: str) -> None:
        """清空 scope 的冷却记录（profile 被显式切换/重载时调用，重新从第一顺位开始）"""
        self._key_cooldowns.pop(scope, None)

    def _current_key(self) -> str:
        """无 profile 快照的兼容路径取 key：同 _key_plan，恒定优先第一顺位"""
        key, _ = self._key_plan(self._SINGLETON_KEY_SCOPE, list(self.api_keys or [""]))
        return key

    def _request_state(self, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if profile:
            api_keys = profile.get("api_keys", [""]) or [""]
            # 后处理开关统一由 profile_flags 解析（postprocess 数组 + 旧布尔字段兼容）
            from .config import config as _cfg
            flags = _cfg.profile_flags(profile)
            request_config = {
                "model": profile.get("model", ""),
                "model_mini": profile.get("model_mini", ""),
                "max_tokens": profile.get("max_tokens"),
                "temperature": profile.get("temperature"),
                "top_p": profile.get("top_p"),
                "frequency_penalty": profile.get("frequency_penalty"),
                "presence_penalty": profile.get("presence_penalty"),
                "max_summary_tokens": profile.get("max_summary_tokens", 800),
                "timeout": profile.get("timeout", 60),
                "enable_stream": _cfg.profile_enable_stream(profile),
                "reasoning_effort": profile.get("reasoning_effort"),
                # 摘要/印象专用（默认 None = 不传），与主对话解耦，见 switch_profile 注释
                "reasoning_effort_mini": profile.get("reasoning_effort_mini"),
                # Anthropic 协议专用：adaptive thinking（新版 Claude 只认 adaptive，budget_tokens 已移除）
                "anthropic_thinking": profile.get("anthropic_thinking"),
                # 思考泄漏重试（默认关）：没回 reasoning_content 且正文超过阈值时，
                # 丢弃本轮文本原样重发一次。no_think 的 profile 本来就不该有 reasoning，不参与判定。
                "think_leak_retry": flags["think_leak_retry"],
                "think_leak_retry_chars": int(profile.get("think_leak_retry_chars") or _THINK_LEAK_RETRY_MIN_CHARS),
                "no_think": flags["no_think"],
                # 思考前缀剥离（默认关）：网关把 thought summary 当正文下发时，
                # 靠英文块 + 后续中文确认来丢弃，见 _ThoughtPrefixStripper
                "strip_thought_prefix": flags["strip_thought_prefix"],
            }
            api_key, api_key_index = self._key_plan(self._profile_key_id(profile), api_keys)
            return {
                "api_key": api_key,
                "api_key_index": api_key_index,
                "key_scope": self._profile_key_id(profile),
                "config": request_config,
                "base_url": profile.get("base_url", ""),
                "proxy": profile.get("proxy") or None,
                "use_socket_proxy": profile.get("use_socket_proxy", False),
                "multimodal": profile.get("multimodal", True),
                "protocol": str(profile.get("protocol", "") or "").strip().lower(),
                "keep_reasoning": flags["keep_reasoning"],
            }
        api_key, api_key_index = self._key_plan(self._SINGLETON_KEY_SCOPE, list(self.api_keys or [""]))
        singleton_config = dict(self.config)
        # 无 profile 的兼容路径：开关同样只从「模型配置」读，缺省关闭（阈值缺省 100 字）
        singleton_config.setdefault("think_leak_retry", False)
        singleton_config.setdefault(
            "think_leak_retry_chars",
            int(singleton_config.get("think_leak_retry_chars") or _THINK_LEAK_RETRY_MIN_CHARS),
        )
        singleton_config.setdefault("no_think", False)
        singleton_config.setdefault("strip_thought_prefix", False)
        return {
            "api_key": api_key,
            "api_key_index": api_key_index,
            "key_scope": self._SINGLETON_KEY_SCOPE,
            "config": singleton_config,
            "base_url": self.base_url,
            "proxy": self.proxy,
            "use_socket_proxy": getattr(self, "use_socket_proxy", False),
            "multimodal": getattr(self, "multimodal", True),
            "protocol": str(getattr(self, "protocol", "") or "").lower(),
            "keep_reasoning": bool(self.config.get("keep_reasoning", False)),
        }

    def _build_vision_config(self, request_profile: Optional[Dict[str, Any]], request_state: Dict[str, Any]) -> Dict[str, Any]:
        """根据本轮 profile 构造视觉模型配置快照。
        仅当主模型 multimodal=false 且配置了 model_vision 时返回非空配置，供 vision 工具读取。
        缺省复用本 profile 的 base_url / api_keys；可选覆盖 model_vision_base_url / model_vision_api_keys / model_vision_max_tokens。
        """
        if not request_profile:
            return {}
        # 原生多模态 profile 不走视觉工具
        if request_profile.get("multimodal", request_state.get("multimodal", True)):
            return {}
        vision_model = request_profile.get("model_vision")
        if not vision_model:
            return {}
        api_keys = request_profile.get("model_vision_api_keys") or request_profile.get("api_keys") or [""]
        # 视觉模型可用独立的 key 列表（model_vision_api_keys），故用独立冷却作用域：
        # 主模型 key 的冷却状态不应该影响视觉模型选 key
        vision_scope = f"{self._profile_key_id(request_profile)}#vision"
        vision_key, _ = self._key_plan(vision_scope, list(api_keys))
        return {
            "model": vision_model,
            "base_url": request_profile.get("model_vision_base_url") or request_profile.get("base_url", "") or "",
            "api_key": vision_key,
            "max_tokens": request_profile.get("model_vision_max_tokens", 1024),
            "timeout": request_profile.get("timeout", 60),
            "proxy": request_profile.get("proxy"),
            "use_socket_proxy": request_profile.get("use_socket_proxy", False),
        }

    def _completion_kwargs(
        self,
        messages: List[Dict[str, Any]],
        type: str,
        stream: bool,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_state: Optional[Dict[str, Any]] = None,
        tool_choice: Optional[Any] = None,
    ) -> Dict[str, Any]:
        state = request_state or self._request_state()
        request_config = state.get("config") or self.config
        # 为 API 请求准备消息副本：确保 assistant tool_calls 消息 content 非空
        # 避免 provider（如 Moonshot）因空 content 拒绝多轮工具调用。
        # reasoning_content 不在此剥离：跨轮历史在 stream_response 循环起始处按
        # profile keep_reasoning 统一处理，循环内 assistant 的思考链原样保留。
        api_messages: List[Dict[str, Any]] = []
        for msg in messages:
            if msg.get("role") == "assistant":
                c = msg.get("content")
                # assistant 消息 content 不能为空（Moonshot 等 provider 会 400）
                if c is None or (isinstance(c, str) and not c.strip()):
                    msg = dict(msg)
                    msg["content"] = "[无内容]"
            api_messages.append(msg)
        # 当前 profile 不支持多模态时，剥离 image_url 内容
        if not state.get("multimodal", True):
            for msg in api_messages:
                content = msg.get("content")
                if isinstance(content, list):
                    text_parts = []
                    has_image = False
                    for item in content:
                        if isinstance(item, dict):
                            if item.get("type") == "text":
                                text_parts.append(item.get("text", ""))
                            elif item.get("type") in {"image_url", "video_url"}:
                                has_image = True
                    if has_image:
                        msg["content"] = "\n".join(text_parts) if text_parts else "[图片已省略]"
        model_key = "model_mini" if type in {"summarize", "impression"} else "model"
        # model_mini 为空时回退到 model
        model_name = request_config.get(model_key, "") or request_config.get("model", "")
        kwargs: Dict[str, Any] = {
            "model": model_name,
            "messages": api_messages,
            "timeout": request_config.get("timeout", 30),
            "stream": stream,
            "api_key": state.get("api_key", ""),
        }
        if type not in {"summarize", "impression"}:
            # max_tokens 只在 profile 显式配置时才发：思考类模型会把额度耗在思考上（reasoning 也计入），
            # 一旦撞上限就 finish_reason=length、content 为空/半截，表现为「莫名不回复」。
            # 不配就交给 provider 自己的默认上限，不要在这里兜底一个 1024/4096。
            max_tokens = request_config.get("max_tokens")
            if max_tokens:
                kwargs["max_tokens"] = max_tokens
        for optional_key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
            value = request_config.get(optional_key)
            if value is not None:
                kwargs[optional_key] = value
        # reasoning_effort（如 "low"/"medium"/"high"/"max"）：聊天与摘要**分开取值**。
        # - 主对话：profile 的 `reasoning_effort`（会话级 rg model 覆盖也只作用于这里）
        # - 摘要/印象（model_mini）：profile 的 `reasoning_effort_mini`，**默认不配 = 完全不传**，
        #   交给供应商自己的默认强度 —— 主对话调高思考强度不该把后台摘要一起拖慢。
        # 需要给摘要单独指定强度时才写 `reasoning_effort_mini: high`。
        if type in {"summarize", "impression"}:
            reasoning_effort = request_config.get("reasoning_effort_mini")
        else:
            reasoning_effort = request_config.get("reasoning_effort")
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        # Anthropic 协议专用思考开关（adaptive）；其它协议忽略这个字段
        anthropic_thinking = request_config.get("anthropic_thinking")
        if anthropic_thinking:
            kwargs["anthropic_thinking"] = anthropic_thinking
        if state.get("base_url"):
            kwargs["base_url"] = state["base_url"]
        # 代理：use_socket_proxy=True 时将 proxy 作为 socks 代理地址
        effective_proxy = state.get("proxy") if (state.get("proxy") and state.get("use_socket_proxy")) else None
        if effective_proxy:
            kwargs["proxy"] = effective_proxy
        if tools:
            kwargs["tools"] = tools
            # tool_choice：None 默认 "auto"；"" 完全省略该字段（provider 不支持 tool_choice 的降级重试）；
            # 其余值（"none" / 指定函数的 dict）原样透传
            if tool_choice is None:
                kwargs["tool_choice"] = "auto"
            elif tool_choice != "":
                kwargs["tool_choice"] = tool_choice
        # 传输协议（openai / anthropic）：只在请求层消费，不会出现在 provider body 里
        protocol = str(state.get("protocol") or "").lower()
        if protocol:
            kwargs["protocol"] = protocol
        return kwargs

    def _normalize_prompt(self, prompt, custom: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        custom = custom or {}
        if isinstance(prompt, list):
            for msg in prompt:
                if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                    # 修复 content 列表中 text 项缺失 text 字段的问题
                    for item in msg["content"]:
                        if isinstance(item, dict) and item.get("type") == "text" and "text" not in item:
                            item["text"] = ""
                    has_non_text = any(
                        isinstance(item, dict) and item.get("type") != "text"
                        for item in msg["content"]
                    )
                    if not has_non_text:
                        # 如果 content 列表中只有 text 项（没有 image_url 等），转换为纯字符串
                        # 提高与不支持多部分内容格式的 API（如 Xiaomi MiMo）的兼容性
                        text_parts = [
                            item.get("text", "")
                            for item in msg["content"]
                            if isinstance(item, dict) and item.get("type") == "text"
                        ]
                        msg["content"] = "\n".join(text_parts) if text_parts else ""
                    else:
                        # 有非 text 项（如图片）时，确保 text 项不为空，避免 Xiaomi 等 provider 报错
                        text_items = [
                            item for item in msg["content"]
                            if isinstance(item, dict) and item.get("type") == "text"
                        ]
                        if text_items and all(not (item.get("text") or "").strip() for item in text_items):
                            text_items[0]["text"] = "[图片]"
                        elif text_items:
                            for ti in text_items:
                                if not (ti.get("text") or "").strip():
                                    ti["text"] = "[图片]"
            # Moonshot 等 provider 要求 assistant 消息 content 非空，填充占位符
            for msg in prompt:
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    c = msg.get("content")
                    if c is None or (isinstance(c, str) and not c.strip()):
                        msg["content"] = "[无内容]"
            return prompt
        return [
            {"role": "system", "content": f"You must strictly follow the user's instructions to give {custom.get('bot_name', 'bot')}'s response."},
            {"role": "user", "content": prompt},
        ]

    async def _request_openai_compatible(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """直接调用 OpenAI-compatible API，不依赖 litellm"""
        import httpx

        # 浅拷贝避免 pop 污染调用方的 kwargs
        kwargs = dict(kwargs)

        model = kwargs.pop("model")
        messages = kwargs.pop("messages")
        stream = kwargs.pop("stream", False)
        base_url = kwargs.pop("base_url", "https://api.openai.com/v1")
        proxy = kwargs.pop("proxy", None)
        timeout = kwargs.pop("timeout", 30)
        api_key = kwargs.pop("api_key", None) or self._current_key()
        tools = kwargs.pop("tools", None)
        tool_choice = kwargs.pop("tool_choice", None)

        # 构建 URL
        url = f"{base_url.rstrip('/')}/chat/completions"

        # 构建请求头
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        headers.update(_build_provider_headers(base_url))

        # 构建请求体
        body: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
        }

        # 添加可选参数
        if "temperature" in kwargs:
            body["temperature"] = kwargs["temperature"]
        if "max_tokens" in kwargs:
            body["max_tokens"] = kwargs["max_tokens"]
        for optional_key in ("top_p", "frequency_penalty", "presence_penalty", "reasoning_effort"):
            if optional_key in kwargs:
                body[optional_key] = kwargs[optional_key]
        if tools:
            body["tools"] = tools
            if tool_choice:
                body["tool_choice"] = tool_choice

        # 构建 httpx 客户端
        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(timeout),
        }
        if proxy:
            client_kwargs["proxy"] = proxy

        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(url, headers=headers, json=body)
            if response.status_code >= 400:
                body_text = response.text[:1000]
                raise RuntimeError(f"HTTP {response.status_code}: {body_text}")
            return response.json()

    async def _stream_iter_openai(self, kwargs: Dict[str, Any], sink: Optional[Dict[str, Any]] = None):
        """流式调用 OpenAI-compatible API YIELD 每个 SSE chunk。
        read 超时在每个 chunk 到达时重置，总体响应时间硬上限 5 分钟。

        `sink` 收集首 token 超时诊断用的事实：响应头到达耗时、HTTP 状态码、已收到的 SSE 行数。
        超时时上游不会有任何报错（是本地 wait_for 触发的），只能靠这些事实判断卡在哪一段。"""
        import httpx

        # 浅拷贝避免 pop 污染调用方的 kwargs
        kwargs = dict(kwargs)

        model = kwargs.pop("model")
        messages = kwargs.pop("messages")
        base_url = kwargs.pop("base_url", "https://api.openai.com/v1")
        proxy = kwargs.pop("proxy", None)
        timeout = kwargs.pop("timeout", 30)
        api_key = kwargs.pop("api_key", None) or self._current_key()
        tools = kwargs.pop("tools", None)
        tool_choice = kwargs.pop("tool_choice", None)

        url = f"{base_url.rstrip('/')}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        headers.update(_build_provider_headers(base_url))

        body: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        if "temperature" in kwargs:
            body["temperature"] = kwargs["temperature"]
        if "max_tokens" in kwargs:
            body["max_tokens"] = kwargs["max_tokens"]
        for optional_key in ("top_p", "frequency_penalty", "presence_penalty", "reasoning_effort"):
            if optional_key in kwargs:
                body[optional_key] = kwargs[optional_key]
        if tools:
            body["tools"] = tools
            if tool_choice:
                body["tool_choice"] = tool_choice

        # connect/write/pool 用固定值，read 用配置值（每个 chunk 重置）
        http_timeout = httpx.Timeout(
            connect=10.0,
            read=float(timeout),
            write=30.0,
            pool=10.0,
        )
        client_kwargs: Dict[str, Any] = {"timeout": http_timeout}
        if proxy:
            client_kwargs["proxy"] = proxy

        MAX_TOTAL_SECONDS = 300.0  # 总体响应时间硬上限 5 分钟
        start_time = time.monotonic()
        if sink is not None:
            sink["url"] = url
            sink["connect_started"] = True

        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                if sink is not None:
                    sink["http_status"] = response.status_code
                    sink["headers_ms"] = int((time.monotonic() - start_time) * 1000)
                    sink["resp_headers"] = {
                        k: v for k, v in response.headers.items()
                        if k.lower() in ("content-type", "x-request-id", "cf-ray", "server", "retry-after")
                    }
                if response.status_code >= 400:
                    body_text = (await response.aread()).decode("utf-8", errors="replace")[:1000]
                    raise RuntimeError(f"HTTP {response.status_code}: {body_text}")
                async for line in response.aiter_lines():
                    # 总体时间硬上限
                    if time.monotonic() - start_time > MAX_TOTAL_SECONDS:
                        raise RuntimeError(f"流式响应超过总时间上限 {MAX_TOTAL_SECONDS:.0f}s，已中断")
                    line = line.strip()
                    if not line:
                        continue
                    if sink is not None:
                        sink["sse_lines"] = sink.get("sse_lines", 0) + 1
                    if line.startswith("data: "):
                        line = line[6:]
                    if line == "[DONE]":
                        break
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue

    async def _acompletion(self, **kwargs) -> Dict[str, Any]:
        protocol = str(kwargs.get("protocol") or "").lower()
        if protocol == "anthropic":
            return await self._request_anthropic(kwargs)
        if protocol == "gemini":
            return await self._request_gemini(kwargs)
        return await self._request_openai_compatible(kwargs)

    async def _request_gemini(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """非流式调用 Gemini 原生 `:generateContent`，返回 OpenAI chat.completion 结构。"""
        import httpx
        from . import gemini_func

        kwargs = dict(kwargs)
        kwargs.pop("protocol", None)
        kwargs["stream"] = False
        timeout = kwargs.get("timeout", 30)
        proxy = kwargs.get("proxy")
        url, headers, body = gemini_func.build_request(kwargs)
        headers.update(_build_provider_headers(str(kwargs.get("base_url") or "")))

        client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(float(timeout))}
        if proxy:
            client_kwargs["proxy"] = proxy
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(url, headers=headers, json=body)
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}: {response.text[:1000]}")
            return gemini_func.message_to_completion(response.json())

    async def _stream_iter_gemini(self, kwargs: Dict[str, Any], sig_sink: Dict[str, Any]):
        """流式调用 Gemini 原生 `:streamGenerateContent?alt=sse`，YIELD OpenAI 同构 chunk。"""
        import httpx
        from . import gemini_func

        kwargs = dict(kwargs)
        kwargs.pop("protocol", None)
        kwargs["stream"] = True
        timeout = kwargs.get("timeout", 30)
        proxy = kwargs.get("proxy")
        base_url = str(kwargs.get("base_url") or "")
        url, headers, body = gemini_func.build_request(kwargs)
        headers.update(_build_provider_headers(base_url))

        http_timeout = httpx.Timeout(connect=10.0, read=float(timeout), write=30.0, pool=10.0)
        client_kwargs: Dict[str, Any] = {"timeout": http_timeout}
        if proxy:
            client_kwargs["proxy"] = proxy

        MAX_TOTAL_SECONDS = 300.0
        start_time = time.monotonic()
        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                if response.status_code >= 400:
                    body_text = (await response.aread()).decode("utf-8", errors="replace")[:1000]
                    raise RuntimeError(f"HTTP {response.status_code}: {body_text}")
                async for chunk in gemini_func.stream_to_openai_chunks(response, sig_sink):
                    if time.monotonic() - start_time > MAX_TOTAL_SECONDS:
                        raise RuntimeError(f"流式响应超过总时间上限 {MAX_TOTAL_SECONDS:.0f}s，已中断")
                    yield chunk

    async def _request_anthropic(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """非流式调用 Anthropic `/v1/messages`，返回 OpenAI chat.completion 结构。"""
        import httpx
        from . import anthropic_func

        kwargs = dict(kwargs)
        kwargs.pop("protocol", None)
        timeout = kwargs.get("timeout", 30)
        proxy = kwargs.get("proxy")
        url, headers, body = anthropic_func.build_request(kwargs)
        headers.update(_build_provider_headers(str(kwargs.get("base_url") or "")))

        client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(float(timeout))}
        if proxy:
            client_kwargs["proxy"] = proxy
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(url, headers=headers, json=body)
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}: {response.text[:1000]}")
            return anthropic_func.message_to_completion(response.json())

    async def _stream_iter_anthropic(self, kwargs: Dict[str, Any], sink: Optional[Dict[str, Any]] = None):
        """流式调用 Anthropic `/v1/messages`，YIELD 与 OpenAI chunk 同构的字典。

        `sink` 收集本轮 thinking block（含 signature），供上层挂在 assistant 消息上回传。"""
        import httpx
        from . import anthropic_func

        kwargs = dict(kwargs)
        kwargs.pop("protocol", None)
        kwargs["stream"] = True
        timeout = kwargs.get("timeout", 30)
        proxy = kwargs.get("proxy")
        base_url = str(kwargs.get("base_url") or "")
        url, headers, body = anthropic_func.build_request(kwargs)
        headers.update(_build_provider_headers(base_url))

        http_timeout = httpx.Timeout(connect=10.0, read=float(timeout), write=30.0, pool=10.0)
        client_kwargs: Dict[str, Any] = {"timeout": http_timeout}
        if proxy:
            client_kwargs["proxy"] = proxy

        MAX_TOTAL_SECONDS = 300.0
        start_time = time.monotonic()
        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                if response.status_code >= 400:
                    body_text = (await response.aread()).decode("utf-8", errors="replace")[:1000]
                    raise RuntimeError(f"HTTP {response.status_code}: {body_text}")
                async for chunk in anthropic_func.stream_to_openai_chunks(response, sink):
                    if time.monotonic() - start_time > MAX_TOTAL_SECONDS:
                        raise RuntimeError(f"流式响应超过总时间上限 {MAX_TOTAL_SECONDS:.0f}s，已中断")
                    yield chunk

    async def _stream_once(
        self,
        messages: List[Dict[str, Any]],
        type: str,
        tools: Optional[List[Dict[str, Any]]],
        on_text: Optional[ChunkCallback],
        on_reasoning: Optional[ChunkCallback],
        request_state: Optional[Dict[str, Any]] = None,
        on_tool_call: Optional[Callable] = None,
        tool_choice: Optional[Any] = None,
    ) -> Tuple[str, List[Dict[str, Any]], str]:
        kwargs = self._completion_kwargs(messages, type, True, tools, request_state, tool_choice=tool_choice)
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_call_chunks: Dict[int, Dict[str, Any]] = {}
        last_usage: Optional[Dict[str, Any]] = None
        tool_call_notified = False  # 本轮是否已通知过工具调用（每个流式轮只通知一次）

        # 传输协议分流：anthropic 走 /v1/messages 原生协议，但产出与 OpenAI chunk 同构，
        # 下面的文本/reasoning/工具增量处理完全复用
        protocol = str(kwargs.get("protocol") or "").lower()
        gemini_sig: Dict[str, Any] = {}
        anthropic_sink: Dict[str, Any] = {}
        stream_diag: Dict[str, Any] = {}
        if protocol == "anthropic":
            stream_iter = self._stream_iter_anthropic(kwargs, anthropic_sink)
        elif protocol == "gemini":
            stream_iter = self._stream_iter_gemini(kwargs, gemini_sig)
        else:
            stream_iter = self._stream_iter_openai(kwargs, stream_diag)
        # 流式超时语义（2026-11）：两层计时，正文/工具输出开始即全部停表——
        # 1) 首 token：FIRST_TOKEN_TIMEOUT_SECONDS 内无任何 chunk → 首 token 超时；
        # 2) 思考阶段保底：自请求起算累计不超过 profile timeout（含 reasoning 与首 token 等待），
        #    期间只收到 reasoning 未收到正文/工具输出，超时 → ThinkPhaseTimeoutError。
        # 正文（content）或工具输出（tool_calls）一旦开始，本轮不再计时（由 httpx read
        # 超时兜底连接级死等）。
        _think_timeout = float(kwargs.get("timeout") or 180)
        # 首 token 预算：默认 30s；超时后 stream_response 会置 request_state 覆盖为 60s 重试一次
        _first_token_budget = FIRST_TOKEN_TIMEOUT_SECONDS
        if request_state is not None:
            _first_token_budget = float(request_state.get("_first_token_timeout") or FIRST_TOKEN_TIMEOUT_SECONDS)
        _stream_start = time.monotonic()
        _first_chunk_seen = False
        _output_started = False
        _stream_aiter = stream_iter.__aiter__()
        while True:
            if not _first_chunk_seen:
                _wait: Optional[float] = _first_token_budget
            elif not _output_started:
                _wait = max(0.1, _think_timeout - (time.monotonic() - _stream_start))
            else:
                _wait = None
            try:
                if _wait is None:
                    chunk = await _stream_aiter.__anext__()
                else:
                    chunk = await asyncio.wait_for(_stream_aiter.__anext__(), timeout=_wait)
            except asyncio.TimeoutError as _te:
                if not _first_chunk_seen:
                    raise FirstTokenTimeoutError(
                        f"流式首 token 超过 {_first_token_budget:.0f}s 未到达，判定上游挂起"
                        + _first_token_diag(kwargs, stream_diag, _stream_start)
                    ) from _te
                raise ThinkPhaseTimeoutError(
                    f"思考阶段超过 {_think_timeout:.0f}s 未产出正文，判定本轮超时"
                    + _first_token_diag(kwargs, stream_diag, _stream_start)
                ) from _te
            except StopAsyncIteration:
                break
            if not _first_chunk_seen:
                _first_chunk_seen = True
            # provider 以 HTTP 200 在流内下发上游错误（该 chunk 既无 choices 也无 usage）：
            # 若继续静默跳过，本轮会以空内容“成功”返回，上层拿不到任何错误、也不会重试，
            # 表现为机器人一声不吭。抬成异常交由 stream_response 的 except 统一处理。
            stream_error = _get(chunk, "error")
            if stream_error:
                raise RuntimeError(_format_stream_error(stream_error))
            choices = _get(chunk, "choices", [])
            if not choices:
                # 空 choices 可能是携带 usage 的最终 chunk
                usage = _get(chunk, "usage")
                if usage:
                    last_usage = usage
                continue
            delta = _get(choices[0], "delta", {})
            # 正文或工具输出开始 → 思考阶段计时停止（此后不再计本轮超时）
            if _get(delta, "content") or _get(delta, "tool_calls"):
                _output_started = True

            reasoning = _get(delta, "reasoning_content") or _get(delta, "reasoning") or ""
            if reasoning:
                reasoning_parts.append(str(reasoning))
                if on_reasoning:
                    await on_reasoning(str(reasoning))

            content = _get(delta, "content") or ""
            if content:
                content = str(content)
                content_parts.append(content)
                if on_text:
                    await on_text(content)

            for tool_call in _get(delta, "tool_calls", []) or []:
                idx = int(_get(tool_call, "index", 0))
                state = tool_call_chunks.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if on_tool_call and not tool_call_notified:
                    tool_call_notified = True
                    await on_tool_call(tool_call)
                call_id = _get(tool_call, "id", "")
                if call_id:
                    state["id"] = str(call_id)
                function = _get(tool_call, "function", {}) or {}
                if _get(function, "name"):
                    state["function"]["name"] += str(_get(function, "name"))
                    # 修复 provider 重复发送 name chunk 导致的双拼（如 generate_anima_imagegenerate_anima_image）
                    name = state["function"]["name"]
                    half = len(name) // 2
                    if half > 0 and name[:half] == name[half:]:
                        state["function"]["name"] = name[:half]
                if _get(function, "arguments"):
                    state["function"]["arguments"] += str(_get(function, "arguments"))

            # 某些 provider 在最后一个 choice chunk 中携带 usage
            usage = _get(chunk, "usage")
            if usage:
                last_usage = usage

        self._last_stream_usage = last_usage
        # Gemini 原生协议：把本轮 thoughtSignature 交给上层，工具轮/后续轮原样回传
        if gemini_sig.get("_gemini_thought_signature") and request_state is not None:
            request_state["_gemini_thought_signature"] = gemini_sig["_gemini_thought_signature"]
        # Anthropic 协议：thinking block（含 signature）必须原样带进下一轮
        if anthropic_sink.get("_anthropic_thinking_blocks") and request_state is not None:
            request_state["_anthropic_thinking_blocks"] = anthropic_sink["_anthropic_thinking_blocks"]
        # 统计本次请求的 token 消耗（按实际模型名分桶）
        try:
            from .stats import stats
            stats.record_model_usage(kwargs.get("model"), last_usage)
        except Exception:
            pass
        return (
            "".join(content_parts),
            [v for _, v in sorted(tool_call_chunks.items()) if v["function"]["name"] or v.get("id")],
            "".join(reasoning_parts),
        )

    async def _complete_once(
        self,
        messages: List[Dict[str, Any]],
        type: str,
        tools: Optional[List[Dict[str, Any]]],
        request_state: Optional[Dict[str, Any]] = None,
        on_tool_call: Optional[Callable] = None,
        tool_choice: Optional[Any] = None,
    ) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
        kwargs = self._completion_kwargs(messages, type, False, tools, request_state, tool_choice=tool_choice)
        response = await self._acompletion(**kwargs)
        message = _get(_get(response, "choices", [])[0], "message", {})
        message_dict = _message_to_dict(message)
        content = str(message_dict.get("content") or "")
        tool_calls = message_dict.get("tool_calls") or []
        if tool_calls and on_tool_call:
            await on_tool_call(tool_calls)
        # 统计非流式请求的 token 消耗
        usage = _get(response, "usage")
        self._last_stream_usage = usage
        # Gemini 原生协议：把 thoughtSignature 交给上层，下一轮原样回传该 assistant 消息
        gemini_sig = message_dict.get("_gemini_thought_signature")
        if gemini_sig and request_state is not None:
            request_state["_gemini_thought_signature"] = gemini_sig
        # Anthropic 协议：thinking block（含 signature）同样要随 assistant 消息带下去
        anthropic_thinking = message_dict.get("_anthropic_thinking_blocks")
        if anthropic_thinking and request_state is not None:
            request_state["_anthropic_thinking_blocks"] = anthropic_thinking
        try:
            from .stats import stats
            stats.record_model_usage(kwargs.get("model"), usage)
        except Exception:
            pass
        return content, tool_calls, message_dict

    async def _execute_tool_calls(self, messages: List[Dict[str, Any]], tool_calls: List[Dict[str, Any]], plugin_config) -> None:
        # 本轮工具附图（只认显式声明 into_context 的附件，避免 pixiv 搜图等既有工具
        # 被动多带图）：先收齐，循环结束统一追加一条 user 消息，避免连发多条。
        _ctx_imgs: List[Dict[str, Any]] = []
        for idx, tool_call in enumerate(tool_calls):
            function = _get(tool_call, "function", {}) or {}
            name = _get(function, "name", "")
            raw_args = _get(function, "arguments", "{}") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                args = {"raw": raw_args}

            logger.info(f"[工具调用] {name}({json.dumps(args, ensure_ascii=False)})")
            tool_call_id = _get(tool_call, "id", "") or ""
            if not tool_call_id:
                tool_call_id = f"call_{idx}"
            # 统计工具调用次数（无论成功失败）
            try:
                from .stats import stats
                stats.inc_tool_call(name)
            except Exception:
                pass
            try:
                tool_content, attachments = await execute_tool(name, args, plugin_config)
                logger.info(f"[工具返回] {name} → {tool_content[:200]}{'...' if len(tool_content) > 200 else ''}")
            except Exception as e:
                logger.error(f"[工具调用失败] {name}(tool_call_id={tool_call_id}): {e}")
                tool_content = f"工具调用失败: {e}"
                attachments = []
            chat_key = self._current_chat_key
            if chat_key:
                if not hasattr(self, "_last_tool_outputs_by_chat"):
                    self._last_tool_outputs_by_chat = {}
                self._last_tool_outputs_by_chat.setdefault(chat_key, []).extend(attachments)
            else:
                self.last_tool_outputs.extend(attachments)
            messages.append({"role": "tool", "tool_call_id": tool_call_id, "name": name, "content": tool_content})
            for o in attachments:
                if (isinstance(o, dict) and o.get("into_context")
                        and o.get("type") == "image" and o.get("url")):
                    _ctx_imgs.append(o)
        if _ctx_imgs:
            await self._inject_tool_images(messages, _ctx_imgs)

    async def _inject_tool_images(self, messages: List[Dict[str, Any]], outputs: List[Dict[str, Any]]) -> None:
        """把工具附带的图片作为一条 user 消息追加进本轮 messages，让多模态主模型直接看图。

        追踪语义与用户发图一致：
          * 单张图下载失败只跳过该张（等价于「剥离」），全部失败则整条消息不追加，
            工具的文字结果（正文/评论）照常保留，不因配图拖垮整次抓取；
          * 图片登记进 _visible_images（接在现有最大编号之后），文本里给 [图片N]，
            这样纯文本 profile 配了 model_vision 时 vision 工具仍能按编号取图；
          * 纯文本 profile 直接跳过——请求层会剥 image_url，注入了既白占位又白下载。
        纯图片 400 由 stream_response 既有的剥图重试兜底（剥掉本轮全部 image_url）。
        """
        if not getattr(self, "_current_request_multimodal", True):
            return
        urls: List[str] = []
        for o in outputs:
            u = str(o.get("url") or "")
            if u and u not in urls:
                urls.append(u)
        if not urls:
            return
        from . import image_cache
        try:
            # 强制 base64：小红书等图床的 URL 带时效签名，provider 侧拉取易失败，
            # 本地下载已验证可行（单图 200KB 级），一次到底省掉 400 往返。
            resolved = await image_cache.resolve_urls_keep_order(urls, force_base64=True)
        except Exception as e:
            logger.warning(f"[工具附图] 下载失败，已跳过: {e!r}")
            return
        pairs = [(u, r) for u, r in zip(urls, list(resolved or [])) if r]
        if not pairs:
            return

        table = dict(self._visible_images or {})
        idx = (max(table) + 1) if table else 1
        first_idx = idx
        lines = ["[工具附图] 以下是工具刚抓到的图片，按顺序编号；可以直接依据画面内容回答用户，不必再调 vision。"]
        content: List[Dict[str, Any]] = []
        for u, data_uri in pairs[:_TOOL_CONTEXT_IMAGE_LIMIT]:
            lines.append(f"[图片{idx}]")
            table[idx] = u
            idx += 1
            content.append({"type": "image_url", "image_url": {"url": data_uri}})
        self._visible_images = table
        content.insert(0, {"type": "text", "text": "\n".join(lines)})
        messages.append({"role": "user", "content": content})
        logger.info(f"[工具附图] 已注入 {len(content) - 1} 张图片（编号 {first_idx}-{idx - 1}）")

    async def stream_response(
        self,
        prompt,
        type: str = "chat",
        custom: Optional[Dict[str, Any]] = None,
        plugin_config=None,
        request_profile: Optional[Dict[str, Any]] = None,
        on_text: Optional[ChunkCallback] = None,
        on_reasoning: Optional[ChunkCallback] = None,
        on_tool_call: Optional[Callable] = None,
        on_reply_complete: Optional[Callable[[str, List[Dict[str, Any]], Optional[List[Dict[str, Any]]]], Awaitable[None]]] = None,
        before_manga_draw: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Tuple[str, bool, List[Dict[str, Any]], str]:
        custom = custom or {}
        # 逐 dict 浅拷贝即可：循环内对消息的所有改动（reasoning pop、图片剥离、空 content 填充）
        # 都是 dict 级替换而非原地改嵌套列表，调用方的 prompt 对象保持请求前快照不被污染。
        messages = [dict(m) for m in self._normalize_prompt(prompt, custom)]
        request_chat_key = self._current_chat_key
        # 驻留循环消息列表引用：循环内只做原地 append/pop，请求结束后 matcher 读到的即最终完整状态
        #（含循环邮箱插入的新触发消息与工具调用段），写入 latest.json 的 loop_messages 便于排查。
        if request_chat_key:
            self._last_loop_messages_by_chat[request_chat_key] = messages
        request_trigger_userid = self._current_trigger_userid
        request_state = self._request_state(request_profile)
        # 本次请求内已试过的 key 索引：key 级失败时顺延到下一个 key 重试，避免一个坏 key
        # 直接把整条回复判死（顺延顺序仍是第一顺位优先）
        _tried_key_indices: Set[int] = {int(request_state.get("api_key_index", 0))}
        # 跨轮持久化历史中的 reasoning 默认剥离（profile keep_reasoning=true 才保留，
        # 兼容不接受该字段的 provider）；本循环内 append 的 assistant 消息在此之后产生，
        # 思考链在同一 user turn 的工具循环内天然保留，保证多步工具任务连贯。
        if not request_state.get("keep_reasoning", False):
            for _m in messages:
                _m.pop("reasoning_content", None)
        # 视觉工具快照：本次请求可见图片表 + 视觉模型配置，按本轮 profile 钉死，避免多群并发串数据。
        # visible_images 由 matcher 在调用 stream_response 前写入；这里重新置位以绑定到本次请求的上下文。
        self._visible_images = dict(self._visible_images or {})
        self._current_vision_config = self._build_vision_config(request_profile, request_state)
        # 本轮是否原生多模态：工具附图注入的唯一开关（纯文本 profile 剥图，跳过注入）
        self._current_request_multimodal = bool(request_state.get("multimodal", True))
        self.last_tool_outputs = []
        if request_chat_key:
            self._last_tool_outputs_by_chat[request_chat_key] = []
        # 触发句（最后一条 user 消息）先算出来：画图关键词与 MOSS 触发都要用它，
        # 供 force 模式区分 anima / moss 两套强制提示。
        _DRAWING_KEYWORDS = ("画", "draw", "改图", "重画", "来一张", "整一张")
        _trigger_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                c = msg.get("content", "")
                if isinstance(c, list):
                    c = " ".join(
                        item.get("text", "") for item in c
                        if isinstance(item, dict) and item.get("type") == "text"
                    )
                _trigger_text = str(c or "")
                break
        _has_draw_request = any(kw in _trigger_text.lower() for kw in _DRAWING_KEYWORDS)
        # 点名了某个画图模型（moss / seed / nb3c …）且本群开通了它：
        # force 模式要注入「用该模型」的强制提示，不能把点名请求推回 generate_anima_image。
        # 没点名模型的作画请求走 _FORCE_DRAW_HINT_TEXT（明确告知用 anima）。
        from .llm_tool_plugins import external_draw as _xdraw
        _xdraw_model = None
        if type == "chat" and bool(request_chat_key) and _xdraw.is_enabled():
            _named = _xdraw.mentions_draw_model(_trigger_text)
            if _named:
                _ok, _ = _xdraw.check_allowed(request_chat_key, _named)
                if _ok:
                    _xdraw_model = _named
        tool_schemas = (
            get_tool_schemas(plugin_config, request_chat_key)
            if plugin_config and type == "chat" else []
        )
        max_rounds = getattr(plugin_config, "LLM_MAX_TOOL_ROUNDS", 0) if plugin_config else 0
        max_total_tool_calls = getattr(plugin_config, "LLM_MAX_TOTAL_TOOL_CALLS", MAX_TOTAL_TOOL_CALLS) if plugin_config else MAX_TOTAL_TOOL_CALLS

        intermediate_texts: List[str] = []
        tool_messages: List[Dict[str, Any]] = []
        final_reasoning_content = ""

        # 工具调用计数器
        total_tool_calls = 0  # 总工具调用次数
        search_tool_calls = 0  # 联网搜索工具调用次数
        has_draw_call = False  # 是否已调用过画图工具（generate_anima_image / generate_external_image）
        _allow_terminal_tools = False  # 工具超限后进入终端阶段：允许终端工具（画图/记忆）单次调用后收尾
        _terminal_wrapup_pending = False  # 终端工具已执行一次，下一轮为无工具收尾轮（tool_choice="none"）
        _bad_json_retries = 0  # 工具参数 JSON 全丢的重试次数（≤1，第二次撤工具强制出文本）
        _tool_choice_dropped = False  # provider 不支持 tool_choice（400）后置 True，后续轮完全省略该字段
        _force_draw_hint_injected = False  # force 模式的尾部强制画图提示是否已注入（仅一次）
        _reasoning_stripped = False  # keep_reasoning=true 但 provider 400 拒绝 reasoning_content 后置 True，剥离重试一次
        internal_control_injected = False  # 是否向模型注入过内部控制提示
        _round_limit_injected = False  # 轮数上限提示是否已注入（同一最后一轮内的各种 continue 重试不重复追加）
        _markup_leak_retries = 0  # 正文泄漏工具调用标记（DSML/XML）后的重试次数（≤1）
        _drop_tools_this_round = False  # 泄漏重试轮：整段去掉 tools（一次性标志，读取后即清零）
        _transient_retries = 0  # 上游瞬时故障（5xx/连接断开）已重试次数，上限 len(_TRANSIENT_RETRY_DELAYS)
        _first_token_retried = False  # 首 token 超时的专属重试（放宽到 60s）是否已用过
        # 思考泄漏重试（profile `think_leak_retry`，默认仅 kimi 系）：没收到 reasoning_content
        # 却输出了长正文 → 判定思考混进了正文，丢弃本轮文本原样重发一次（整个请求只重发一次）。
        # no_think=true 的 profile 本来就不该回 reasoning，不参与判定；摘要/印象等后台任务也不做
        # （重发只会白烧额度，且它们的输出另有 `_clean_llm_text` 兜底）。
        _think_leak_retries = 0
        _think_leak_cfg = request_state.get("config") or {}
        _think_leak_chars = int(_think_leak_cfg.get("think_leak_retry_chars") or _THINK_LEAK_RETRY_MIN_CHARS)
        _think_leak_retry_enabled = (
            type == "chat"
            and bool(_think_leak_cfg.get("think_leak_retry", False))
            and not bool(_think_leak_cfg.get("no_think", False))
        )
        # 上游内容审查拦截：阶梯用尽后置 True，本轮不再重试（同时给下面的「疑似 ctx 错误 → 剥图
        # 重试」分支加闸，避免白折腾一次）
        _content_review_blocked = False
        _review_model_switched = False  # 审查阶梯是否已用过「保留图片 + 换 model_mini」这一步
        _review_original_model = ""  # 审查发生前的原模型名（剥图后换回它重试）
        _review_nonstream_retried = False  # 审查阶梯是否已用过「同模型关流式重试本轮」这一步
        _force_nonstream_round = False  # 一次性标志：置位后下一轮请求改走非流式（读取后即清零）
        # 本轮是否已产生对外副作用（已流出文字 / 已执行工具 / 已落库）：普通错误据此避免
        # 重复发消息、重复跑画图；内容审查例外，可保留已完成的工具链只重发当前模型请求。
        # 用 dict 存放，嵌套函数里无需 nonlocal 声明即可置位。
        _round_fx = {"text": False, "tools": False}

        # 画图关键词已在 schema 构建前算好（_trigger_text / _has_draw_request）

        # 画图工具常驻注册（auto/on/force 与漫画模式），仅 off 模式过滤；
        # 调用时机改由工具 description 与 S1 画图行为规则约束，保持 tools 数组稳定以最大化缓存命中
        from .llm_tool_plugins import anima_generate as _ag
        _draw_mode = _ag.get_chat_mode(request_chat_key) if request_chat_key else "auto"
        send_context = _ag.current_send_context()
        _is_manga = (
            bool(send_context.get("manga_mode"))
            if request_chat_key and send_context.get("chat_key") == request_chat_key
            else bool(request_chat_key and _ag.get_manga_mode(request_chat_key))
        )
        if not _is_manga and _draw_mode == "off":
            # danbooru_search 只服务于画图时的作画标签确定，随画图工具一起进出，避免闲聊轮白占工具位
            tool_schemas = [s for s in tool_schemas if s.get("function", {}).get("name") not in _DRAW_ONLY_TOOLS]
        # force 模式 + 画图关键词：尾部注入强制画图提示（不用 tool_choice——主流 provider
        # 在思考模式下均不兼容强制指定，会 400；提示词强制 + matcher 伪造编号拦截兜底）。
        # 仅限 type == "chat"：摘要/印象也走本函数（chat_summary.get_response），它们不带 tools，
        # 注入画图提示纯属污染 prompt 白烧 token。且 request_chat_key 是实例态（上一次群聊留下的
        # key），后台任务会顺带继承那个群的 force 模式——曾在 force 群连刷多行同类日志。
        _force_draw_request = (type == "chat" and _draw_mode == "force" and _has_draw_request)

        _image_format_retried = False  # 上游拒绝图片格式时，仅原位转换重试一次
        _video_fallback_used = False  # provider 400 拒绝 video_url 时，原位换成同帧拼图一次
        _image_stripped = False  # 工具调用后续轮是否已剥离图片
        _bad_images_logged = False  # 跳过黑名单图片的日志只打一次（每轮都会过滤）
        _single_stripped_url: Optional[str] = None  # 本次请求只剥了一张图时的候选坏图，成功即登记

        # 工具循环终止保护：轮数闸门（LLM_MAX_TOOL_ROUNDS）+ 时间闸门（LLM_TOOL_LOOP_MAX_SECONDS）
        _tool_loop_max_seconds = getattr(plugin_config, "LLM_TOOL_LOOP_MAX_SECONDS", 180) if plugin_config else 180
        loop_start = time.monotonic()

        round_idx = 0
        round_tool_choice: Any = None  # 本轮请求的 tool_choice（None=默认 auto，"none"=强制出文本，""=省略字段）

        _all_reply_texts: List[str] = []  # 本次循环已完成的全部回复文本（逐轮落库，返回值保留全部文本）
        _entries_for_next_reply: List[Dict[str, Any]] = []  # 上一回复边界插入的邮箱批次（下一个回复所应答的新消息）
        manga_draw_attempted = False
        manga_image_sent = False

        async def _emit_reply(merged_text: str) -> bool:
            """一个回复完成（无 tool_calls 的最终文本轮）：累计文本并立即回调 matcher 逐轮落库。
            每个完成的回复恰好回调一次（含因插入而继续前的这一轮与整个循环的最终轮）。
            reply_entries 为本回复应答的邮箱插入批次（空 → None，表示应答原始触发消息）。"""
            nonlocal _entries_for_next_reply
            has_text = bool(merged_text and merged_text.strip())
            if not has_text and not manga_image_sent:
                return False
            _round_fx["text"] = True  # 已落库 → 本轮不可再重试
            if has_text:
                _all_reply_texts.append(merged_text)
            if on_reply_complete:
                await on_reply_complete(merged_text, list(tool_messages), list(_entries_for_next_reply) or None)
            _entries_for_next_reply = []
            return True

        def _joined_reply_text(fallback: str) -> str:
            """返回全部已完成回复的合并文本（无已完成回复时回退本轮 merged）。"""
            return "\n\n".join(_all_reply_texts) if _all_reply_texts else (fallback or "")

        async def _insert_mailbox_entries(reply_completed: bool, round_content: str = "", round_reasoning: str = "") -> bool:
            """轮边界批量消费循环邮箱：一次性取空，把新触发消息合并为一条多行 user 消息插入 messages。
            返回 True 表示已插入、循环应继续（round_idx 与 loop_start 已重置）。
            终端阶段（_allow_terminal_tools/_terminal_wrapup_pending）不接收插入，
            残留 entry 由 matcher 任务收尾时作为新触发重新处理。
            reply_completed=True 表示上一轮产出了最终文本（无 tool_calls，回复已完成）；
            False 表示上一轮以 tool_calls 结束（被插入打断的触发尚未完成回复）。"""
            nonlocal round_idx, loop_start, intermediate_texts, tool_messages, _entries_for_next_reply, _round_limit_injected
            nonlocal manga_draw_attempted, manga_image_sent
            if not request_chat_key or not hasattr(self, "_loop_mailbox"):
                return False
            if _allow_terminal_tools or _terminal_wrapup_pending:
                if self._loop_mailbox.get(request_chat_key):
                    logger.info(
                        f"[循环邮箱] 终端阶段跳过插入 | 会话: {request_chat_key} | "
                        f"残留 {len(self._loop_mailbox[request_chat_key])} 条将由 matcher 重新处理"
                    )
                return False
            drained = self.drain_loop_inputs(request_chat_key)
            if not drained:
                return False
            # 去重：entry 的消息在任务进入循环前已落库、并被本轮 prompt 快照纳入时跳过插入
            entries: List[Dict[str, Any]] = []
            for entry in drained:
                entry_text = str(entry.get("text") or "").strip()
                if entry_text and _user_text_already_in_messages(messages, entry_text):
                    logger.info(
                        f"[循环邮箱] entry 已在当前 messages 中，跳过插入 | 会话: {request_chat_key} | "
                        f"sender={entry.get('sender')}"
                    )
                    continue
                entries.append(entry)
            if not entries:
                return False
            # 原触发消息的 [当前触发] 标记已经完成使命（那条已答/正在答），去掉以免错套到新消息上
            _drop_stale_trigger_marker(messages)
            if reply_completed:
                # 刚产出的本轮回复作为 assistant 消息入列（仅本轮 content；
                # 中间轮文本已在之前的 assistant(tool_calls) 消息里），模型完整看到自己说过的话
                assistant_reply: Dict[str, Any] = {"role": "assistant", "content": round_content or ""}
                if round_reasoning:
                    assistant_reply["reasoning_content"] = round_reasoning
                messages.append(assistant_reply)
            count = len(entries)
            # 未处理标记（ephemeral system：不落历史、不进 tool_messages、不进返回的 tool_messages 列表）。
            # 要求逐条分别回应、各自成段、句中自然称呼点名——多条新消息合并为下一条 user 消息，
            # 避免"一并回应"把不同人的话题揉进一段。
            # 新消息提到的人设（matcher 落库时已写进各自轮的前导块，供后续请求使用）一并附上，本次回复就能用
            notice = build_mailbox_notice(count, reply_completed)
            persona_texts: List[str] = []
            for entry in entries:
                persona_text = str(entry.get("persona_text") or "").strip()
                if persona_text and persona_text not in persona_texts:
                    persona_texts.append(persona_text)
            if persona_texts:
                notice += "\n\n" + "\n\n".join(persona_texts)
            messages.append({"role": "system", "content": notice})
            multimodal_enabled = bool(getattr(plugin_config, "MULTIMODAL_ENABLE", True)) if plugin_config else True
            # 整批合并为一条 user 消息；图片编号从当前 messages 最大 [图片N] 续编，并入可见图片表
            img_index = _next_image_index(messages)
            batch_msg, img_index, numbered = await self._build_loop_batch_message(
                entries, img_index, multimodal_enabled, profile=request_profile,
            )
            messages.append(batch_msg)
            if numbered:
                visible = dict(self._visible_images)
                visible.update(numbered)
                self._visible_images = visible
            # 触发者上下文更新为批次中最新的发言者（记忆工具 user 维度归属最新触发者）
            for entry in entries:
                if entry.get("userid"):
                    self._current_trigger_userid = str(entry["userid"])
            # 新输入到来：重置轮数与循环计时（终端标志此时必为 False），继续循环。
            # per-reply 累积（中间文本/工具消息）仅在刚完成的回复已经 on_reply_complete 落库
            # （reply_completed=True）时清零；工具轮被插入打断（False）时工具段与中间文本
            # 尚未落库，必须保留给最终完成回复的回调一并落库，否则历史丢失整个工具调用段。
            round_idx = 0
            loop_start = time.monotonic()
            _round_limit_injected = False  # 新输入重开轮数，再到最后一轮时要重新提示
            if reply_completed:
                intermediate_texts = []
                tool_messages = []
                manga_draw_attempted = False
                manga_image_sent = False
            # 记录本批次 entry，随下一个完成的回复回调给 matcher（该回复应答的就是这批新消息）
            _entries_for_next_reply = list(entries)
            logger.info(
                f"[循环邮箱] 轮边界批量插入 | 会话: {request_chat_key} | 批量: {count} | "
                f"senders: {', '.join(str(e.get('sender') or 'anonymous') for e in entries)} | "
                f"上一轮未完成回复: {not reply_completed}"
            )
            return True

        while True:
            try:
                # 已知会让 provider 拉取超时的图片直接跳过（只改请求副本，历史与编号表不变），
                # 免得每轮都先吃一次 400 再剥图。首次跳过时记一条日志。
                _dropped_bad = _drop_provider_failed_images(messages)
                if _dropped_bad and not _bad_images_logged:
                    _bad_images_logged = True
                    logger.info(f"已跳过 {_dropped_bad} 张登记为 provider 拉取失败的图片")

                # 时间闸门：工具循环总耗时超限 → 进终端轮优雅收尾（不强制丢弃已产出文本）
                # 协议约束：该检查点在轮边界，正常不会紧跟 assistant(tool_calls)；
                # 若为异常重试等罕见路径导致末尾是带 tool_calls 的 assistant，则跳过提示注入，
                # 仅置终端标志，避免 system 隔断 assistant(tool_calls) → tool 响应的连续配对
                if not _allow_terminal_tools and time.monotonic() - loop_start > _tool_loop_max_seconds:
                    logger.warning(f"工具循环总耗时超过 {_tool_loop_max_seconds}s，进入终端轮收尾")
                    _tail_msg = messages[-1] if messages else {}
                    if not (_tail_msg.get("role") == "assistant" and _tail_msg.get("tool_calls")):
                        messages.append({"role": "system", "content": _TOOL_LOOP_TIMEOUT_TEXT})
                        internal_control_injected = True
                    round_idx = max_rounds
                    _allow_terminal_tools = True
                    _terminal_wrapup_pending = manga_draw_attempted

                # force 模式：不使用 tool_choice 强制指定（主流 provider 在思考模式下均不兼容，
                # 会 400），改为在消息尾部注入强制画图提示（仅一次；尾部追加不破坏历史前缀缓存；
                # 末尾是 assistant(tool_calls) 时跳过注入，避免 system 隔断 tool_calls → tool 响应的
                # 连续配对）。模型仍不调用时由 matcher 的伪造编号拦截/漫画强制画图兜底。
                # 点名 MOSS 时用专用提示。漫画模式的其他请求按画图规则选工具。
                # 点名了画图模型（moss / seed / nb3c …）且本群已开通：不能推回 anima。
                _force_xdraw_request = (
                    type == "chat"
                    and _draw_mode == "force"
                    and _xdraw_model is not None
                )
                if (
                    (_force_xdraw_request or _force_draw_request)
                    and not has_draw_call
                    and not _force_draw_hint_injected
                ):
                    _force_draw_hint_injected = True
                    _tail_msg = messages[-1] if messages else {}
                    if not (_tail_msg.get("role") == "assistant" and _tail_msg.get("tool_calls")):
                        hint = _FORCE_DRAW_HINT_TEXT
                        draw_tool = "anima"
                        if _force_xdraw_request:
                            hint = _force_xdraw_hint_text(_xdraw_model)
                            draw_tool = _xdraw_model
                        elif _is_manga:
                            hint = _FORCE_MANGA_DRAW_HINT_TEXT
                            draw_tool = "漫画模式"
                        messages.append({
                            "role": "system",
                            "content": hint,
                        })
                        logger.info(
                            f"force 模式：已在尾部注入强制画图提示（{draw_tool}）"
                            f" | type={type} | 会话: {request_chat_key or 'unknown'}"
                        )

                # 最后一轮 tools 数组保持全量不变，改传 tool_choice="none" 强制模型直接回复（保住缓存前缀）；
                # 终端阶段（_allow_terminal_tools）同样保持全量 tools，非终端调用在执行侧过滤
                is_last_round = round_idx >= max_rounds
                _terminal_this_round = is_last_round and _allow_terminal_tools and not _terminal_wrapup_pending
                current_tools = tool_schemas
                if _tool_choice_dropped:
                    round_tool_choice = ""  # 降级：完全省略 tool_choice 字段
                elif _terminal_wrapup_pending or (is_last_round and not _allow_terminal_tools):
                    round_tool_choice = "none"
                else:
                    round_tool_choice = None
                # 本轮是否禁止调工具（泄漏处理据此分流）；泄漏重试轮整段去掉 tools——
                # 宁可这一轮缓存前缀失效，也不能让同一段标记再漏一次
                _no_tools_round = _drop_tools_this_round or round_tool_choice == "none"
                if _drop_tools_this_round:
                    _drop_tools_this_round = False
                    current_tools = None
                    round_tool_choice = ""

                # 轮数上限的最后一轮（终端工具轮不注入）：明确告诉模型不能再调工具、直接出文本——
                # 只靠 tool_choice="none" 不够，DeepSeek 系仍会把想调的工具以原生标记写进 content。
                # 顺带列出中间轮已说过的话避免重复。置 internal_control_injected 让本轮走缓冲输出，
                # 万一仍泄漏也能在发出前拦下。只注入一次，本轮内的各种 continue 重试不重复追加。
                if is_last_round and not _allow_terminal_tools and not _round_limit_injected:
                    _round_limit_injected = True
                    hint = _ROUND_LIMIT_TEXT
                    if intermediate_texts:
                        hint += "\n你在工具调用阶段已说过以下内容，最终回复中不要重复，只补充新信息：\n" + "\n".join(intermediate_texts)
                    messages.append({"role": "system", "content": hint})
                    internal_control_injected = True

                # 中间轮用缓冲回调，不输出给用户；最后一轮用真实回调
                buf_text: List[str] = []
                buf_reasoning: List[str] = []

                async def _buf_text(chunk: str) -> None:
                    buf_text.append(chunk)

                async def _buf_reasoning(chunk: str) -> None:
                    buf_reasoning.append(chunk)

                # 中间轮也输出给用户（最终会和最终轮分段）
                round_on_text = on_text
                round_on_reasoning = on_reasoning

                def _join_intermediate(content: str) -> str:
                    """合并中间轮文本与最终文本，用双换行分隔，保持原始输出结构"""
                    parts = [t for t in intermediate_texts if t.strip()]
                    if content and content.strip():
                        parts.append(content.strip())
                    return "\n\n".join(parts) if parts else (content or "")

                def _merge_intermediate(content: str) -> str:
                    raw = _join_intermediate(content)
                    return sanitize_draw_reply_text(raw, allow_task_ids=has_draw_call)

                control_stream_buf: Optional[List[str]] = None
                effective_on_text = round_on_text
                if internal_control_injected and round_on_text:
                    control_stream_buf = []

                    async def _buffer_control_text(chunk: str) -> None:
                        control_stream_buf.append(chunk)

                    effective_on_text = _buffer_control_text

                async def _flush_control_stream_buffer() -> None:
                    if not on_text or not control_stream_buf:
                        return
                    safe_text = sanitize_internal_control_text("".join(control_stream_buf))
                    safe_text = sanitize_draw_reply_text(safe_text, allow_task_ids=has_draw_call)
                    if safe_text:
                        _round_fx["text"] = True  # 已流出文字 → 本轮不可再重试
                        await on_text(safe_text)

                async def _handle_markup_leak(round_text: str) -> Optional[str]:
                    """文本收尾轮的正文里混入工具调用标记（DSML/XML）时的处理。
                    首次：丢弃本轮文本，注入提示后重试一轮（本轮本就禁止调工具 → 重试轮连 tools 都不带）；
                    再次：不再重试，剥掉标记后按文本收尾。返回 None 表示调用方应 continue 重试。"""
                    nonlocal _markup_leak_retries, _drop_tools_this_round, internal_control_injected
                    if not contains_tool_call_xml(round_text):
                        return round_text
                    if _markup_leak_retries < 1:
                        _markup_leak_retries += 1
                        if _no_tools_round:
                            _drop_tools_this_round = True
                            notice = _MARKUP_LEAK_NO_TOOLS_TEXT
                            mode = "本轮禁止调工具，重试轮去掉 tools"
                        else:
                            notice = _MARKUP_LEAK_WITH_TOOLS_TEXT
                            mode = "本轮允许调工具"
                        messages.append({"role": "system", "content": notice})
                        internal_control_injected = True
                        logger.warning(f"[工具标记泄漏] 正文混入工具调用标记（{mode}），丢弃本轮文本并重试: {round_text[:120]!r}")
                        return None
                    stripped = strip_tool_call_xml(round_text)
                    logger.warning(f"[工具标记泄漏] 重试后仍泄漏，已剥离标记按文本收尾: {round_text[:120]!r}")
                    return stripped

                # 每轮请求前重置副作用标记：本轮一旦流出去文字或跑过工具，瞬时错误就不再重试
                _round_fx["text"] = False
                _round_fx["tools"] = False
                _round_used_stream = False  # 本轮请求是否走了流式（审查阶梯①据此判断能否关流式重试）
                # 流式回调包一层：文字一旦真正转发出去就置位（决定这一轮能不能安全重发）。
                # 内部控制轮走的是缓冲回调（还没对外发），不算副作用。
                _track_text_output = effective_on_text is round_on_text
                if effective_on_text:
                    _inner_stream_on_text = effective_on_text

                    async def _tracked_stream_on_text(chunk: str) -> None:
                        if _track_text_output:
                            _round_fx["text"] = True
                        await _inner_stream_on_text(chunk)

                    _stream_on_text = _tracked_stream_on_text
                else:
                    _stream_on_text = None

                _round_used_stream = (
                    (request_state.get("config") or {}).get("enable_stream", True) and not _force_nonstream_round
                )
                _force_nonstream_round = False  # 一次性标志，读取后即清零

                # ---- 思考泄漏探测（profile think_leak_retry）----
                # 判定依据只有两条：本轮**没有任何 reasoning_content**，且正文超过阈值。
                # 带工具的回复轮/中间轮最容易把思考漏进正文（网关吞掉 reasoning 或直接并进 content），
                # 因此这里不区分是否带 tool_calls：探测期间先把正文压住不发（还没对外产生副作用），
                # 判定泄漏就丢掉这一轮、原样重发一次；一旦中途收到 reasoning_content，说明模型走了
                # 正常思考通道，立刻把缓冲原样补发并恢复直通。重试结果不再做任何额外处理。
                _probe: Dict[str, Any] = {
                    "mode": "buffer" if (_think_leak_retry_enabled and _stream_on_text is not None and _think_leak_retries < 1) else "pass",
                    "buf": [],
                    "chars": 0,
                    "saw_reasoning": False,
                }

                async def _probe_flush() -> None:
                    """把探测期间压住的正文按原样交给下游客服回调（顺序不变）。"""
                    if not _probe["buf"]:
                        return
                    pending = "".join(_probe["buf"])
                    _probe["buf"].clear()
                    _probe["chars"] = 0
                    if pending and _stream_on_text is not None:
                        await _stream_on_text(pending)

                async def _probe_on_text(chunk: str) -> None:
                    if _probe["mode"] == "pass":
                        if _stream_on_text is not None:
                            await _stream_on_text(chunk)
                        return
                    _probe["buf"].append(chunk)
                    _probe["chars"] += len(chunk)
                    if _probe["mode"] == "buffer" and _probe["chars"] > _think_leak_chars:
                        _probe["mode"] = "drop"  # 疑似思考混入正文：后续文本继续吞掉，等本轮结束判定

                async def _probe_on_reasoning(chunk: str) -> None:
                    if _probe["mode"] != "pass":
                        # 思考通道有返回 → 正文就是纯回复，泄漏判定作废，缓冲原样补发后恢复直通
                        _probe["saw_reasoning"] = True
                        _probe["mode"] = "pass"
                        await _probe_flush()
                    if round_on_reasoning:
                        await round_on_reasoning(chunk)

                # 本轮是否判定为疑似泄漏（跨分支共用；非流式在下面单独判定）
                _leak_suspected = False

                # ---- 思考前缀剥离（profile `strip_thought_prefix`）----
                # 网关把 Gemini thought summary 塞进 content 时，正文前面会先来一两段纯英文。
                # 这里的 stripper 夹在 `_stream_once` 与泄漏探测之间：候选思考块先压住，
                # 见到中文正文才丢，流结束时未确认的一律回放（见 _ThoughtPrefixStripper）。
                _tp_stripper = (
                    _ThoughtPrefixStripper()
                    if (request_state.get("config") or {}).get("strip_thought_prefix")
                    else None
                )

                async def _tp_on_text(chunk: str) -> None:
                    if _tp_stripper is None:
                        await _probe_on_text(chunk)
                        return
                    ready = _tp_stripper.feed(chunk)
                    if ready:
                        await _probe_on_text(ready)

                async def _tp_finish(drop_pending: bool = False) -> None:
                    if _tp_stripper is None:
                        return
                    rest = _tp_stripper.finish(drop_pending=drop_pending)
                    if rest:
                        await _probe_on_text(rest)

                if _round_used_stream:
                    content, tool_calls, reasoning_content = await self._stream_once(
                        messages, type, current_tools, _tp_on_text, _probe_on_reasoning, request_state, on_tool_call, tool_choice=round_tool_choice
                    )
                    # 先把 stripper 里压住的残余吐给泄漏探测（顺序不能反），再做本轮收尾。
                    # 本轮带 tool_calls 时丢弃候选块：工具轮的 content 往往整段都是思考。
                    await _tp_finish(drop_pending=bool(tool_calls))
                    if _tp_stripper is not None:
                        # 流式回调层已剥离，这里对完整正文再兜一次（幂等）：
                        # on_text 为空的后台调用（摘要/印象）只走这一步
                        content = strip_thought_prefix_text(content, allow_empty=bool(tool_calls))
                    # 剥图重试成功 → 确认这张图就是 provider 拉不动的那个，登记 30 分钟不再上送
                    if _single_stripped_url:
                        try:
                            from . import image_cache as _image_cache_mod
                            _image_cache_mod.mark_provider_image_failed(_single_stripped_url)
                        except Exception:
                            pass
                        _single_stripped_url = None
                    _leak_suspected = _probe["mode"] == "drop" and not _probe["saw_reasoning"]
                    if _leak_suspected and _think_leak_retries < 1 and _think_leak_retry_enabled:
                        # 原样重发：不动 messages（保住前缀缓存）、不加提示、不执行本轮工具——
                        # 探测期正文没流出去，所以重发不会让群里看到重复内容
                        _think_leak_retries += 1
                        logger.warning(
                            f"[思考泄漏重试] 未收到 reasoning_content 且正文 {_probe['chars']} 字"
                            f"（工具轮: {bool(tool_calls)}），丢弃本轮文本原样重发一次"
                            f" | model={_think_leak_cfg.get('model')}"
                        )
                        _probe["buf"].clear()
                        _probe["mode"] = "pass"
                        continue
                    # 未重试（未开启/已重试过/正文不够长）：把压住的正文按原样补发，恢复输出时序
                    await _probe_flush()
                    # 过滤参数 JSON 不完整的 tool_calls（流式截断导致），让模型重试
                    if tool_calls:
                        _valid_tool_calls = []
                        for tc in tool_calls:
                            raw_args = _get(tc, "function", {}).get("arguments", "")
                            try:
                                json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else raw_args
                                _valid_tool_calls.append(tc)
                            except (json.JSONDecodeError, ValueError):
                                func_name = _get(tc, "function", {}).get("name", "?")
                                logger.warning(f"[工具调用] 丢弃参数不完整的 tool_call: {func_name}({raw_args!r})")
                        if len(_valid_tool_calls) < len(tool_calls):
                            if not _valid_tool_calls:
                                # 全部丢弃：首次注入提示让模型重新调用；
                                # 第二次撤工具（下一轮 tool_choice="none"）强制出文本，防无界循环
                                tool_calls = []
                                _bad_json_retries += 1
                                if _bad_json_retries > 1:
                                    round_idx = max_rounds
                                    _terminal_wrapup_pending = True
                                    messages.append({"role": "system", "content": "工具调用参数多次不完整（JSON 截断），停止调用工具，直接基于已有信息用文字回复。"})
                                    internal_control_injected = True
                                    continue
                                messages.append({"role": "system", "content": "你刚才的工具调用参数不完整（JSON 截断），请重新调用。"})
                                continue
                            tool_calls = _valid_tool_calls
                    if not tool_calls:
                        final_reasoning_content = reasoning_content or ""
                        # 工具调用后续轮返回空内容：可能是图片撑爆上下文导致，
                        # 剥离图片后重试（兜底，正常情况下 except 分支已处理异常场景）
                        if not content.strip() and not intermediate_texts and tool_messages and not _image_stripped and not manga_image_sent:
                            _image_stripped = True
                            for m in messages:
                                if isinstance(m.get("content"), list):
                                    text_parts = [c.get("text", "") for c in m["content"] if isinstance(c, dict) and c.get("type") == "text"]
                                    m["content"] = "\n".join(text_parts) if text_parts else "[图片已省略]"
                            logger.warning("工具轮返回空内容，已剥离图片并重试")
                            continue
                        # 正文混入工具调用标记：首次丢弃重试，再次剥离后收尾
                        _clean_content = await _handle_markup_leak(content)
                        if _clean_content is None:
                            continue
                        content = _clean_content
                        if control_stream_buf is not None:
                            await _flush_control_stream_buffer()
                        merged_reply = _merge_intermediate(content)
                        # 逐轮落库：本回复完成，立即回调 matcher 落库（每个回复恰好一次）
                        reply_completed = await _emit_reply(merged_reply)
                        # 回复完成边界：邮箱有新触发消息则批量插入并继续循环（终端阶段内部跳过）
                        if await _insert_mailbox_entries(
                            reply_completed=reply_completed,
                            round_content=content,
                            round_reasoning=reasoning_content or "",
                        ):
                            continue
                        return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                    if _terminal_wrapup_pending:
                        # 收尾轮模型仍返回 tool_calls（不遵守 tool_choice="none"）：不再执行工具，直接以已产出文本收尾
                        final_reasoning_content = reasoning_content or ""
                        if control_stream_buf is not None:
                            await _flush_control_stream_buffer()
                        merged_reply = _merge_intermediate(content)
                        await _emit_reply(merged_reply)
                        # 终端阶段不接收插入，仅记录邮箱残留日志（残留由 matcher 任务收尾时重新处理）
                        await _insert_mailbox_entries(reply_completed=True)
                        return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                    if is_last_round and not _allow_terminal_tools:
                        final_reasoning_content = reasoning_content or ""
                        if control_stream_buf is not None:
                            await _flush_control_stream_buffer()
                        if content or intermediate_texts or manga_image_sent:
                            merged_reply = _merge_intermediate(content)
                            reply_completed = await _emit_reply(merged_reply)
                            if await _insert_mailbox_entries(
                                reply_completed=reply_completed,
                                round_content=content,
                                round_reasoning=reasoning_content or "",
                            ):
                                continue
                            return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                        if not _image_stripped:
                            _image_stripped = True
                            for m in messages:
                                if isinstance(m.get("content"), list):
                                    text_parts = [c.get("text", "") for c in m["content"] if isinstance(c, dict) and c.get("type") == "text"]
                                    m["content"] = "\n".join(text_parts) if text_parts else "[图片已省略]"
                            logger.warning("最后一轮返回空内容，已剥离图片并重试")
                            continue
                        return "", False, tool_messages, final_reasoning_content
                    for i, tc in enumerate(tool_calls):
                        if not tc.get("id"):
                            tc["id"] = f"call_{i}"
                    current_tool_count = len(tool_calls)
                    current_search_count = sum(1 for tc in tool_calls if _get(_get(tc, "function", {}), "name", "") in SEARCH_TOOL_NAMES)
                    # 终端工具轮跳过总工具次数限制
                    if not _allow_terminal_tools and total_tool_calls + current_tool_count > max_total_tool_calls:
                        logger.warning(f"单轮总工具调用次数超过限制: {total_tool_calls + current_tool_count} > {max_total_tool_calls}")
                        messages.append({
                            "role": "system",
                            "content": _TOTAL_TOOL_LIMIT_TEXT
                        })
                        internal_control_injected = True
                        round_idx = max_rounds
                        _allow_terminal_tools = True
                        continue
                    assistant_msg: Dict[str, Any] = {"role": "assistant", "content": content or "", "tool_calls": tool_calls}
                    if reasoning_content:
                        assistant_msg["reasoning_content"] = reasoning_content
                    # Gemini 原生协议：工具轮必须把签名带回给下一轮（Gemini 3/4 靠它维持上下文）
                    _gemini_signature = (request_state or {}).get("_gemini_thought_signature")
                    if _gemini_signature:
                        assistant_msg["_gemini_thought_signature"] = _gemini_signature
                    # Anthropic 协议：thinking block（含 signature）同理，缺了会被上游 400
                    _anthropic_thinking = (request_state or {}).get("_anthropic_thinking_blocks")
                    if _anthropic_thinking:
                        assistant_msg["_anthropic_thinking_blocks"] = _anthropic_thinking
                    messages.append(assistant_msg)
                    tool_messages.append(assistant_msg)
                else:
                    content, tool_calls, message_dict = await self._complete_once(messages, type, current_tools, request_state, on_tool_call, tool_choice=round_tool_choice)
                    if _single_stripped_url:
                        try:
                            from . import image_cache as _image_cache_mod
                            _image_cache_mod.mark_provider_image_failed(_single_stripped_url)
                        except Exception:
                            pass
                        _single_stripped_url = None
                    # 思考泄漏重试（非流式）：没有 reasoning_content 却给出长正文 → 原样重发一次。
                    # 非流式路径正文还没交给 on_text，直接丢弃本轮即可，不存在重复发消息的问题。
                    _round_reasoning = str(message_dict.get("reasoning_content") or "")
                    if (
                        _think_leak_retry_enabled
                        and _think_leak_retries < 1
                        and not _round_reasoning
                        and len(content) > _think_leak_chars
                    ):
                        _think_leak_retries += 1
                        logger.warning(
                            f"[思考泄漏重试] 非流式轮未收到 reasoning_content 且正文 {len(content)} 字"
                            f"（工具轮: {bool(tool_calls)}），丢弃本轮文本原样重发一次"
                            f" | model={_think_leak_cfg.get('model')}"
                        )
                        continue
                    if _tp_stripper is not None:
                        # 非流式轮没有 on_text 回调，直接在成文上剥一次思考前缀
                        content = strip_thought_prefix_text(content, allow_empty=bool(tool_calls))
                    # 过滤参数 JSON 不完整的 tool_calls
                    if tool_calls:
                        _valid_tool_calls = []
                        for tc in tool_calls:
                            raw_args = _get(tc, "function", {}).get("arguments", "")
                            try:
                                json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else raw_args
                                _valid_tool_calls.append(tc)
                            except (json.JSONDecodeError, ValueError):
                                func_name = _get(tc, "function", {}).get("name", "?")
                                logger.warning(f"[工具调用] 丢弃参数不完整的 tool_call: {func_name}({raw_args!r})")
                        if len(_valid_tool_calls) < len(tool_calls):
                            if not _valid_tool_calls:
                                # 全部丢弃：首次注入提示让模型重新调用；
                                # 第二次撤工具（下一轮 tool_choice="none"）强制出文本，防无界循环
                                tool_calls = []
                                _bad_json_retries += 1
                                if _bad_json_retries > 1:
                                    round_idx = max_rounds
                                    _terminal_wrapup_pending = True
                                    messages.append({"role": "system", "content": "工具调用参数多次不完整（JSON 截断），停止调用工具，直接基于已有信息用文字回复。"})
                                    internal_control_injected = True
                                    continue
                                messages.append({"role": "system", "content": "你刚才的工具调用参数不完整（JSON 截断），请重新调用。"})
                                continue
                            tool_calls = _valid_tool_calls
                    if not tool_calls:
                        final_reasoning_content = message_dict.get("reasoning_content", "")
                        # 正文混入工具调用标记：首次丢弃重试，再次剥离后收尾
                        _clean_content = await _handle_markup_leak(content)
                        if _clean_content is None:
                            continue
                        content = _clean_content
                        safe_content = sanitize_draw_reply_text(content, allow_task_ids=has_draw_call)
                        if on_text and safe_content:
                            await on_text(safe_content)
                        merged_reply = _merge_intermediate(content)
                        # 逐轮落库：本回复完成，立即回调 matcher 落库（每个回复恰好一次）
                        reply_completed = await _emit_reply(merged_reply)
                        # 回复完成边界：邮箱有新触发消息则批量插入并继续循环（终端阶段内部跳过）
                        if await _insert_mailbox_entries(
                            reply_completed=reply_completed,
                            round_content=content,
                            round_reasoning=final_reasoning_content or "",
                        ):
                            continue
                        return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                    if _terminal_wrapup_pending:
                        # 收尾轮模型仍返回 tool_calls（不遵守 tool_choice="none"）：不再执行工具，直接以已产出文本收尾
                        final_reasoning_content = message_dict.get("reasoning_content", "")
                        safe_content = sanitize_draw_reply_text(content, allow_task_ids=has_draw_call)
                        if on_text and safe_content:
                            await on_text(safe_content)
                        merged_reply = _merge_intermediate(content)
                        await _emit_reply(merged_reply)
                        # 终端阶段不接收插入，仅记录邮箱残留日志（残留由 matcher 任务收尾时重新处理）
                        await _insert_mailbox_entries(reply_completed=True)
                        return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                    if is_last_round and not _allow_terminal_tools:
                        safe_content = sanitize_draw_reply_text(content, allow_task_ids=has_draw_call)
                        if on_text and safe_content:
                            await on_text(safe_content)
                        if content or intermediate_texts or manga_image_sent:
                            merged_reply = _merge_intermediate(content)
                            reply_completed = await _emit_reply(merged_reply)
                            if await _insert_mailbox_entries(
                                reply_completed=reply_completed,
                                round_content=content,
                                round_reasoning=message_dict.get("reasoning_content", "") or "",
                            ):
                                continue
                            return _joined_reply_text(merged_reply), True, tool_messages, final_reasoning_content
                        if not _image_stripped:
                            _image_stripped = True
                            for m in messages:
                                if isinstance(m.get("content"), list):
                                    text_parts = [c.get("text", "") for c in m["content"] if isinstance(c, dict) and c.get("type") == "text"]
                                    m["content"] = "\n".join(text_parts) if text_parts else "[图片已省略]"
                            logger.warning("最后一轮返回空内容，已剥离图片并重试")
                            continue
                        return "", False, tool_messages, final_reasoning_content
                    tool_calls_from_dict = message_dict.get("tool_calls") or []
                    for i, tc in enumerate(tool_calls_from_dict):
                        if isinstance(tc, dict) and not tc.get("id"):
                            tc["id"] = f"call_{i}"
                    current_tool_count = len(tool_calls)
                    current_search_count = sum(1 for tc in tool_calls if _get(_get(tc, "function", {}), "name", "") in SEARCH_TOOL_NAMES)
                    # 终端工具轮跳过总工具次数限制
                    if not _allow_terminal_tools and total_tool_calls + current_tool_count > max_total_tool_calls:
                        logger.warning(f"单轮总工具调用次数超过限制: {total_tool_calls + current_tool_count} > {max_total_tool_calls}")
                        messages.append({
                            "role": "system",
                            "content": _TOTAL_TOOL_LIMIT_TEXT
                        })
                        internal_control_injected = True
                        round_idx = max_rounds
                        _allow_terminal_tools = True
                        continue
                    # 确保 message_dict 只包含过滤后的 tool_calls（与 _execute_tool_calls 使用的一致）
                    message_dict["tool_calls"] = tool_calls
                    messages.append(message_dict)
                    tool_messages.append(message_dict)

                # 收集中间轮次的文本
                safe_intermediate = sanitize_internal_control_text(content or "")
                if safe_intermediate and safe_intermediate.strip():
                    intermediate_texts.append(safe_intermediate.strip())

                # 检测是否调用了画图工具（含终端工具轮）；两个通道都算「已画」，
                # force 提示与画图兜底据此收手，避免 moss 出图后又补一张 anima
                if not is_last_round or _allow_terminal_tools:
                    draw_in_tool_calls = any(
                        _get(_get(tc, "function", {}), "name", "") in ("generate_anima_image", "generate_external_image")
                        for tc in tool_calls
                    )
                    if draw_in_tool_calls:
                        has_draw_call = True

                # 检查工具调用限制
                # 终端工具轮：过滤掉非终端工具调用，只执行允许的终端工具
                tool_result_start = len(messages)
                if is_last_round and _allow_terminal_tools:
                    _filtered = [tc for tc in tool_calls if _get(_get(tc, "function", {}), "name", "") in TERMINAL_TOOLS]
                    if len(_filtered) < len(tool_calls):
                        logger.info(f"终端工具轮：过滤掉 {len(tool_calls) - len(_filtered)} 个非终端工具调用")
                        # 协议配对：assistant(tool_calls) 里的每个 tool_call_id 都必须紧跟对应的 tool 响应，
                        # 被过滤的调用不能静默丢弃——否则下一轮请求末尾挂着无响应的 tool_calls，上游直接 400
                        # （"insufficient tool messages following tool_calls message"，实测 2026-09-22 终端轮模型
                        # 仍返回 browse_url，过滤后无任何 tool 消息追加，收尾轮请求被打回）。
                        # 补一条「未执行」占位响应，模型据此直接用已有信息收尾。
                        _tail_asst = messages[-1] if messages else None
                        if _tail_asst and _tail_asst.get("role") == "assistant" and _tail_asst.get("tool_calls"):
                            for tc in tool_calls:
                                _tc_name = _get(_get(tc, "function", {}), "name", "")
                                if _tc_name in TERMINAL_TOOLS:
                                    continue
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": str(_get(tc, "id", "") or ""),
                                    "name": _tc_name,
                                    "content": "工具调用已达上限（终端轮），该调用未执行。请基于已有信息直接用文字回复，不要再发起工具调用。",
                                })
                    tool_calls = _filtered
                current_tool_count = len(tool_calls)
                current_search_count = sum(1 for tc in tool_calls if _get(_get(tc, "function", {}), "name", "") in SEARCH_TOOL_NAMES)
                
                # 检查总工具调用次数限制（终端工具轮跳过限制）
                if not _allow_terminal_tools and total_tool_calls + current_tool_count > max_total_tool_calls:
                    logger.warning(f"单轮总工具调用次数超过限制: {total_tool_calls + current_tool_count} > {max_total_tool_calls}")
                    if tool_messages and messages and messages[-1] is tool_messages[-1]:
                        messages.pop()
                        tool_messages.pop()
                    messages.append({
                        "role": "system",
                        "content": _TOTAL_TOOL_LIMIT_TEXT
                    })
                    internal_control_injected = True
                    round_idx = max_rounds
                    _allow_terminal_tools = True
                    continue
                
                # 检查联网搜索工具调用次数限制
                # 注意：超限提示不能在执行工具前插入 messages —— assistant(tool_calls) 消息之后
                # 必须紧跟对应的 tool 响应消息，中间插入 system 会破坏协议配对，导致上游 400
                # （"assistant message with 'tool_calls' must be followed by tool messages"）。
                _search_limit_hit = False
                if search_tool_calls + current_search_count > MAX_SEARCH_TOOL_CALLS:
                    logger.warning(f"单轮联网搜索工具调用次数超过限制: {search_tool_calls + current_search_count} > {MAX_SEARCH_TOOL_CALLS}")
                    _search_limit_hit = True
                    internal_control_injected = True
                
                # 更新计数器
                total_tool_calls += current_tool_count
                search_tool_calls += current_search_count

                tool_names = {_get(_get(tc, "function", {}), "name", "") for tc in tool_calls}
                manga_draw_this_round = type == "chat" and _is_manga and "generate_anima_image" in tool_names
                if manga_draw_this_round:
                    manga_draw_attempted = True
                    if _round_used_stream:
                        await _flush_control_stream_buffer()
                    elif on_text:
                        safe_content = sanitize_draw_reply_text(safe_intermediate, allow_task_ids=has_draw_call)
                        if safe_content:
                            _round_fx["text"] = True
                            await on_text(safe_content)
                    if before_manga_draw:
                        await before_manga_draw()

                self._current_chat_key = request_chat_key
                self._current_trigger_userid = request_trigger_userid
                await self._execute_tool_calls(messages, tool_calls, plugin_config)
                # 普通错误不再重试；内容审查可保留这条工具链重发当前请求，不会再次执行工具
                _round_fx["tools"] = True
                # 收集tool消息
                for msg in messages[tool_result_start:]:
                    if msg.get("role") == "tool":
                        tool_messages.append(msg)
                        if manga_draw_this_round and msg.get("name") == "generate_anima_image":
                            manga_image_sent |= msg["content"].startswith(_ag.MANGA_IMAGE_SENT)

                # 终端阶段只允许单次终端工具调用：本轮以终端模式进入且已执行完毕
                # （含非终端调用全部被过滤的情况），下一轮进入无工具收尾轮（tool_choice="none"）
                if _terminal_this_round:
                    _terminal_wrapup_pending = True

                # 搜索超限提示在工具响应全部追加完成后才插入，
                # 避免隔断 assistant(tool_calls) → tool 响应的连续配对。
                if _search_limit_hit:
                    messages.append({
                        "role": "system",
                        "content": _SEARCH_TOOL_LIMIT_TEXT
                    })

                # 工具上下文超预算时，允许终端工具（画图/记忆）作为最后一轮，然后停止
                if plugin_config and round_idx < max_rounds:
                    _tool_budget = getattr(plugin_config, 'TOOL_CONTEXT_TOKEN_BUDGET', 16384)
                    _tool_ctx_msgs = [m for m in messages if m.get("role") == "tool" or (m.get("role") == "assistant" and m.get("tool_calls"))]
                    if _tool_ctx_msgs and self.cal_token_count(_tool_ctx_msgs) > _tool_budget:
                        logger.warning(f"工具上下文超预算（{self.cal_token_count(_tool_ctx_msgs)} > {_tool_budget}），允许终端工具后停止")
                        round_idx = max_rounds
                        _allow_terminal_tools = True

                # 中间轮结束后输出分隔符，与最终轮分段
                if on_text and not is_last_round and not manga_draw_this_round:
                    await on_text("\n\n")

                # 判断是否计入轮数：只有包含非 memory 工具时才增加轮数计数
                if tool_names - {"remember"}:
                    round_idx += 1

                # 工具轮边界：批量插入循环邮箱中的新触发消息（回复未完成版标记；终端阶段内部跳过）
                # 续接图前的话题后，再处理等待出图期间收到的新消息。
                if not manga_draw_attempted:
                    await _insert_mailbox_entries(reply_completed=False)
            except Exception as e:
                # ⚠️ 必须带上异常类名：httpx 的 ConnectError('') / ReadTimeout('') / ConnectTimeout('')
                # 的 str(e) 是**空串**（日志里看到的是 repr，含类名），只用 str(e) 会让所有
                # 基于错误文本的分类（瞬时故障、key 级、上下文超限…）全部落空——实测 ConnectError
                # 就是这么漏过重试的。统一拼成 "connecterror: " 这种形式再判定。
                # ⚠️ 这里只能用 `e.__class__.__name__`：本函数形参就叫 `type`（type: str = "chat"），
                # 函数体内 `type` 是那个字符串，写 `type(e)` 会直接 TypeError 把整个请求打挂。
                err_text = f"{e.__class__.__name__}: {e}".lower()
                # 上游内容审查拦截（阿里系 DataInspectionFailed；实测走聚合网关时会被路由到阿里系模型上）。
                # 处置阶梯（已流出文字时不重试，避免群消息重复；工具已执行不妨碍恢复）：
                #   ① 同模型关流式重试本轮 —— 网关输出审查只拦流式响应（逐 delta 扫描 reasoning/
                #      content/tool_args），实测同一请求非流式原样放行，损失最小；
                #   ② **保留图片与已有工具消息**，改走本群 profile 的 `model_mini`（摘要模型）重试本轮；
                #   ③ 仍不放行 → **剥离图片 + 换回原模型**重试本轮（不管拦的是图片还是文本：
                #      带图的整条请求本身就可能被拒，剥图是放弃前的最后一次尝试）；
                #   ④ 仍被拦 → 放弃：不再重试，按失败上报（matcher 落 error log 并发一张表情兜底）。
                # 各步不会回环：`_review_nonstream_retried` / `_review_model_switched` / `_image_stripped` 各自只置位一次。
                # continue 只回到下一次模型请求，messages 中已完成的 assistant(tool_calls) + tool 响应原样保留，
                # 不会经过工具执行分支，因此即使本轮已经执行工具也不会重复产生副作用。
                if is_content_review_error(err_text) and not _round_fx["text"]:
                    _is_image_block = "image data" in err_text
                    _cfg = request_state.get("config") if isinstance(request_state.get("config"), dict) else {}
                    _cur_model = _cfg.get("model") or ""
                    if not _review_original_model:
                        _review_original_model = _cur_model
                    # ① 本轮走的是流式：同模型关流式重试（one-shot，仅本轮）
                    if _round_used_stream and not _review_nonstream_retried:
                        _review_nonstream_retried = True
                        _force_nonstream_round = True
                        logger.warning(
                            f"请求被上游内容审查拦截（流式输出审查），本轮关流式用原模型 {_cur_model} 重试: {str(e)[:160]}"
                        )
                        continue
                    _mini_model = _cfg.get("model_mini") or ""
                    # ② 保留图片，换本群摘要模型（model_mini）重试本轮
                    if not _review_model_switched and _mini_model and _mini_model != _cur_model:
                        _review_model_switched = True
                        _cfg["model"] = _mini_model
                        logger.warning(
                            f"请求被上游内容审查拦截，本轮改用摘要模型 {_mini_model} 重试"
                            f"（保留图片，原模型 {_cur_model}）: {str(e)[:160]}"
                        )
                        continue
                    # ③ 仍不放行：剥离图片并换回原模型重试（messages 里确实有图才走这一步）。
                    #    不再要求必须是「图片被拦」——文本被拦时，带图的整条请求同样可能被拒，
                    #    剥图是放弃前的最后一次尝试。
                    _has_img_in_msgs = any(
                        isinstance(_m.get("content"), list)
                        and any(isinstance(c, dict) and c.get("type") == "image_url" for c in _m["content"])
                        for _m in messages
                    )
                    if _has_img_in_msgs and not _image_stripped:
                        _image_stripped = True
                        _stripped_msgs = 0
                        for _m in messages:
                            if isinstance(_m.get("content"), list):
                                _texts = [
                                    c.get("text", "") for c in _m["content"]
                                    if isinstance(c, dict) and c.get("type") == "text"
                                ]
                                if any(isinstance(c, dict) and c.get("type") == "image_url" for c in _m["content"]):
                                    _stripped_msgs += 1
                                    _m["content"] = "\n".join(_texts) if _texts else "[图片已省略]"
                        if _review_original_model and _cur_model != _review_original_model:
                            _cfg["model"] = _review_original_model
                        logger.warning(
                            f"内容审查未放行（{'图片被拦' if _is_image_block else '文本被拦'}），"
                            f"已剥离 {_stripped_msgs} 条消息中的图片，"
                            f"换回原模型（{_review_original_model or _cur_model}）重试本轮: {str(e)[:160]}"
                        )
                        continue
                    # ④ 阶梯用尽：按失败上报（不重试、不清理上下文；matcher 会发一张表情兜底）
                    _content_review_blocked = True
                    logger.warning(f"内容审查拦截未化解，按失败上报（群里发表情兜底）: {str(e)[:200]}")
                # provider 不支持 M4 video_url（常见于第三方 OpenAI 兼容中转）：同一原 GIF 的
                # 采样帧改成确定性拼图原位重试；工具链保持不变，不重放已执行工具。
                if (
                    not _video_fallback_used
                    and not _content_review_blocked
                    and not _round_fx["text"]
                    and ("http 400" in err_text or "status code: 400" in err_text or "bad request" in err_text)
                ):
                    from . import image_cache
                    _fallback_messages, _video_fallback_changed = await image_cache.fallback_videos_to_sheets(messages)
                    if _video_fallback_changed:
                        messages[:] = _fallback_messages
                        _video_fallback_used = True
                        logger.warning("provider 拒绝视频输入，已将 GIF 原位替换为时序拼图并重试")
                        continue
                # provider 拒绝图片格式时先原位转换一次；转换不成或拉图失败时，剥掉图片重试本轮。
                # 只剥一次；本轮已流出文字/执行过工具时不剥，避免重复发送或重复副作用。
                if (
                    not _image_stripped
                    and not _content_review_blocked
                    and not _round_fx["text"]
                    and not _round_fx["tools"]
                    and is_image_download_error(err_text)
                ):
                    if (
                        not _image_format_retried
                        and request_state.get("protocol") not in ("anthropic", "gemini")
                        and await _retry_rejected_image_format(messages, err_text)
                    ):
                        _image_format_retried = True
                        logger.warning("provider 拒绝图片格式，已原位转换图片并重试本轮")
                        continue
                    _img_stripped_msgs = 0
                    _stripped_urls: List[str] = []
                    for _m in messages:
                        if not isinstance(_m.get("content"), list):
                            continue
                        if not any(isinstance(c, dict) and c.get("type") == "image_url" for c in _m["content"]):
                            continue
                        for _c in _m["content"]:
                            if isinstance(_c, dict) and _c.get("type") == "image_url":
                                _u = (_c.get("image_url") or {}).get("url") or ""
                                if _u:
                                    _stripped_urls.append(_u)
                        _texts = [
                            c.get("text", "") for c in _m["content"]
                            if isinstance(c, dict) and c.get("type") == "text"
                        ]
                        _m["content"] = "\n".join(_texts) if _texts else "[图片已省略]"
                        _img_stripped_msgs += 1
                    if _img_stripped_msgs:
                        _image_stripped = True
                        # 整条请求就这一张图时才能确定是它坏：剥掉后若请求成功，登记进临时黑名单
                        _single_stripped_url = _stripped_urls[0] if len(_stripped_urls) == 1 else None
                        logger.warning(
                            f"图片无法提交，已剥离 {_img_stripped_msgs} 条消息中的图片静默重试: {str(e)[:200]}"
                        )
                        continue
                # keep_reasoning=true 但 provider 不接受 reasoning_content（400）：
                # 剥离全部 reasoning 后重试一次
                if (
                    not _reasoning_stripped
                    and "reasoning" in err_text
                    and ("400" in err_text or "bad request" in err_text)
                ):
                    _reasoning_stripped = True
                    for _m in messages:
                        _m.pop("reasoning_content", None)
                    logger.warning(f"provider 拒绝 reasoning_content，已剥离思考字段并重试: {e!r}")
                    continue
                # provider 不支持 tool_choice（400 且错误文本提及该字段）：
                # 后续轮完全省略 tool_choice 重试一次，退化为纯提示词约束（仅此一次）
                if (
                    not _tool_choice_dropped
                    and round_tool_choice
                    and "tool_choice" in err_text
                    and ("400" in err_text or "bad request" in err_text)
                ):
                    _tool_choice_dropped = True
                    logger.warning(f"provider 拒绝 tool_choice 参数，后续请求省略该字段并重试: {e!r}")
                    continue
                # 工具调用后续轮：图片已无用，任何疑似上下文/token 错误都尝试剥离图片重试
                is_ctx_error = (
                    "context" in err_text
                    or "token" in err_text
                    or "length" in err_text
                    or "too large" in err_text
                    or "request too large" in err_text
                    or "http 400" in err_text
                    or "status code: 400" in err_text
                    or "bad request" in err_text
                )
                if is_ctx_error and round_idx > 0 and not _image_stripped and not _content_review_blocked:
                    _image_stripped = True
                    for m in messages:
                        if isinstance(m.get("content"), list):
                            text_parts = [c.get("text", "") for c in m["content"] if isinstance(c, dict) and c.get("type") == "text"]
                            m["content"] = "\n".join(text_parts) if text_parts else "[图片已省略]"
                    logger.warning(f"工具轮请求失败，已剥离图片并重试: {e!r}")
                    continue
                logger.warning(f"LLM 请求失败: {e!r}")
                # 上游瞬时故障（网关 5xx / Cloudflare Worker 资源超限 / 连接被断开）：provider 侧抖动，
                # 同一轮原样重发即可（messages 未被改动，工具与文本都还没产出）。
                # 退避 1.5s → 5s；**本轮一旦已有副作用（文字已流出 / 工具已执行 / 已落库）就不重试**，
                # 否则会重复发消息、重复跑画图。用完次数仍失败才按常规错误上报。
                # 首 token 超时专属重试：30s 判定上游挂起后，放宽到 60s 原样重发**一次**。
                # 不走下面的通用瞬时重试、也不叠加次数：60s 还没反应说明上游确实挂着，
                # 反复排队重发只会把会话拖死。此刻尚无文字/工具副作用，重发安全。
                if (
                    isinstance(e, FirstTokenTimeoutError)
                    and not _first_token_retried
                    and not _round_fx["text"]
                    and not _round_fx["tools"]
                ):
                    _first_token_retried = True
                    if request_state is not None:
                        request_state["_first_token_timeout"] = FIRST_TOKEN_RETRY_TIMEOUT_SECONDS
                    logger.warning(
                        f"流式首 token 超时，放宽至 {FIRST_TOKEN_RETRY_TIMEOUT_SECONDS:.0f}s 原样重试一次: {str(e)[:800]}"
                    )
                    await asyncio.sleep(_TRANSIENT_RETRY_DELAYS[0])
                    loop_start += _TRANSIENT_RETRY_DELAYS[0]
                    continue
                if (
                    (is_transient_upstream_error(err_text)
                     or isinstance(e, ThinkPhaseTimeoutError))
                    and _transient_retries < len(_TRANSIENT_RETRY_DELAYS)
                    and not _round_fx["text"]
                    and not _round_fx["tools"]
                ):
                    _delay = _TRANSIENT_RETRY_DELAYS[_transient_retries]
                    _transient_retries += 1
                    logger.warning(
                        f"上游瞬时错误（网关 5xx/资源超限/连接断开），{_delay:.1f}s 后重试本轮"
                        f"（{_transient_retries}/{len(_TRANSIENT_RETRY_DELAYS)}）: {str(e)[:160]}"
                    )
                    await asyncio.sleep(_delay)
                    # 等待时间不计入工具循环耗时预算（那是 provider 抖动，不是我们磨蹭）
                    loop_start += _delay
                    continue
                # key 级失败（鉴权 401/403、额度 402、限流 429 …）：把失败的 key 打进冷却，
                # 并在本次请求内顺延到下一个 key 重试——第一顺位优先，全部试过才放弃。
                # 其他错误（400 参数、超时、上下文超限、图片被拒）与 key 无关，换 key 也救不回来，
                # 以前对任何异常都推进索引，才出现「一次偶发失败就把流量永久钉在第二个 key」。
                if _is_key_level_error(err_text):
                    key_scope = request_state.get("key_scope") or (
                        self._profile_key_id(request_profile) if request_profile else self._SINGLETON_KEY_SCOPE
                    )
                    key_list = list(
                        (request_profile.get("api_keys") if request_profile else self.api_keys) or [""]
                    )
                    if len(key_list) > 1:
                        failed_index = int(request_state.get("api_key_index", 0))
                        self._mark_key_failed(key_scope, failed_index)
                        _tried_key_indices.add(failed_index)
                        next_key, next_index = self._key_plan(key_scope, key_list, _tried_key_indices)
                        if next_index not in _tried_key_indices:
                            _tried_key_indices.add(next_index)
                            request_state = dict(request_state)
                            request_state["api_key"] = next_key
                            request_state["api_key_index"] = next_index
                            logger.warning(
                                f"当前 key 不可用（{err_text[:120]}），本次请求改用第 {next_index + 1}/"
                                f"{len(key_list)} 个 key 重试 | scope: {key_scope}"
                            )
                            continue
                        logger.warning(
                            f"{len(key_list)} 个 key 均不可用，放弃本次请求 | scope: {key_scope}"
                        )
                return f"请求大模型时发生错误: {e!r}", False, tool_messages, ""
        return "", False, tool_messages, ""

    async def get_response(
        self,
        prompt,
        type: str = "chat",
        custom: Optional[Dict[str, Any]] = None,
        request_profile: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, bool]:
        custom = custom or {}
        chunks: List[str] = []

        async def collect(chunk: str):
            chunks.append(chunk)

        result = await self.stream_response(
            prompt,
            type=type,
            custom=custom,
            plugin_config=None,
            request_profile=request_profile,
            on_text=collect,
        )
        return result[0], result[1]

    def consume_tool_outputs(self, chat_key: Optional[str] = None) -> List[Dict[str, Any]]:
        if chat_key:
            if not hasattr(self, "_last_tool_outputs_by_chat"):
                self._last_tool_outputs_by_chat = {}
            return self._last_tool_outputs_by_chat.pop(chat_key, [])
        outputs = self.last_tool_outputs
        self.last_tool_outputs = []
        return outputs

    @staticmethod
    def generate_msg_template(sender: str, msg: str, time_str: str = "") -> str:
        return f"{time_str}{sender}: {msg}"

    @staticmethod
    def _cal_text_tokens(text: str, model: str = "gpt-3.5-turbo") -> int:
        """计算纯文本的token数（LRU 缓存：裁剪循环会反复编码同一文本）"""
        cache_key = (model, text)
        cached = _text_token_cache.get(cache_key)
        if cached is not None:
            _text_token_cache.move_to_end(cache_key)
            return cached
        try:
            if model in enc_cache:
                enc = enc_cache[model]
            else:
                enc = encoding_for_model(model)
                enc_cache[model] = enc
            tokens = len(enc.encode(text))
        except Exception:
            tokens = max(1, len(text) // 2)
        _text_token_cache[cache_key] = tokens
        if len(_text_token_cache) > _TEXT_TOKEN_CACHE_MAX:
            _text_token_cache.popitem(last=False)
        return tokens

    @staticmethod
    def _cal_messages_tokens(messages: List[Dict[str, Any]], model: str = "gpt-3.5-turbo") -> int:
        """计算消息列表的token数，包括图片估算"""
        total = 0
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total += TextGenerator._cal_text_tokens(content, model)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            total += TextGenerator._cal_text_tokens(item.get("text", ""), model)
                        elif item.get("type") == "image_url":
                            total += IMAGE_TOKEN_ESTIMATE
            total += 4  # 消息格式开销 (role, etc.)
        return total

    @staticmethod
    def cal_token_count(text_or_messages: Any, model: str = "gpt-3.5-turbo") -> int:
        """统一的token计算方法，支持字符串和消息列表"""
        if isinstance(text_or_messages, str):
            return TextGenerator._cal_text_tokens(text_or_messages, model)
        elif isinstance(text_or_messages, list):
            return TextGenerator._cal_messages_tokens(text_or_messages, model)
        return 0
