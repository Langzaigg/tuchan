"""GIF 动图预处理：M4 原生视频与其他视觉模型的时序拼图。"""

import base64
import hashlib
import io
import math
import os
import subprocess
import tempfile
from typing import Any, Dict, Iterator, List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

GIF_PROCESSOR_VERSION = 1
M4_GIF_FPS = 2
M4_MAX_SECONDS = 30 * 60
M4_MAX_PIXELS_PER_PAIR = 301_056_000
M4_MAX_LONG_SIDE = 504
MAX_GIF_SOURCE_BYTES = 32 * 1024 * 1024
MAX_GIF_SOURCE_FRAMES = 2000
SHEET_MAX_TOTAL_FRAMES = 48
SHEET_MAX_FRAMES_PER_SHEET = 12
SHEET_MAX_PIXELS = 1300 * 1300
SHEET_MAX_SIDE = 1600
SHEET_MIN_CELL_SHORT_SIDE = 192
SHEET_LABEL_HEIGHT = 24


def _round_duration_frames(duration_seconds: float) -> int:
    """M4 固定 fps=2：round(时长 × fps / 2) × 2，至少两帧。"""
    return max(2, int(math.floor(max(0.0, duration_seconds) + 0.5)) * 2)


def inspect_gif(raw: bytes) -> Dict[str, Any]:
    """读取完整时序和精确帧哈希；单帧 GIF 由调用方继续走普通图片链路。"""
    if not raw or len(raw) > MAX_GIF_SOURCE_BYTES:
        raise ValueError("GIF 为空或超过 32MB")
    with Image.open(io.BytesIO(raw)) as im:
        if im.format != "GIF":
            raise ValueError("不是 GIF")
        frame_count = int(getattr(im, "n_frames", 1) or 1)
        if frame_count > MAX_GIF_SOURCE_FRAMES:
            raise ValueError("GIF 帧数超过 2000")
        durations: List[int] = []
        starts: List[int] = []
        hashes: List[str] = []
        unique_indices: List[int] = []
        seen = set()
        elapsed = 0
        for index in range(frame_count):
            im.seek(index)
            starts.append(elapsed)
            duration = max(0, int(im.info.get("duration", 0) or 0))
            durations.append(duration)
            elapsed += duration
            digest = hashlib.sha256(im.convert("RGBA").tobytes()).hexdigest()
            hashes.append(digest)
            if digest not in seen:
                seen.add(digest)
                unique_indices.append(index)
        duration_ms = sum(durations)
        if duration_ms <= 0:
            # 零延迟 GIF 按常见的 10fps 兜底，避免无法计算时间轴。
            durations = [100] * frame_count
            starts = [i * 100 for i in range(frame_count)]
            duration_ms = frame_count * 100
        return {
            "width": int(im.width),
            "height": int(im.height),
            "frames": frame_count,
            "unique_frames": len(unique_indices),
            "duration_ms": duration_ms,
            "animated": frame_count > 1 and len(unique_indices) > 1,
            "durations": durations,
            "starts": starts,
            "hashes": hashes,
            "unique_indices": unique_indices,
        }


def _sample_indices(info: Dict[str, Any], mode: str) -> List[int]:
    duration = info["duration_ms"] / 1000.0
    if mode == "video":
        count = _round_duration_frames(duration)
        if count / M4_GIF_FPS > M4_MAX_SECONDS:
            raise ValueError("GIF 超过 M4 的 30 分钟视频上限")
        source_indices = list(range(info["frames"]))
    else:
        # 图片通道最多 48 个有效时刻（通常 1～4 张拼图）；长动画自动降低有效采样率。
        count = min(
            int(info["unique_frames"]),
            SHEET_MAX_TOTAL_FRAMES,
            _round_duration_frames(duration),
        )
        source_indices = list(info["unique_indices"])
    if count <= 1:
        return source_indices[:1]
    if len(source_indices) == 1:
        return source_indices * count
    last = len(source_indices) - 1
    return [source_indices[int(round(i * last / (count - 1)))] for i in range(count)]


def iter_sampled_frames(raw: bytes, info: Dict[str, Any], indices: Sequence[int]) -> Iterator[Tuple[Image.Image, int, int]]:
    """按源帧号解码，Pillow 负责 GIF dispose / 透明帧合成。"""
    with Image.open(io.BytesIO(raw)) as im:
        for index in indices:
            im.seek(index)
            rgba = im.convert("RGBA")
            frame = Image.new("RGB", rgba.size, (255, 255, 255))
            frame.paste(rgba, mask=rgba.split()[-1])
            yield frame, index, int(info["starts"][index])


def _even_size(width: int, height: int) -> Tuple[int, int]:
    return max(2, int(width) // 2 * 2), max(2, int(height) // 2 * 2)


def _video_size(width: int, height: int, frame_count: int) -> Tuple[int, int]:
    scale = min(1.0, M4_MAX_LONG_SIDE / float(max(width, height)))
    out_w, out_h = _even_size(width * scale, height * scale)
    pairs = max(1, frame_count // 2)
    used = out_w * out_h * pairs
    if used > M4_MAX_PIXELS_PER_PAIR:
        scale = math.sqrt(M4_MAX_PIXELS_PER_PAIR / float(used))
        out_w, out_h = _even_size(out_w * scale, out_h * scale)
    if out_w * out_h * pairs > M4_MAX_PIXELS_PER_PAIR:
        raise ValueError("GIF 无法满足 M4 视频像素预算")
    return out_w, out_h


def _ffmpeg_path() -> str:
    override = os.environ.get("GIF_FFMPEG_EXE")
    if override:
        return override
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def encode_m4_video(raw: bytes) -> Tuple[bytes, Dict[str, Any]]:
    """仅编码 M4 实际会抽到的帧；输出恒为 2fps，时长约等于原 GIF。"""
    info = inspect_gif(raw)
    if not info["animated"]:
        raise ValueError("静态 GIF 不需要视频化")
    indices = _sample_indices(info, "video")
    count = len(indices)
    out_w, out_h = _video_size(info["width"], info["height"], count)
    ffmpeg = _ffmpeg_path()
    with tempfile.TemporaryDirectory(prefix="naturel_gif_") as tmp:
        output = os.path.join(tmp, "animation.mp4")
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{out_w}x{out_h}",
            "-r", str(M4_GIF_FPS), "-i", "pipe:0", "-an",
            "-c:v", "libx264", "-preset", "medium", "-crf", "28",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", output,
        ]
        with tempfile.TemporaryFile() as error_log:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=error_log,
            )
            try:
                assert process.stdin is not None
                for frame, _, _ in iter_sampled_frames(raw, info, indices):
                    if frame.size != (out_w, out_h):
                        frame = frame.resize((out_w, out_h), Image.LANCZOS)
                    process.stdin.write(frame.tobytes())
                process.stdin.close()
                return_code = process.wait(timeout=max(60, min(600, count * 2)))
            except Exception:
                process.kill()
                process.wait()
                raise
            if return_code:
                error_log.seek(0)
                detail = error_log.read().decode("utf-8", "replace")[-1000:]
                raise RuntimeError(f"FFmpeg 编码失败: {detail}")
        with open(output, "rb") as f:
            content = f.read()
    return content, {
        **{k: v for k, v in info.items() if k not in {"durations", "starts", "hashes", "unique_indices"}},
        "sampled_frames": count,
        "fps": M4_GIF_FPS,
        "output_width": out_w,
        "output_height": out_h,
    }


def _layout_for_count(count: int, width: int, height: int) -> Dict[str, Any]:
    """枚举小网格，在总像素预算内兼顾空格、画幅和单格有效分辨率。"""
    candidates = []
    for rows in range(1, 5):
        for cols in range(1, 5):
            capacity = rows * cols
            if capacity < count or capacity > SHEET_MAX_FRAMES_PER_SHEET:
                continue
            raw_w = cols * width
            raw_h = rows * (height + SHEET_LABEL_HEIGHT)
            scale = min(
                1.0,
                math.sqrt(SHEET_MAX_PIXELS / float(raw_w * raw_h)),
                SHEET_MAX_SIDE / float(raw_w),
                SHEET_MAX_SIDE / float(raw_h),
            )
            cell_w = max(1, int(width * scale))
            cell_h = max(1, int(height * scale))
            short_side = min(cell_w, cell_h)
            too_small = short_side < min(SHEET_MIN_CELL_SHORT_SIDE, min(width, height))
            aspect = raw_w / float(raw_h)
            score = (
                (1000 if too_small else 0)
                + (capacity - count) * 0.4
                + abs(math.log(max(0.01, aspect)))
                - min(cell_w * cell_h, SHEET_MAX_PIXELS) / SHEET_MAX_PIXELS * 0.1
            )
            candidates.append({
                "rows": rows, "cols": cols, "cell_w": cell_w, "cell_h": cell_h,
                "score": score, "too_small": too_small,
            })
    if not candidates:
        raise ValueError("没有可用的拼图布局")
    return min(candidates, key=lambda item: item["score"])


def _max_frames_per_sheet(width: int, height: int) -> int:
    for count in range(SHEET_MAX_FRAMES_PER_SHEET, 0, -1):
        if not _layout_for_count(count, width, height)["too_small"]:
            return count
    return 1


def _balanced_chunks(frames: List[Dict[str, Any]], maximum: int) -> List[List[Dict[str, Any]]]:
    sheet_count = int(math.ceil(len(frames) / float(maximum)))
    base, extra = divmod(len(frames), sheet_count)
    sizes = [base + (1 if i < extra else 0) for i in range(sheet_count)]
    groups = []
    offset = 0
    for size in sizes:
        groups.append(frames[offset:offset + size])
        offset += size
    return groups


def _font() -> Any:
    try:
        return ImageFont.truetype("DejaVuSans.ttf", 15)
    except Exception:
        return ImageFont.load_default()


def build_contact_sheets(raw: bytes) -> Tuple[List[bytes], Dict[str, Any]]:
    """按时序采样并生成一张或多张 JPEG 拼图；帧数与网格均随内容自适应。"""
    info = inspect_gif(raw)
    if not info["animated"]:
        raise ValueError("静态 GIF 不需要拼图")
    indices = _sample_indices(info, "contact_sheet")
    frames = [
        {"image": frame, "source_index": source_index, "start_ms": start_ms, "sample_index": sample_index}
        for sample_index, (frame, source_index, start_ms) in enumerate(iter_sampled_frames(raw, info, indices))
    ]
    if not frames:
        raise ValueError("GIF 没有可用帧")
    maximum = _max_frames_per_sheet(info["width"], info["height"])
    groups = _balanced_chunks(frames, maximum)
    output: List[bytes] = []
    layouts = []
    font = _font()
    for sheet_index, group in enumerate(groups):
        layout = _layout_for_count(len(group), info["width"], info["height"])
        cell_w, cell_h = layout["cell_w"], layout["cell_h"]
        sheet = Image.new(
            "RGB",
            (layout["cols"] * cell_w, layout["rows"] * (cell_h + SHEET_LABEL_HEIGHT)),
            (255, 255, 255),
        )
        draw = ImageDraw.Draw(sheet)
        for local_index, item in enumerate(group):
            row, col = divmod(local_index, layout["cols"])
            x, y = col * cell_w, row * (cell_h + SHEET_LABEL_HEIGHT)
            frame = item["image"]
            if frame.size != (cell_w, cell_h):
                frame = frame.resize((cell_w, cell_h), Image.LANCZOS)
            sheet.paste(frame, (x, y + SHEET_LABEL_HEIGHT))
            label = f"{item['sample_index'] + 1}  {item['start_ms'] / 1000.0:.2f}s"
            draw.text((x + 5, y + 4), label, fill=(20, 20, 20), font=font)
        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=85, optimize=True)
        output.append(buf.getvalue())
        layouts.append({
            "rows": layout["rows"], "cols": layout["cols"], "frames": len(group),
            "sheet": sheet_index + 1, "sheets": len(groups),
        })
    return output, {
        **{k: v for k, v in info.items() if k not in {"durations", "starts", "hashes", "unique_indices"}},
        "sampled_frames": len(frames),
        "layouts": layouts,
    }


def first_frame_jpeg(raw: bytes) -> bytes:
    """动图处理失败时的静态兜底，避免把完整 GIF 原样交给只读首帧的上游。"""
    with Image.open(io.BytesIO(raw)) as im:
        im.seek(0)
        rgba = im.convert("RGBA")
        frame = Image.new("RGB", rgba.size, (255, 255, 255))
        frame.paste(rgba, mask=rgba.split()[-1])
        scale = min(1.0, 1536 / float(max(frame.size)))
        if scale < 1.0:
            frame = frame.resize((max(1, int(frame.width * scale)), max(1, int(frame.height * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        frame.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue()


def jpeg_data_uri(content: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(content).decode("ascii")


def mp4_data_uri(content: bytes) -> str:
    return "data:video/mp4;base64," + base64.b64encode(content).decode("ascii")
