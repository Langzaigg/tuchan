"""图片缓存模块 - 将远程图片下载为 base64 data URI，避免 LLM API 无法访问图片 URL

直传优先：公开可访问的 http(s) 图片 URL（非 QQ 私有域、非内网地址）直接原样传给 API，
不下载不缓存，省去每轮请求重传 base64 的开销；provider 拉取失败时由 matcher 标记
`mark_passthrough_failed()` 回退为 base64 下载。QQ 私有域（rkey 时效/Referer 限制）、
内网地址与 file:/// 始终走 base64 下载（API 侧无法访问）。

聊天主链路另由 `resolve_chat_media()` 处理动画 GIF：在普通图片压缩前保留原始帧，
按 profile 生成 M4 MP4 或通用时序拼图；识图工具继续使用原有 `resolve_urls()` 原图链路。"""

import asyncio
import base64
import hashlib
import io
import ipaddress
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse

import httpx

from .logger import logger
from .config import config

# 单张图片大小上限（10MB）：缩放后仍超过则跳过（原为下载后直接判超限，现改为先缩放再判）
_MAX_SINGLE_IMAGE_BYTES = 10 * 1024 * 1024
# 缓存总大小上限（200MB）：图片就地保留在上下文中直到过期（统一 1 小时有效期），
# 缓存需覆盖一小时内的图片，被 LRU 挤出后重下载若遇 QQ rkey 过期会拿不到（该图退化为 [图片已过期]）
_MAX_CACHE_TOTAL_BYTES = 200 * 1024 * 1024
# 下载超时（秒）
_DOWNLOAD_TIMEOUT = 15.0

# 超过该体积的图片先缩放再送模型（5MB）：原图 base64 塞进请求体太大会让网关侧
# （Cloudflare Worker）资源超限直接 503，token 也白烧。阈值以下原样送，不动画质。
# 5MB 是各协议里最严的一个（Anthropic 单图上限 5MB / 20 张 / 8000px），统一按它取，
# 免得同一张图在 OpenAI 兼容通道能过、切到 anthropic / gemini 原生就 400。
_IMAGE_DOWNSCALE_THRESHOLD_BYTES = 5 * 1024 * 1024
# 缩放目标：最长边像素 + JPEG 质量（仅超阈值图片会重编码）
_IMAGE_DOWNSCALE_MAX_SIDE = 1536
_IMAGE_DOWNSCALE_JPEG_QUALITY = 85

# 上游（如 DeepSeek）只认这几种图片格式：
# "You have uploaded an unsupported image. ... valid and has one of the following formats: webp, png, jpeg, and gif."
# 其余格式（bmp/tiff/avif/heic/ico…）以及 Content-Type 与实际字节不一致时，统一重编码为 JPEG。
_ACCEPTED_IMAGE_FORMATS = {"JPEG", "PNG", "GIF", "WEBP"}
_PIL_FORMAT_TO_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}

# QQ 系图片域名：带 rkey 时效或要求 Referer，API 侧无法直接拉取，必须 base64
_QQ_IMAGE_DOMAIN_KEYWORDS = ("qpic.cn", "qlogo.cn", "gtimg.cn", "qq.com")

# url -> (data_uri, size_bytes, access_time)
_cache: Dict[str, Tuple[str, int, float]] = {}
_cache_total_bytes: int = 0
# 记录已知下载失败的 URL，避免重复尝试
_known_bad_urls: Set[str] = set()
# 记录 provider 拉取失败的直传 URL，命中后回退为 base64 下载
_passthrough_bad: Set[str] = set()

# GIF 原文件与派生媒体独立缓存，不影响普通图片直传和识图工具的原图解析。
_MAX_GIF_SOURCE_CACHE_BYTES = 64 * 1024 * 1024
_MAX_GIF_DERIVED_CACHE_BYTES = 100 * 1024 * 1024
_gif_source_cache: Dict[str, Tuple[bytes, float]] = {}
_gif_derived_cache: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any], int, float]] = {}
_video_source_urls: Dict[str, str] = {}


def _is_data_uri(url: str) -> bool:
    return url.startswith("data:image/")


def _is_direct_passable(url: str) -> bool:
    """判断 URL 是否可直接传给 API（公开可达的 http(s) 图片地址）。

    QQ 私有域与内网/环回地址不可达 API 侧，必须走 base64 下载。"""
    if not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    if any(kw in host for kw in _QQ_IMAGE_DOMAIN_KEYWORDS):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # 普通域名视为公开可达
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)


def mark_passthrough_failed(url: str) -> None:
    """标记直传 URL 被 provider 拉取失败，后续 resolve 回退为 base64 下载"""
    if url:
        _passthrough_bad.add(url)


# ---- provider 拉取失败的图片（临时黑名单）----
# 网关拉取多模态文件超时（400 "Download multimodal file timed out"）的原因在图片本身：
# 每轮都把它塞进请求，就会先吃一次 400、剥图后才成功，白白多跑一次失败请求。
# 这里按图片内容登记一段时间，请求层构造前直接跳过；TTL 到期自动失效（网关侧多为临时故障）。
# 只在「剥掉这一张后请求成功」时才登记，避免把偶发失败的好图也拉黑。
_PROVIDER_IMAGE_FAIL_TTL_SECONDS = 1800.0
_provider_failed_images: Dict[str, float] = {}  # 图片指纹 -> 过期时间戳


def _image_content_key(url: str) -> str:
    """data URI 很长（几 MB），用 sha1 指纹；普通 URL 直接用原串，便于日志排查。"""
    text = str(url or "")
    if len(text) <= 200:
        return text
    return "sha1:" + hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


def mark_provider_image_failed(url: str, ttl: float = _PROVIDER_IMAGE_FAIL_TTL_SECONDS) -> None:
    """登记一张 provider 拉不动的图片，ttl 秒内不再上送。"""
    key = _image_content_key(url)
    if not key:
        return
    now = time.time()
    if len(_provider_failed_images) > 256:
        _prune_provider_failed_images(now)
    _provider_failed_images[key] = now + max(1.0, float(ttl))
    logger.info(f"[图片黑名单] 已登记 provider 拉取失败的图片，{ttl:.0f}s 内不再上送 | {key[:64]}")


def is_provider_image_failed(url: str) -> bool:
    key = _image_content_key(url)
    if not key:
        return False
    expire_at = _provider_failed_images.get(key)
    if expire_at is None:
        return False
    if expire_at <= time.time():
        _provider_failed_images.pop(key, None)
        return False
    return True


def _prune_provider_failed_images(now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    for key in [k for k, exp in _provider_failed_images.items() if exp <= now]:
        _provider_failed_images.pop(key, None)


def provider_failed_image_count() -> int:
    _prune_provider_failed_images()
    return len(_provider_failed_images)


def _evict_lru(needed: int = 0) -> None:
    """LRU 淘汰，直到缓存有足够空间容纳 needed 字节"""
    global _cache_total_bytes
    while _cache and (_cache_total_bytes + needed > _MAX_CACHE_TOTAL_BYTES):
        lru_url = min(_cache, key=lambda k: _cache[k][2])
        _, size, _ = _cache.pop(lru_url)
        _cache_total_bytes -= size


def _mime_from_content_type(ct: str) -> str:
    """按响应头的 content-type 推断 data URI 的 mime（非图片一律按 jpeg）"""
    if not ct.startswith("image/"):
        return "image/jpeg"
    if "png" in ct:
        return "image/png"
    if "webp" in ct:
        return "image/webp"
    if "gif" in ct:
        return "image/gif"
    return "image/jpeg"


def _downscale_image(content: bytes) -> Optional[Tuple[bytes, str]]:
    """把图片重编码成适合送模型的 JPEG，返回 (bytes, mime)；失败时返回 None。

    只做体积优化，不追求无损：长边缩到 `_IMAGE_DOWNSCALE_MAX_SIDE`，再按
    `_IMAGE_DOWNSCALE_JPEG_QUALITY` 重编码（PNG 截图转 JPEG 通常能小一个数量级）。
    原图带透明通道时铺白底，避免 JPEG 把透明区变成黑块。
    重编码失败时，由调用方决定是否可继续使用原图。
    """
    try:
        from PIL import Image
    except Exception as e:
        logger.warning(f"[图片缓存] 无法导入 PIL，跳过图片重编码: {e!r}")
        return None
    try:
        with Image.open(io.BytesIO(content)) as im:
            im.load()
            width, height = im.size
            scale = _IMAGE_DOWNSCALE_MAX_SIDE / float(max(width, height))
            if scale < 1.0:
                im = im.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS,
                )
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                canvas = Image.new("RGB", im.size, (255, 255, 255))
                canvas.paste(im, mask=im.split()[-1])
                im = canvas
            else:
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=_IMAGE_DOWNSCALE_JPEG_QUALITY, optimize=True)
        return buf.getvalue(), "image/jpeg"
    except Exception as e:
        logger.warning(f"[图片缓存] 图片重编码失败: {e!r}")
        return None


def reencode_image_data_uri_as_jpeg(data_uri: str) -> str:
    """把被上游拒绝的内联图片重编码为 JPEG，失败时返回空字符串。"""
    header, _, encoded = data_uri.partition(",")
    if not (header.startswith("data:image/") and header.endswith(";base64") and encoded):
        return ""
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        return ""
    scaled = _downscale_image(raw)
    if scaled is None:
        return ""
    content, mime = scaled
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{encoded}"


# 第三方上传接口对单个 multipart 字段的体积上限（实测 AnimeTrace / FastAPI 为 1024KB，
# 报错 "Part exceeded maximum size of 1024KB."）。base64 长度按此预算卡，留出余量。
_UPLOAD_PART_LIMIT_BYTES = 1024 * 1024
_UPLOAD_BASE64_BUDGET_BYTES = 900 * 1024
# 压缩逐级降档：(长边上限, JPEG 质量)，先降质量保尺寸，压不下去再缩图
_UPLOAD_SHRINK_STEPS = (
    (1536, 85), (1536, 75), (1280, 75), (1280, 65),
    (1024, 70), (1024, 60), (896, 60), (768, 55), (640, 50), (512, 45),
)


def shrink_data_uri(data_uri: str, budget_bytes: int = _UPLOAD_BASE64_BUDGET_BYTES) -> Optional[str]:
    """把 data URI 压到 base64 长度 ≤ budget_bytes，返回新的 data URI；已达标则原样返回。

    用于把图片提交给有单字段体积上限的第三方接口（AnimeTrace 的 multipart 字段限 1024KB）。
    base64 会让体积涨约 1/3，所以一张 800KB 的图提交时必然超限。
    逐档降长边 + 降 JPEG 质量直到达标；透明通道铺白底（JPEG 不支持透明）。
    压不下去 / PIL 不可用 / 不是 data URI 时返回 None，由调用方自行决定是否原样提交。
    """
    if not data_uri or not data_uri.startswith("data:image/"):
        return None
    _, _, b64 = data_uri.partition(",")
    if not b64 or len(b64) <= budget_bytes:
        return data_uri
    try:
        from PIL import Image
    except Exception as e:
        logger.warning(f"[图片缓存] 无法导入 PIL，跳过上传前压缩: {e!r}")
        return None
    try:
        raw = base64.b64decode(b64)
    except Exception as e:
        logger.warning(f"[图片缓存] 上传前压缩：base64 解码失败: {e!r}")
        return None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            base = im.convert("RGBA") if im.mode in ("RGBA", "LA", "P") else im.convert("RGB")
            for max_side, quality in _UPLOAD_SHRINK_STEPS:
                width, height = base.size
                scale = max_side / float(max(width, height))
                if scale < 1.0:
                    work = base.resize(
                        (max(1, int(width * scale)), max(1, int(height * scale))),
                        Image.LANCZOS,
                    )
                else:
                    work = base
                if work.mode == "RGBA":
                    canvas = Image.new("RGB", work.size, (255, 255, 255))
                    canvas.paste(work, mask=work.split()[-1])
                    work = canvas
                buf = io.BytesIO()
                work.save(buf, format="JPEG", quality=quality, optimize=True)
                out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                if len(out_b64) <= budget_bytes:
                    logger.info(
                        f"[图片缓存] 上传前压缩 {len(b64) / 1024:.0f}KB → {len(out_b64) / 1024:.0f}KB base64"
                        f"（长边 ≤{max_side} / q{quality}）"
                    )
                    return f"data:image/jpeg;base64,{out_b64}"
        logger.warning(f"[图片缓存] 上传前压缩到极限仍超预算（{len(b64) / 1024:.0f}KB base64）")
        return None
    except Exception as e:
        logger.warning(f"[图片缓存] 上传前压缩失败: {e!r}")
        return None


def _sniff_image_format(content: bytes) -> Optional[str]:
    """用 PIL 嗅探图片真实格式（不信任 Content-Type）；识别不出返回 None。"""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(content)) as im:
            return im.format
    except Exception:
        return None


def _normalize_image_for_api(content: bytes) -> Optional[Tuple[bytes, str]]:
    """把图片整理成「体积合适 + 上游认识的格式」，返回 (bytes, mime)；识别不了返回 None。

    - 真实格式属于 `_ACCEPTED_IMAGE_FORMATS` 且未超阈值 → 原样返回，但 mime 按**真实格式**修正。
      QQ 图片下载的 Content-Type 常是 `application/octet-stream`，旧实现一律标成 `image/jpeg`，
      字节与声明的类型对不上就会被上游整条请求拒掉（实测 DeepSeek：
      "You have uploaded an unsupported image … webp, png, jpeg, and gif"）。
    - 格式不被接受（bmp/tiff/avif/heic/ico…）或体积超阈值 → 重编码为 JPEG（透明铺白底，超尺寸先缩放）。
    - 连 PIL 都打不开（损坏/非图片）→ 返回 None，调用方跳过这张图：
      宁可少一张图，也不让整个请求 400 挂掉。
    """
    fmt = _sniff_image_format(content)
    if fmt is None:
        return None
    if fmt in _ACCEPTED_IMAGE_FORMATS and len(content) <= _IMAGE_DOWNSCALE_THRESHOLD_BYTES:
        return content, _PIL_FORMAT_TO_MIME[fmt]
    scaled = _downscale_image(content)
    if scaled:
        return scaled
    if fmt in _ACCEPTED_IMAGE_FORMATS:  # 重编码失败但格式本身可用 → 退回原图 + 真实 mime
        return content, _PIL_FORMAT_TO_MIME[fmt]
    return None


def _read_local_image(url: str) -> bytes:
    path = unquote(urlparse(url).path)
    if path.startswith("/") and len(path) > 2 and path[2] == ":":
        path = path[1:]
    with open(path, "rb") as f:
        return f.read(32 * 1024 * 1024 + 1)


async def _download_raw_image(url: str) -> Optional[Tuple[bytes, str]]:
    """取得真实图片字节；GIF 在进入普通图片压缩前必须先保留完整动画。"""
    try:
        if _is_data_uri(url):
            header, _, encoded = url.partition(",")
            if not header.endswith(";base64"):
                return None
            return base64.b64decode(encoded, validate=True), header[5:-7]
        if url.startswith("file:///"):
            return await asyncio.to_thread(_read_local_image, url), "image/unknown"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        if "qpic.cn" in url or "qq.com" in url:
            headers["Referer"] = "https://im.qq.com/"
        async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True, headers=headers) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content, _mime_from_content_type(resp.headers.get("content-type", ""))
    except Exception as e:
        is_qq_media = "multimedia.nt.qq.com.cn" in url or "multimedia.qq.com" in url
        if is_qq_media:
            _known_bad_urls.add(url)
            logger.debug(f"[图片缓存] QQ多媒体URL下载失败(预期): {e} | {url[:80]}")
        else:
            logger.warning(f"[图片缓存] 下载失败: {e} | {url[:80]}")
        return None


async def _download_as_data_uri(url: str) -> Optional[str]:
    """下载远程图片并转为 data URI；超大图/非主流格式先规范化再转"""
    downloaded = await _download_raw_image(url)
    if downloaded is None:
        return None
    raw, declared_mime = downloaded
    normalized = _normalize_image_for_api(raw)
    if normalized is None:
        logger.warning(f"[图片缓存] 图片无法识别或格式不受支持，跳过（声明类型 {declared_mime}）: {url[:80]}")
        return None
    content, mime = normalized
    if content is not raw:
        logger.info(
            f"[图片缓存] 图片已规范化 {len(raw) / 1024:.0f}KB → {len(content) / 1024:.0f}KB（{mime}）: {url[:80]}"
        )
    if len(content) > _MAX_SINGLE_IMAGE_BYTES:
        logger.warning(f"[图片缓存] 图片过大 ({len(content)} bytes)，跳过: {url[:80]}")
        return None
    b64 = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{b64}"


async def resolve_url(url: str, force_base64: bool = False) -> str:
    """将图片 URL 解析为可提交 API 的形式。

    已是 data URI 或缓存命中时直接返回；公开 http(s) URL 默认直传（不下载），
    除非 force_base64 或该 URL 已被标记直传失败；下载失败返回空字符串。"""
    global _cache_total_bytes
    if not url or _is_data_uri(url):
        return url

    # 直传优先：公开 URL 原样传给 API，省下载与 base64 重传开销
    if not force_base64 and url not in _passthrough_bad and _is_direct_passable(url):
        return url

    cached = _cache.get(url)
    if cached:
        _cache[url] = (cached[0], cached[1], time.time())
        return cached[0]

    # 已知下载失败的 URL 直接跳过
    if url in _known_bad_urls:
        return ""

    data_uri = await _download_as_data_uri(url)
    if not data_uri:
        return ""  # 下载失败，返回空字符串供调用方过滤

    size = len(data_uri.encode("utf-8"))
    _evict_lru(size)
    _cache[url] = (data_uri, size, time.time())
    _cache_total_bytes += size

    if config.DEBUG_LEVEL > 0:
        logger.debug(f"[图片缓存] 已缓存 {size} bytes, 总计 {_cache_total_bytes} bytes: {url[:80]}")
    return data_uri


async def resolve_urls(urls: List[str], force_base64: bool = False) -> List[str]:
    """批量解析图片 URL，返回可提交 API 的列表（data URI 或直传 URL）。过滤失败项和重复项。"""
    if not urls:
        return []
    # 去重，保持顺序
    seen: Set[str] = set()
    unique_urls: List[str] = []
    for u in urls:
        if u and u not in seen:
            seen.add(u)
            unique_urls.append(u)
    tasks = [resolve_url(u, force_base64=force_base64) for u in unique_urls]
    results = await asyncio.gather(*tasks)
    return [r for r in results if r]


async def resolve_urls_keep_order(urls: List[str], force_base64: bool = False) -> List[str]:
    """按输入顺序逐项解析，失败项为空字符串（不过滤、不去重），供调用方按位置对齐；同一 URL 只解析一次。"""
    if not urls:
        return []
    unique_urls = list(dict.fromkeys(u for u in urls if u))
    results = await asyncio.gather(*(resolve_url(u, force_base64=force_base64) for u in unique_urls))
    mapping = dict(zip(unique_urls, results))
    return [(mapping.get(u) or "") if u else "" for u in urls]


def resolve_gif_mode(profile: Optional[Dict[str, Any]]) -> str:
    """profile.gif_mode：auto（默认）/ video / contact_sheet / first_frame。"""
    profile = profile or {}
    mode = str(profile.get("gif_mode") or "auto").strip().lower()
    if mode not in {"auto", "video", "contact_sheet", "first_frame"}:
        logger.warning(f"未知 gif_mode={mode}，回退 auto")
        mode = "auto"
    if mode != "auto":
        return mode
    model = str(profile.get("model") or "").strip().lower()
    protocol = str(profile.get("protocol") or "openai").strip().lower()
    # M4 官方 OpenAI 兼容端点支持 video_url；其他模型默认走通用时序拼图。
    if model in {"minimax-m4", "minimax/minimax-m4"} and protocol in {"", "openai"}:
        return "video"
    return "contact_sheet"


def _looks_like_gif_url(url: str) -> bool:
    if url.lower().startswith("data:image/gif"):
        return True
    parsed = urlparse(url)
    text = (parsed.path + "?" + parsed.query).lower()
    return ".gif" in parsed.path.lower() or "format=gif" in text or "type=gif" in text


def _media_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()


def _cache_gif_source(url: str, raw: bytes) -> None:
    _gif_source_cache[url] = (raw, time.time())
    total = sum(len(item[0]) for item in _gif_source_cache.values())
    while _gif_source_cache and total > _MAX_GIF_SOURCE_CACHE_BYTES:
        oldest = min(_gif_source_cache, key=lambda key: _gif_source_cache[key][1])
        total -= len(_gif_source_cache.pop(oldest)[0])


def _cache_gif_derived(key: str, parts: List[Dict[str, Any]], meta: Dict[str, Any]) -> None:
    size = sum(len(str(part.get("image_url", {}).get("url", ""))) + len(str(part.get("video_url", {}).get("url", ""))) for part in parts)
    _gif_derived_cache[key] = (parts, meta, size, time.time())
    total = sum(item[2] for item in _gif_derived_cache.values())
    while _gif_derived_cache and total > _MAX_GIF_DERIVED_CACHE_BYTES:
        oldest = min(_gif_derived_cache, key=lambda item: _gif_derived_cache[item][3])
        total -= _gif_derived_cache.pop(oldest)[2]


async def _process_gif(url: str, raw: bytes, mode: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    from . import gif_processor

    _cache_gif_source(url, raw)
    source_hash = hashlib.sha256(raw).hexdigest()
    cache_key = f"{source_hash}:{gif_processor.GIF_PROCESSOR_VERSION}:{mode}"
    cached = _gif_derived_cache.get(cache_key)
    if cached:
        _gif_derived_cache[cache_key] = (cached[0], cached[1], cached[2], time.time())
        for part in cached[0]:
            if part.get("type") == "video_url":
                data_uri = str((part.get("video_url") or {}).get("url") or "")
                if data_uri:
                    _video_source_urls[_media_key(data_uri)] = url
        return cached[0], cached[1]
    actual_mode = mode
    try:
        if mode == "video":
            try:
                content, meta = await asyncio.to_thread(gif_processor.encode_m4_video, raw)
                data_uri = gif_processor.mp4_data_uri(content)
                parts = [{
                    "type": "video_url",
                    "video_url": {"url": data_uri, "fps": gif_processor.M4_GIF_FPS, "detail": "low"},
                }]
                _video_source_urls[_media_key(data_uri)] = url
                meta["kind"] = "video"
            except Exception as e:
                logger.warning(f"[GIF] 视频编码失败，回退时序拼图: {e!r}")
                actual_mode = "contact_sheet"
        if actual_mode == "contact_sheet":
            sheets, meta = await asyncio.to_thread(gif_processor.build_contact_sheets, raw)
            parts = [{"type": "image_url", "image_url": {"url": gif_processor.jpeg_data_uri(sheet)}} for sheet in sheets]
            meta["kind"] = "contact_sheet"
        elif actual_mode == "first_frame":
            raise ValueError("按配置仅保留首帧")
        if not parts:
            raise ValueError("GIF 未生成可用媒体")
    except Exception as e:
        if mode != "first_frame":
            logger.warning(f"[GIF] 动图处理失败，仅保留首帧: {e!r}")
        try:
            content = await asyncio.to_thread(gif_processor.first_frame_jpeg, raw)
            parts = [{"type": "image_url", "image_url": {"url": gif_processor.jpeg_data_uri(content)}}]
            meta = {"kind": "first_frame", "animated": True, "configured": mode == "first_frame"}
        except Exception as fallback_error:
            logger.warning(f"[GIF] 首帧兜底也失败: {fallback_error!r}")
            return [], {}
    _cache_gif_derived(cache_key, parts, meta)
    return parts, meta


async def _resolve_chat_media_one(url: str, profile: Optional[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """聊天主链路专用：普通图片保持原逻辑，动画 GIF 进入视频/拼图处理器。"""
    global _cache_total_bytes
    if not url:
        return [], {}
    needs_raw = (
        _looks_like_gif_url(url)
        or bool(profile and profile.get("force_base64"))
        or url in _passthrough_bad
        or not _is_direct_passable(url)
    )
    if not needs_raw:
        resolved = await resolve_url(url)
        return ([{"type": "image_url", "image_url": {"url": resolved}}] if resolved else []), {}
    cached_image = _cache.get(url)
    if cached_image and not cached_image[0].startswith("data:image/gif"):
        _cache[url] = (cached_image[0], cached_image[1], time.time())
        return [{"type": "image_url", "image_url": {"url": cached_image[0]}}], {}
    cached_source = _gif_source_cache.get(url)
    if cached_source:
        _gif_source_cache[url] = (cached_source[0], time.time())
        raw, declared_mime = cached_source[0], "image/gif"
    elif cached_image:
        raw = base64.b64decode(cached_image[0].split(",", 1)[1], validate=True)
        declared_mime = "image/gif"
    else:
        downloaded = await _download_raw_image(url)
        if downloaded is None:
            return [], {}
        raw, declared_mime = downloaded
    if _sniff_image_format(raw) == "GIF":
        try:
            from . import gif_processor
            info = gif_processor.inspect_gif(raw)
            if info["animated"]:
                return await _process_gif(url, raw, resolve_gif_mode(profile))
        except Exception as e:
            logger.warning(f"[GIF] 读取动画信息失败: {e!r}")
    normalized = _normalize_image_for_api(raw)
    if normalized is None:
        logger.warning(f"[图片缓存] 图片无法识别或格式不受支持，跳过（声明类型 {declared_mime}）: {url[:80]}")
        return [], {}
    content, mime = normalized
    if len(content) > _MAX_SINGLE_IMAGE_BYTES:
        return [], {}
    data_uri = f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"
    if not _is_data_uri(url) and not url.startswith("file:///"):
        existing = _cache.get(url)
        size = len(data_uri.encode("utf-8"))
        if existing and existing[0] == data_uri:
            _cache[url] = (data_uri, size, time.time())
        else:
            previous_size = existing[1] if existing else 0
            _evict_lru(max(0, size - previous_size))
            _cache[url] = (data_uri, size, time.time())
            _cache_total_bytes += size - previous_size
    return [{"type": "image_url", "image_url": {"url": data_uri}}], {}


async def resolve_chat_media(
    urls: List[str], profile: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
    """批量解析聊天媒体；同一 URL 只处理一次，返回原 URL 到内容块/动图元数据的映射。"""
    unique_urls = list(dict.fromkeys(url for url in urls if url))
    results = await asyncio.gather(*(_resolve_chat_media_one(url, profile) for url in unique_urls))
    return (
        {url: result[0] for url, result in zip(unique_urls, results)},
        {url: result[1] for url, result in zip(unique_urls, results) if result[1]},
    )


def format_gif_note(number: int, meta: Dict[str, Any]) -> str:
    """把动图采样语义附在原图片编号旁；文本随内容确定，不逐轮变化。"""
    kind = meta.get("kind")
    if kind == "first_frame":
        reason = "按配置" if meta.get("configured") else "处理失败，"
        return f"[图片{number}为动图，{reason}仅显示首帧]"
    duration = float(meta.get("duration_ms", 0)) / 1000.0
    source_frames = int(meta.get("frames", 0) or 0)
    sampled = int(meta.get("sampled_frames", 0) or 0)
    if kind == "video":
        return f"[图片{number}为动图：原{duration:.2f}秒/{source_frames}帧，按2fps采样{sampled}帧]"
    layouts = meta.get("layouts") or []
    if kind == "contact_sheet" and layouts:
        layout_text = "；".join(
            f"第{item['sheet']}张{item['cols']}列{item['rows']}行" for item in layouts
        )
        return (
            f"[图片{number}为动图：原{duration:.2f}秒/{source_frames}帧，采样{sampled}帧，"
            f"共{len(layouts)}张拼图（{layout_text}）；每张按从左到右、从上到下阅读，格内标注原时间]"
        )
    return ""


async def fallback_videos_to_sheets(messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    """provider 400 拒绝 video_url 时，用同一原 GIF 的确定性拼图原位替换。"""
    changed = False
    result: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list) or not any(isinstance(part, dict) and part.get("type") == "video_url" for part in content):
            result.append(message)
            continue
        new_content: List[Any] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "video_url":
                new_content.append(part)
                continue
            data_uri = str((part.get("video_url") or {}).get("url") or "")
            source_url = _video_source_urls.get(_media_key(data_uri))
            if not source_url:
                new_content.append(part)
                continue
            parts, _ = await _resolve_chat_media_one(source_url, {"gif_mode": "contact_sheet"})
            if parts:
                new_content.extend(parts)
                changed = True
            else:
                new_content.append(part)
        copied = dict(message)
        copied["content"] = new_content
        result.append(copied)
    return result, changed


def collect_active_urls(messages: List) -> Set[str]:
    """从 prompt_messages 中收集所有仍在上下文中的图片 URL"""
    from .persistent_data_manager import ChatMessageData
    active: Set[str] = set()
    for item in messages:
        if isinstance(item, ChatMessageData) and item.images:
            for url in item.images:
                if url and (not _is_data_uri(url) or url.startswith("data:image/gif")):
                    active.add(url)
    return active


def purge_stale(active_urls: Set[str]) -> None:
    """清除不在活跃集合中的缓存条目和已知坏 URL 记录"""
    global _cache_total_bytes
    stale = [u for u in _cache if u not in active_urls]
    for u in stale:
        _, size, _ = _cache.pop(u)
        _cache_total_bytes -= size
    stale_bad = [u for u in _known_bad_urls if u not in active_urls]
    for u in stale_bad:
        _known_bad_urls.discard(u)
    stale_pt = [u for u in _passthrough_bad if u not in active_urls]
    for u in stale_pt:
        _passthrough_bad.discard(u)
    stale_gif = [u for u in _gif_source_cache if u not in active_urls]
    for u in stale_gif:
        _gif_source_cache.pop(u, None)
    stale_videos = [key for key, source_url in _video_source_urls.items() if source_url not in active_urls]
    for key in stale_videos:
        _video_source_urls.pop(key, None)
    if stale:
        logger.info(f"[图片缓存] 清除 {len(stale)} 条过期缓存, 剩余 {_cache_total_bytes} bytes")
    if stale_bad:
        logger.debug(f"[图片缓存] 清除 {len(stale_bad)} 条过期坏URL记录")
    if stale_pt:
        logger.debug(f"[图片缓存] 清除 {len(stale_pt)} 条过期直传失败记录")
