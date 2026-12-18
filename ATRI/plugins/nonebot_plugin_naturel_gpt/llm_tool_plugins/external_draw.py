"""外部画图工具：按「模型名」分流到三条工作流。

与旧 moss_generate 的关系：MOSS 仍是三条工作流之一（走它自己那套摘要模型润色 +
本机 ComfyUI 出图），本模块只负责**识别模型名 → 白名单校验 → 解析图片引用 → 分流**。

三条工作流（实测结论见 AGENTS.md）：
- `moss`：本机摘要模型（profile.model_mini）按 MOSS 知识润色提示词 → 本机 /moss/generate。
  参考图数组进**润色步骤**（文本编码器视觉分支，Picture 1..N）。
- `seed`（豆包 Seedream）：**直接**把画图内容提交 `/v1/images/generations`，参考图走 `image` 数组。
- `nb3` / `nb3c`（Nano Banana）：**直接**提交 `/v1/chat/completions`，参考图走 `image_url` 数组。

图片引用统一格式：文本里 `[图片N]`（全局可见编号）和 `图N` / `图片N` / `@图N` /
`Picture N` / `image N`（请求内位置引用）都认，统一解析成**按出现顺序去重的数组**，
再把文本改写成数组位置引用 `图 K`。MOSS 根据参考模式生成对应的提示词。
Seedream 官方与 Google 官方推荐的都是这种位置引用（"在提示词中可按照数组顺序使用'图 1''图 2'" /
"建议您在每张图片前加上索引"），`@` 句柄只是部分前端的私有语法，不作为标准。
"""

import asyncio
import base64
import random
import re
import string
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from nonebot import logger

from ..config import config
from . import draw_protocols as proto

# 外部端点配置键（Config 字段名）
_ENDPOINTS_KEY = "EXTERNAL_DRAW_ENDPOINTS"
_WHITELIST_KEY = "EXTERNAL_DRAW_WHITELIST"
_ENABLE_KEY = "EXTERNAL_DRAW_ENABLE"

# MOSS 复用外部画图的群白名单，并检查自身的可用状态。
MOSS_ALIAS = "moss"

# 默认别名：模型名 → 配置里的端点键。端点配置里可用 `aliases` 覆盖。
_DEFAULT_ALIASES: Dict[str, str] = {
    "moss": "moss",
    "seed": "seed", "seedream": "seed", "豆包": "seed", "doubao": "seed",
    "nb3c": "nb3c", "香蕉": "nb3c", "banana": "nb3c",
}

# 画图意图词：用户口径为 画 / p / 图 / 换 / draw 等
_DRAW_INTENT_WORDS = ("画", "p图", "p 图", "图", "换", "draw", "生成")

# 参考图上限，含编辑源图。
_MAX_REFS = 4

# 后台任务引用，防止被 gc 取消
_bg_tasks: set = set()


# =========================
# 配置读取
# =========================

def is_enabled() -> bool:
    return bool(getattr(config, _ENABLE_KEY, False))


def get_endpoints() -> Dict[str, Dict[str, Any]]:
    raw = getattr(config, _ENDPOINTS_KEY, None) or {}
    return dict(raw) if isinstance(raw, dict) else {}


def get_whitelist() -> Dict[str, List[str]]:
    raw = getattr(config, _WHITELIST_KEY, None) or {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for group, models in raw.items():
        if isinstance(models, str):
            models = [models]
        out[str(group)] = [str(m) for m in (models or [])]
    return out


def build_alias_map() -> Dict[str, str]:
    """模型别名 → 端点键。端点配置里的 `aliases` 优先于内置默认。"""
    aliases = dict(_DEFAULT_ALIASES)
    for key, ep in get_endpoints().items():
        if not isinstance(ep, dict):
            continue
        aliases[str(key)] = str(key)
        for alias in ep.get("aliases") or []:
            aliases[str(alias)] = str(key)
    return aliases


def resolve_model(name: str) -> Optional[str]:
    """把用户说的模型名解析成端点键；不认识返回 None。"""
    key = (name or "").strip().lower()
    if not key:
        return None
    return build_alias_map().get(key)


def get_endpoint(model_key: str) -> Optional[Dict[str, Any]]:
    if model_key == MOSS_ALIAS:
        return {"protocol": "moss"}
    ep = get_endpoints().get(model_key)
    return dict(ep) if isinstance(ep, dict) else None


def check_allowed(chat_key: str, model_key: str) -> Tuple[bool, str]:
    """群白名单校验。MOSS 也受这个白名单管（与外部模型同一套授权口径）。"""
    if not chat_key or not chat_key.startswith("group_"):
        return False, "画图模型仅限群聊使用。"
    group_id = chat_key.split("_", 1)[1]
    allowed = get_whitelist().get(group_id) or []
    if model_key not in allowed:
        names = "、".join(allowed) if allowed else "（无）"
        return False, f"本群未开通 {model_key} 画图模型（已开通：{names}）。"
    return True, ""


def list_models_for(chat_key: str) -> List[str]:
    """本群可用的模型键（给 schema 的 enum / 帮助文本用）。

    只按白名单给；白名单没这个群就返回空（llm_tools 侧据此不暴露工具）。
    chat_key 为空（拿不到会话上下文）时返回全部已配置端点 + moss，仅用于帮助文本兜底。
    """
    if not chat_key:
        return [MOSS_ALIAS] + [k for k in get_endpoints().keys()]
    if not chat_key.startswith("group_"):
        return []
    group_id = chat_key.split("_", 1)[1]
    return [name for name in (get_whitelist().get(group_id) or []) if get_endpoint(name)]


# =========================
# 触发识别
# =========================

def detect_model(text: str) -> Optional[str]:
    """文本里提到的画图模型名（最长别名优先，避免 nb3 抢走 nb3c）。"""
    if not text:
        return None
    aliases = build_alias_map()
    lowered = text.lower()
    hit: Optional[str] = None
    hit_len = 0
    for alias, key in aliases.items():
        a = alias.lower()
        if not a:
            continue
        # ASCII 别名走词边界，避免 "mosses" / "seeded" 误命中
        if a.isascii():
            if re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(a), lowered):
                if len(a) > hit_len:
                    hit, hit_len = key, len(a)
        elif a in lowered:
            if len(a) > hit_len:
                hit, hit_len = key, len(a)
    return hit


def looks_like_draw_intent(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in _DRAW_INTENT_WORDS)


def mentions_draw_model(text: str) -> Optional[str]:
    """同时命中「模型名 + 画图意图」才返回模型键，否则 None。"""
    model = detect_model(text)
    if model and looks_like_draw_intent(text):
        return model
    return None


# =========================
# 图片引用解析
# =========================

# [图片N] = 全局可见编号；图N / 图片N / @图N / Picture N / image N = 请求内位置引用
_GLOBAL_REF_RE = re.compile(r"\[图片\s*(\d+)\]")
_POS_REF_RE = re.compile(
    r"(?:@)?(?:图片|图|Picture|picture|image|Image)\s*(\d+)"
)
# 单次顺序扫描用：group1 = 全局编号，group2 = 位置引用
_ANY_REF_RE = re.compile(
    r"\[图片\s*(\d+)\]|(?:@)?(?:图片|图|Picture|picture|image|Image)\s*(\d+)"
)


def parse_image_refs(text: str) -> Tuple[List[int], List[int], str]:
    """解析文本里的图片引用。

    返回 (全局编号列表, 位置引用列表, 去掉引用标记后的纯文本)。
    - `[图片N]` → 全局可见编号 N
    - `图N` / `图片N` / `@图N` / `Picture N` / `image N` → 位置引用 N（1 起）
    """
    globals_found: List[int] = []
    positions: List[int] = []

    for m in _GLOBAL_REF_RE.finditer(text or ""):
        try:
            globals_found.append(int(m.group(1)))
        except ValueError:
            continue

    # 位置引用要跳过已经被 [图片N] 吃掉的片段
    stripped = _GLOBAL_REF_RE.sub(" ", text or "")
    for m in _POS_REF_RE.finditer(stripped):
        try:
            positions.append(int(m.group(1)))
        except ValueError:
            continue

    plain = _ANY_REF_RE.sub(" ", text or "")
    plain = re.sub(r"\s{2,}", " ", plain).strip()
    return globals_found, positions, plain


def build_ref_array(
    text: str,
    table: Dict[int, str],
    extra_indices: Any = None,
) -> Tuple[List[int], str]:
    """把文本引用 + 显式 reference_images 合成**按出现顺序去重的全局编号数组**，
    并把文本改写成位置引用（`图 K`）。返回 (编号数组, 改写后的文本)。

    引用解析规则（单次顺序扫描，保证「文本里写的顺序」就是「数组里的顺序」）：
    - `[图片N]` → 全局可见编号 N
    - `图N` / `@图N` / `Picture N` / `image N` → **可见图片表按编号排序的第 N 张**。
      不指向「正在成型的数组」——那会让后一个引用撞上前一个已解析的图
      （实测 `Picture 2 … image 1` 两处都落到同一张）。按可见表取是唯一不循环的解读。
    每个引用最终改写成它在数组里的实际位置（解析不到的引用直接抹掉）。
    """
    raw = text or ""

    # 显式传入的编号（主模型可能把数组写成 "1,2" 或单个数字）
    explicit: List[int] = []
    if isinstance(extra_indices, (int, str)):
        extra_indices = [p for p in re.split(r"[,，、\s]+", str(extra_indices)) if p.strip()]
    if isinstance(extra_indices, (list, tuple)):
        for value in extra_indices:
            try:
                explicit.append(int(value))
            except (TypeError, ValueError):
                continue

    sorted_keys = sorted(table.keys())

    def _resolve_pos(pos: int) -> Optional[int]:
        """位置引用 → 全局编号：可见表按编号排序的第 pos 张。"""
        if 1 <= pos <= len(sorted_keys):
            return sorted_keys[pos - 1]
        return None

    # 顺序扫描：逐个引用解析成全局编号，解析不到的记 None（之后抹掉）
    _resolved: List[int] = []
    spans: List[Tuple[int, int, Optional[int]]] = []
    for m in _ANY_REF_RE.finditer(raw):
        idx: Optional[int] = None
        if m.group(1) is not None:
            try:
                cand = int(m.group(1))
            except ValueError:
                cand = -1
            idx = cand if cand in table else None
        else:
            try:
                idx = _resolve_pos(int(m.group(2)))
            except ValueError:
                idx = None
        spans.append((m.start(), m.end(), idx))
        if idx is not None and idx not in _resolved:
            _resolved.append(idx)

    # 显式编号排在文本引用之后（文本里没写但明确要求带的）
    for idx in explicit:
        if idx in table and idx not in _resolved:
            _resolved.append(idx)

    ordered = _resolved[:_MAX_REFS]
    pos_of = {idx: i + 1 for i, idx in enumerate(ordered)}

    # 逐段重建文本：引用标记换成它在数组里的实际位置
    out_parts: List[str] = []
    cursor = 0
    for start, end, idx in spans:
        out_parts.append(raw[cursor:start])
        pos = pos_of.get(idx) if idx is not None else None
        out_parts.append(f" 图 {pos} " if pos else " ")
        cursor = end
    out_parts.append(raw[cursor:])
    rewritten = re.sub(r"\s{2,}", " ", "".join(out_parts)).strip()
    return ordered, rewritten


# =========================
# 参考图取图
# =========================

async def _resolve_data_uris(indices: List[int], table: Dict[int, str]) -> List[str]:
    """按编号取图（外部模型直接用）。

    取图走 image_cache（≤5MB 且格式受支持就原样传，超了缩到长边 1536），
    再加一道统一兜底：超过 2.61M 像素的图等比压到上限以内。
    """
    from .. import image_cache

    out: List[str] = []
    for idx in indices[:_MAX_REFS]:
        url = table.get(idx)
        if not url:
            continue
        try:
            uri = await image_cache.resolve_url(url, force_base64=True)
        except Exception as e:
            logger.warning(f"[外部画图] 参考图下载失败 [图片{idx}]: {e.__class__.__name__}: {e}")
            continue
        if not uri or not str(uri).startswith("data:image/"):
            continue
        shrunk = proto.shrink_to_data_uri(uri)
        if shrunk:
            out.append(shrunk)
    return out


async def _resolve_moss_refs(indices: List[int], table: Dict[int, str], task_id: str) -> List[Dict[str, Any]]:
    """MOSS 路径：取图 → 超 2.61M 像素的等比压到上限 → 落盘。

    ComfyUI 只认 input 目录或本机绝对路径，所以压缩后要重新落盘。
    """
    from . import moss_generate

    refs = await moss_generate._prepare_references_from_indices(
        indices, task_id, table=table
    )
    out: List[Dict[str, Any]] = []
    for ref in refs:
        uri = ref.get("data_uri")
        if not uri:
            continue
        shrunk = proto.shrink_to_data_uri(uri)
        if not shrunk:
            continue
        if shrunk != uri:
            ref["data_uri"] = shrunk
            ref["width"], ref["height"] = proto.data_uri_size(shrunk)
            if moss_generate._is_local_service():
                saved = await moss_generate._save_ref_from_data_uri(
                    shrunk, task_id, ref.get("index") or 1
                )
                if not saved:
                    continue
                ref.update(saved)
        out.append(ref)
    return out


# =========================
# 发送 / 日志
# =========================

# 任务单号前缀：按模型区分，群里一眼能看出是谁画的
_TASK_ID_PREFIX: Dict[str, str] = {
    "moss": "moss",
    "seed": "seed",
    "nb3c": "nano",
}
_DEFAULT_TASK_ID_PREFIX = "xdraw"


def _generate_task_id(model_key: str = "") -> str:
    prefix = _TASK_ID_PREFIX.get(model_key) or _DEFAULT_TASK_ID_PREFIX
    return prefix + "-" + "".join(random.choices(string.ascii_letters + string.digits, k=6))


def _send_ctx_for(chat_key: str, bot_id: str) -> Dict[str, Any]:
    chat_type, _, chat_id = chat_key.partition("_")
    return {
        "chat_key": chat_key,
        "bot_id": str(bot_id or ""),
        "group_id": chat_id if chat_type == "group" else None,
        "user_id": chat_id if chat_type == "private" else None,
    }


async def _send_text(send_ctx: Optional[Dict[str, Any]], text: str) -> bool:
    from nonebot import get_bot
    from nonebot.adapters.onebot.v11 import MessageSegment

    if not send_ctx or not text:
        return False
    try:
        bot = get_bot(send_ctx.get("bot_id"))
    except Exception:
        return False
    try:
        msg = MessageSegment.text(text)
        if send_ctx.get("group_id"):
            await bot.send_group_msg(group_id=int(send_ctx["group_id"]), message=msg)
        elif send_ctx.get("user_id"):
            await bot.send_private_msg(user_id=int(send_ctx["user_id"]), message=msg)
        else:
            return False
        return True
    except Exception as e:
        logger.warning(f"[外部画图] 文本发送失败: {e}")
        return False


async def _send_image_bytes(send_ctx: Optional[Dict[str, Any]], raw: bytes, task_id: str) -> bool:
    """外部模型返回的是 bytes：落临时文件再按 OneBot 本地文件发送。"""
    import tempfile

    from . import anima_generate

    if not send_ctx or not raw:
        return False
    try:
        suffix = ".png"
        path = Path(tempfile.gettempdir()) / f"atrI_{task_id}_{random.randint(1000, 9999)}{suffix}"
        path.write_bytes(raw)
    except Exception as e:
        logger.warning(f"[外部画图] 图片落盘失败: {e}")
        return False
    try:
        return await anima_generate._send_image_with_ctx(
            send_ctx, str(path), "", f"任务编号：{task_id}"
        )
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _save_log(chat_key: str, data: Dict[str, Any]) -> None:
    try:
        log_dir = Path(config.NG_LOG_PATH)
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_key = (chat_key or "unknown").replace("/", "_").replace("\\", "_")
        with open(log_dir / f"{safe_key}.external_draw.json", "w", encoding="utf-8") as f:
            import json as _json

            _json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.debug(f"[外部画图] 保存日志失败: {e!r}")


def _schedule(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


# =========================
# 出图（外部模型）
# =========================

async def _run_external(
    model_key: str,
    endpoint: Dict[str, Any],
    idea: str,
    indices: List[int],
    table: Dict[int, str],
    send_ctx: Optional[Dict[str, Any]],
    chat_key: str,
    task_id: str,
    source: str,
    aspect: str = "1:1",
) -> None:
    protocol = str(endpoint.get("protocol") or proto.PROTOCOL_CHAT)
    base_url = str(endpoint.get("base_url") or "")
    api_key = str(endpoint.get("api_key") or "")
    model = str(endpoint.get("model") or "")
    # images 协议（Seedream）：按画幅贴着 ≤2.61M 计费档上限算尺寸。
    # 配了 `size: auto`（默认）就走这个；显式写死像素值才尊重配置。
    size = None
    if protocol == proto.PROTOCOL_IMAGES:
        configured = endpoint.get("size")
        if configured in (None, "", "auto"):
            size = proto.size_for_aspect(aspect)
        else:
            size = str(configured)

    log: Dict[str, Any] = {
        "chat_key": chat_key, "task_id": task_id, "model_key": model_key,
        "protocol": protocol, "api_model": model, "source": source,
        "aspect": aspect, "size": size,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "idea": idea, "reference_indices": indices, "success": False,
    }

    if not base_url or not api_key or not model:
        log["error"] = f"端点 {model_key} 配置不完整（base_url/api_key/model）"
        await _send_text(send_ctx, f"{model_key} 画图端点没配好，稍后再试试。")
        _save_log(chat_key, log)
        return

    uris = await _resolve_data_uris(indices, table) if indices else []
    log["reference_count"] = len(uris)
    if len(uris) != len(indices):
        # 少一张会让后续位置引用全部错位，也可能把改图变成收费的文生图。
        log["error"] = "参考图读取不完整，未提交"
        await _send_text(send_ctx, "有参考图未能读取，请重新发送后再试。")
        _save_log(chat_key, log)
        return

    started = time.time()
    try:
        from ..openai_func import _build_provider_headers

        items, resp = await proto.call_generate(
            protocol=protocol, base_url=base_url, api_key=api_key, model=model,
            prompt=idea, images=uris or None, size=size,
            timeout=float(endpoint.get("timeout") or 600),
            provider_headers=_build_provider_headers(base_url) if protocol == proto.PROTOCOL_CHAT else None,
        )
    except Exception as e:
        log["error"] = f"{e.__class__.__name__}: {e}"
        log["elapsed"] = round(time.time() - started, 1)
        logger.warning(f"[外部画图] {model_key} 出图失败: {log['error']}")
        await _send_text(send_ctx, f"{model_key} 出图失败，稍后再试试。")
        _save_log(chat_key, log)
        return

    log["elapsed"] = round(time.time() - started, 1)
    log["usage"] = resp.get("usage") if isinstance(resp, dict) else None
    if not items:
        log["error"] = "接口成功但未解析出图片"
        await _send_text(send_ctx, f"{model_key} 没有返回图片，稍后再试试。")
        _save_log(chat_key, log)
        return

    sent = False
    for item in items:
        if await _send_image_bytes(send_ctx, item.get("bytes") or b"", task_id):
            sent = True
    log["success"] = sent
    log["images"] = len(items)
    if not sent:
        await _send_text(send_ctx, f"{model_key} 画好了，但图片发送失败，稍后再试试。")
    else:
        logger.info(
            f"[外部画图] {model_key} 出图完成 {task_id} | {len(items)} 张 | "
            f"{log['elapsed']}s | 参考图 {len(uris)} 张"
        )
    _save_log(chat_key, log)


async def _run_moss(
    idea: str,
    indices: List[int],
    table: Dict[int, str],
    send_ctx: Optional[Dict[str, Any]],
    chat_key: str,
    aspect: str,
    task_id: str,
    source: str,
    reference_mode: str = "",
) -> None:
    """MOSS 路径：参考图数组进润色步骤，交给 moss_generate 自己的流水线。"""
    from . import moss_generate

    if not moss_generate.is_ready():
        await _send_text(send_ctx, "MOSS 画图服务当前不可用，稍后再试试。")
        return
    refs = await _resolve_moss_refs(indices, table, task_id) if indices else []
    if len(refs) != len(indices):
        await _send_text(send_ctx, "有参考图未能读取，请重新发送后再试。")
        return
    await moss_generate._run_pipeline(
        idea=idea, refs=refs, send_ctx=send_ctx, chat_key=chat_key,
        aspect=aspect, task_id=task_id, source=source, edit_ref=None,
        reference_mode=reference_mode,
    )


async def _dispatch(
    model_key: str,
    idea: str,
    indices: List[int],
    table: Dict[int, str],
    send_ctx: Optional[Dict[str, Any]],
    chat_key: str,
    aspect: str,
    task_id: str,
    source: str,
    reference_mode: str = "",
) -> None:
    endpoint = get_endpoint(model_key)
    if not endpoint:
        await _send_text(send_ctx, f"没有配置 {model_key} 这个画图模型。")
        return
    allowed, msg = check_allowed(chat_key, model_key)
    if not allowed:
        await _send_text(send_ctx, msg)
        return
    if str(endpoint.get("protocol") or "") == "moss" or model_key == MOSS_ALIAS:
        await _run_moss(idea, indices, table, send_ctx, chat_key, aspect, task_id, source, reference_mode)
        return
    await _run_external(model_key, endpoint, idea, indices, table, send_ctx,
                        chat_key, task_id, source, aspect=aspect)


# =========================
# 主模型可见的 schema
# =========================

_TOOL_GUIDE = (
    "你只需要把画图原始文本交给它：画谁/画什么、在做什么、场景与气氛；"
    "不要写 tag 串、不要写排版坐标/JSON。"
    "文本里可以用 `[图片N]` 引用上下文里的图，被引用到的图会按出现顺序组成参考图数组一起提交。"
    "图片生成完成后会自动发送，不要只回复文字而不调用工具。"
)


def _build_schema(chat_key: str = "") -> Dict[str, Any]:
    models = list_models_for(chat_key)
    names = "、".join(models) if models else "（本群未开通）"
    result = {
        "type": "function",
        "function": {
            "name": "generate_external_image",
            "description": (
                f"画图工具（按模型名分流）。用户点名某个画图模型时调用，model 填对应名字；当前可用：{names}。"
                + _TOOL_GUIDE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "idea": {
                        "type": "string",
                        "description": (
                            "画图原始文本：直接描述成品最后长什么样（画面上应该出现什么），"
                            "不要写成「把 A 改成 B」这类改动指令。"
                            "用户点名要的东西必须写全（外观/动作/表情/道具/场景/文字原文），"
                            "不要写 tag 串、不要写坐标或 JSON。引用上下文图片写 `[图片N]`。"
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": "画图模型名，如 seed / nb3c / moss。",
                    },
                    "reference_images": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "参考图编号（`[图片N]` 的 N），最多 4 张，可选。",
                    },
                    "aspect": {
                        "type": "string",
                        "enum": ["1:1", "3:2", "2:3", "16:9", "9:16"],
                        "description": "画幅比例，可选，默认 1:1。",
                    },
                },
                "required": ["idea"],
            },
        },
    }
    if MOSS_ALIAS in models:
        from . import anima_generate, moss_generate

        if chat_key and anima_generate.get_manga_mode(chat_key):
            result["function"]["description"] += anima_generate.MANGA_MOSS_TRIGGER_RULE
        modes = moss_generate.reference_modes()
        if modes:
            props = result["function"]["parameters"]["properties"]
            props["reference_mode"] = {
                "type": "string",
                "enum": modes,
                "description": "仅 MOSS 有参考图时使用。默认 chinoll 编辑首图，附图补充细节。大幅换姿势、换场景或重排构图选 vision。",
            }
            props["reference_images"]["description"] += "MOSS 的第一张是主图，在 idea 中先提主图，再提补充参考。"
    return result


schema = _build_schema()


def get_chat_schema(chat_key: str = "") -> Dict[str, Any]:
    """按会话可用模型生成 schema（llm_tools 侧调用）。"""
    return _build_schema(chat_key)


# =========================
# 工具入口
# =========================

async def run(args: Dict[str, Any], config) -> Tuple[str, List[Dict[str, Any]]]:
    """主模型调用入口：收「画图原始文本 + 模型名 + 参考图编号」。"""
    if not is_enabled():
        return "外部画图功能未启用（EXTERNAL_DRAW_ENABLE=false）。", []

    from . import anima_generate
    from ..openai_func import TextGenerator

    idea = " ".join(str(args.get("idea") or "").split())
    if not idea:
        return "缺少画图内容（idea），请用一两句话描述画什么，然后重新调用。", []

    model_name = str(args.get("model") or "").strip()
    model_key = resolve_model(model_name) if model_name else None
    if not model_key:
        avail = "、".join(list_models_for("")) or "（无）"
        return f"没听懂要用哪个画图模型（可用：{avail}），请让用户点名模型后重新调用。", []

    send_ctx = anima_generate.current_send_context()
    chat_key = str(send_ctx.get("chat_key") or "")
    if not chat_key:
        return "画图需要会话上下文，当前请求缺少 chat_key。", []

    allowed, msg = check_allowed(chat_key, model_key)
    if not allowed:
        return msg, []

    # 可见图片表在本轮任何 await 之前同步快照
    table = dict(getattr(TextGenerator.instance, "_visible_images", {}) or {})

    indices, rewritten = build_ref_array(idea, table, args.get("reference_images"))
    reference_mode = ""
    if model_key == MOSS_ALIAS and indices:
        from . import moss_generate

        reference_mode = str(args.get("reference_mode") or "").strip().lower()
        if reference_mode and reference_mode not in moss_generate.reference_modes():
            return "当前 MOSS 服务不支持这个参考图模式，请按工具列出的模式重新选择。", []
    aspect = str(args.get("aspect") or "1:1")
    task_id = _generate_task_id(model_key)

    _schedule(_dispatch(model_key, rewritten, indices, table, send_ctx, chat_key,
                        aspect, task_id, "tool", reference_mode))

    ref_note = f"，参考图 {len(indices)} 张" if indices else ""
    logger.info(f"[外部画图] 已受理 {task_id} | {model_key} | 群 {chat_key} | {idea[:60]}{ref_note}")
    return (
        f"你正在用 {model_key} 画一幅图：{idea}。任务编号：{task_id}{ref_note}。"
        "任务编号必须告知用户，这是确认任务已成功提交的唯一凭证；不要提预计耗时。"
        "图片画完会自动发送：不要在回复里复述提示词或画面参数，也不要说图片已经发出；"
        "用第一人称自然地说正在画即可，不要提到工具或系统。",
        [],
    )


# =========================
# 指令入口（rg xdraw <模型> <描述>）
# =========================

def submit_direct(
    chat_key: str,
    bot_id: str,
    model_name: str,
    idea: str,
    ref_urls: List[str],
    aspect: str = "1:1",
) -> str:
    """`rg xdraw <模型> <描述>`：不经主模型，直接分流到对应工作流。"""
    if not is_enabled():
        return "外部画图功能未启用（EXTERNAL_DRAW_ENABLE=false）。"
    model_key = resolve_model(model_name)
    if not model_key:
        avail = "、".join(sorted(get_endpoints().keys())) or "（无）"
        return f"不认识 {model_name} 这个画图模型（可用：{avail}）。"
    idea = " ".join(str(idea or "").split())
    if not idea:
        return "用法：rg xdraw <模型> <画面描述>，也可以 @我 并附参考图一起发。"
    allowed, msg = check_allowed(chat_key, model_key)
    if not allowed:
        return msg

    task_id = _generate_task_id(model_key)
    send_ctx = _send_ctx_for(chat_key, bot_id)
    _schedule(_submit_direct_task(model_key, idea, ref_urls, send_ctx, chat_key, aspect, task_id))
    logger.info(f"[外部画图] 指令受理 {task_id} | {model_key} | 群 {chat_key} | {idea[:60]}")
    return f"{model_key} 开始作画（任务 {task_id}），画好会直接发出来。"


async def _submit_direct_task(
    model_key: str,
    idea: str,
    ref_urls: List[str],
    send_ctx: Dict[str, Any],
    chat_key: str,
    aspect: str,
    task_id: str,
) -> None:
    # 指令不经过主聊天入口。将会话绑定到当前后台任务，供 MOSS 润色和聊天协议画图使用。
    from ..openai_func import _CURRENT_CHAT_KEY

    token = _CURRENT_CHAT_KEY.set(chat_key)
    try:
        # 指令路径：参考图直接用消息里的 URL，编号表按顺序伪造
        table = {i: url for i, url in enumerate(ref_urls[:_MAX_REFS], 1) if url}
        indices, rewritten = build_ref_array(idea, table)
        if not indices and not _ANY_REF_RE.search(idea):
            indices = list(table)
        await _dispatch(model_key, rewritten, indices, table, send_ctx, chat_key,
                        aspect, task_id, "command")
    except Exception as e:
        logger.exception(f"[外部画图] 指令画图失败 {task_id}")
        await _send_text(send_ctx, f"{model_key} 出图失败：{e.__class__.__name__}，稍后再试。")
    finally:
        _CURRENT_CHAT_KEY.reset(token)
