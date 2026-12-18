"""外部画图协议层：**零插件依赖**（只用标准库 + httpx + Pillow），不 import ..config。

单独拆出来有两个原因：
1. `external_draw.py` 里的协议细节（端点、字段、返回解析）能脱离 NoneBot 插件单独测试；
2. 冒烟测试脚本可以按文件路径直接加载本模块，绕开插件包 `__init__` 的 import 副作用
   （插件 config 模块 import 时会 `yaml.dump` 回写主配置，脚本直接 import 会毁掉注释）。

两种协议（实测结论，见 docs/AGENTS.md）：
- `images`：POST {base_url}/v1/images/generations，参考图走 **`image` 数组**。
  Seedream 只认这个端点；走 OpenAI 的 /v1/images/edits + multipart 文件字段时，
  中转站不映射 image 参数，返回 200 但 `usage.input_images == 0`（参考图静默丢失）。
- `chat`：POST {base_url}/v1/chat/completions，参考图走 `content` 里的 `image_url` 数组。
  Nano Banana 系列只认这个端点（价格页原文："使用chat接口调用非gpt的图片接口"）。
"""

import base64
import io
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

PROTOCOL_IMAGES = "images"
PROTOCOL_CHAT = "chat"

# 参考图兜底上限：超过 2.61M 像素就等比压缩（seed / nb3c / moss 三条路径统一口径）。
# 实测两张各 ~1.4MB 的 JPEG（base64 后 payload 约 3.5MB）会让中转站 524，且**照样计费**。
DEFAULT_MAX_INPUT_PIXELS = 2_610_000
DEFAULT_JPEG_QUALITY = 85

# 出图尺寸上限：Seedream 按**输出像素**分档计费（实测：≤2.61M=0.1144 CA，
# 2.61M–4.63M=0.2024 CA，4.63M–8.3M=0.4576 CA）。贴着 2.61M 上限出图既拿到最便宜档
# 又不浪费分辨率，所以 images 协议默认按画幅反算到刚好卡在这个上限。
SEED_MAX_OUTPUT_PIXELS = 2_605_000  # 2.61M 留一点余量，避免边界判档
DEFAULT_SIZE = "2K"

# 画幅 → 宽高比
ASPECT_RATIO: Dict[str, Tuple[int, int]] = {
    "1:1": (1, 1), "3:2": (3, 2), "2:3": (2, 3),
    "16:9": (16, 9), "9:16": (9, 16),
}


def size_for_aspect(aspect: str, max_pixels: int = SEED_MAX_OUTPUT_PIXELS) -> str:
    """按画幅算出**贴着像素上限**的尺寸（`宽x高`）。

    Seedream 的 size 支持直接写像素值（实测 `1211x2153` 精确按此输出），比例完全由 size 决定，
    没有独立的 ratio 参数。实测 9:16 → 1206x2144（2,585,664 px）稳定落在 ≤2.61M 档。
    """
    aw, ah = ASPECT_RATIO.get(aspect) or ASPECT_RATIO["1:1"]
    k = int((max_pixels / (aw * ah)) ** 0.5)
    while k > 1 and (aw * k) * (ah * k) > max_pixels:
        k -= 1
    return f"{aw * k}x{ah * k}"

_DATA_URI_RE = re.compile(
    r"data:image/(?P<mime>[a-zA-Z0-9+.\-]+);base64,(?P<b64>[A-Za-z0-9+/=\s]{200,})"
)
_URL_RE = re.compile(r"https?://[^\s\)\]\"'<>]+")
_BARE_B64_RE = re.compile(r"^[A-Za-z0-9+/=\s]{2000,}$")


# =========================
# 输入图处理
# =========================

def shrink_to_data_uri(
    data_uri: str,
    max_pixels: int = DEFAULT_MAX_INPUT_PIXELS,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> Optional[str]:
    """兜底压缩：超过 `max_pixels` 的图等比压到上限以内并转 JPEG；**未超限原样返回**。

    **等比缩放**：新高度始终由新宽度按原宽高比推出，不做独立取整，
    因此压缩后宽高比与原图一致（只允许 1px 的取整误差）。
    解析失败返回 None（调用方跳过这张图）。
    """
    try:
        from PIL import Image

        header, _, b64 = data_uri.partition(",")
        if not b64:
            return None
        raw = base64.b64decode(re.sub(r"\s", "", b64))
        im = Image.open(io.BytesIO(raw))
        w, h = im.size
        if w * h <= max_pixels:
            return data_uri
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGB")
        scale = (max_pixels / (w * h)) ** 0.5
        nw = max(1, int(w * scale))
        nh = max(1, int(round(nw * h / w)))
        # 截断后可能仍略超上限：收窄一格再按原比例推高，保证等比且不超
        while nw * nh > max_pixels and nw > 1:
            nw -= 1
            nh = max(1, int(round(nw * h / w)))
        im = im.resize((nw, nh), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, subsampling=0)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def data_uri_size(data_uri: str) -> Tuple[int, int]:
    """读 data URI 的像素尺寸，失败返回 (0, 0)。"""
    try:
        from PIL import Image

        _, _, b64 = data_uri.partition(",")
        raw = base64.b64decode(re.sub(r"\s", "", b64))
        im = Image.open(io.BytesIO(raw))
        return im.size
    except Exception:
        return (0, 0)


# =========================
# 返回解析
# =========================

def _collect(obj: Any, urls: List[str], b64s: List[Tuple[str, str]]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            # b64_json 字段是裸 base64，没有 data URI 前缀
            if key in ("b64_json", "base64") and isinstance(value, str) and _BARE_B64_RE.match(value):
                b64s.append(("png", value))
                continue
            _collect(value, urls, b64s)
    elif isinstance(obj, list):
        for value in obj:
            _collect(value, urls, b64s)
    elif isinstance(obj, str):
        for m in _DATA_URI_RE.finditer(obj):
            b64s.append((m.group("mime"), m.group("b64")))
        for m in _URL_RE.finditer(obj):
            url = m.group(0)
            if re.search(r"\.(png|jpe?g|webp)(\?|$)", url, re.IGNORECASE):
                urls.append(url)


def extract_images(resp: Any) -> List[Dict[str, Any]]:
    """从响应里抠出图片，返回 [{bytes, mime, source}]。

    两种协议都覆盖：`data[].url` / `data[].b64_json`（images 协议），
    以及 markdown `![image](data:image/jpeg;base64,...)`（chat 协议）。
    """
    urls: List[str] = []
    b64s: List[Tuple[str, str]] = []
    _collect(resp, urls, b64s)

    out: List[Dict[str, Any]] = []
    seen = set()
    for mime, b64 in b64s:
        try:
            raw = base64.b64decode(re.sub(r"\s", "", b64))
        except Exception:
            continue
        # 不同图片可能共享相同的 PNG/JPEG 文件头。
        if not raw or raw in seen:
            continue
        seen.add(raw)
        out.append({"bytes": raw, "mime": f"image/{mime}", "source": "base64"})
    for url in dict.fromkeys(urls):
        out.append({"url": url, "mime": "image/png", "source": "url"})
    return out


async def download_images(items: List[Dict[str, Any]], timeout: float = 300.0) -> List[Dict[str, Any]]:
    """把 extract_images 里的 url 项下载成 bytes。"""
    out: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as client:
        for item in items:
            if item.get("bytes"):
                out.append(item)
                continue
            url = item.get("url")
            if not url:
                continue
            try:
                resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                out.append({"bytes": resp.content, "mime": item.get("mime") or "image/png",
                            "source": "url"})
            except Exception:
                continue
    return out


# =========================
# 协议调用
# =========================

def build_payload(
    protocol: str,
    model: str,
    prompt: str,
    images: Optional[List[str]] = None,
    size: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按协议拼请求体。images 是 data URI 列表（已压缩）。"""
    payload: Dict[str, Any] = {"model": model}
    if protocol == PROTOCOL_IMAGES:
        payload["prompt"] = prompt
        payload["response_format"] = "url"
        # watermark 默认 true 会打「AI生成」水印
        payload["watermark"] = False
        if size:
            payload["size"] = size
        if images:
            # 数组 = 多参考图融合；这是 Seedream 唯一认的参考图入口
            payload["image"] = list(images)
    elif protocol == PROTOCOL_CHAT:
        content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
        for uri in images or []:
            content.append({"type": "image_url", "image_url": {"url": uri}})
        payload["stream"] = False
        payload["messages"] = [{"role": "user", "content": content}]
    else:
        raise ValueError(f"未知画图协议: {protocol}")
    if extra:
        payload.update(extra)
    return payload


async def call_generate(
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    images: Optional[List[str]] = None,
    size: Optional[str] = None,
    timeout: float = 600.0,
    extra: Optional[Dict[str, Any]] = None,
    provider_headers: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """调一次出图，返回 (图片列表, 原始响应)。

    图片列表里每项是 {bytes, mime, source}；原始响应保留 usage 供计费核对。
    """
    payload = build_payload(protocol, model, prompt, images, size, extra)
    path = "/v1/images/generations" if protocol == PROTOCOL_IMAGES else "/v1/chat/completions"
    url = base_url.rstrip("/") + path
    headers = {
        **(provider_headers or {}),
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "ATRI-NaturelGPT/1.0 (QQ chatbot)",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
    items = await download_images(extract_images(data))
    return items, data
