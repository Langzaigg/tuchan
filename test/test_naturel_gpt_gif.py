import base64
import importlib
import io
import math
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw


def load_modules():
    name = "_naturel_gif_fixture"
    package = types.ModuleType(name)
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "ATRI" / "plugins" / "nonebot_plugin_naturel_gpt")]
    config = types.ModuleType(f"{name}.config")
    config.config = types.SimpleNamespace(DEBUG_LEVEL=0)
    logger = types.ModuleType(f"{name}.logger")
    logger.logger = types.SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None, warning=lambda *a, **k: None)
    patcher = patch.dict(sys.modules, {name: package, config.__name__: config, logger.__name__: logger})
    patcher.start()  # 延迟 import 需要在整个测试周期内保留伪包
    processor = importlib.import_module(f"{name}.gif_processor")
    cache = importlib.import_module(f"{name}.image_cache")
    return processor, cache


gp, ic = load_modules()


def load_prompt_module():
    name = ic.__package__
    config_module = sys.modules[f"{name}.config"]
    config_module.get_config = lambda: config_module.config
    config_module.config.get_profile = lambda _: {}
    config_module.config.MULTIMODAL_IMAGE_FRESH_MINUTES = 60
    config_module.config.MULTIMODAL_MAX_IMAGES = 4
    openai_func = types.ModuleType(f"{name}.openai_func")
    openai_func.TextGenerator = types.SimpleNamespace(instance=types.SimpleNamespace())
    openai_func.TRIGGER_MARKER_PREFIX = "[当前触发]"
    persistent = types.ModuleType(f"{name}.persistent_data_manager")
    persistent.ChatMessageData = type("ChatMessageData", (), {})
    persistent.PresetData = object
    characters = types.ModuleType(f"{name}.llm_tool_plugins.anima_characters")
    characters.PERSONA_BLOCK_TITLE = "[人设资料]"
    patcher = patch.dict(sys.modules, {
        openai_func.__name__: openai_func,
        persistent.__name__: persistent,
        characters.__name__: characters,
    })
    patcher.start()
    return importlib.import_module(f"{name}.chat_prompt")


prompt_module = load_prompt_module()


def make_gif(frame_count=12, duration_ms=167, size=(96, 96), duplicate=False):
    frames = []
    for i in range(frame_count):
        im = Image.new("RGB", size, (245, 245, 245))
        draw = ImageDraw.Draw(im)
        position = 2 if duplicate else i
        draw.rectangle((position, 10, position + 12, 30), fill=(200, 40 + (position * 7) % 180, 60))
        draw.text((4, 45), str(position), fill=(0, 0, 0))
        frames.append(im)
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=duration_ms, loop=0)
    return buf.getvalue()


def as_data_uri(raw):
    return "data:image/gif;base64," + base64.b64encode(raw).decode("ascii")


def decoded_video_frames(video):
    import imageio_ffmpeg
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "video.mp4"
        path.write_bytes(video)
        result = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path), "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
    counts = re.findall(r"frame=\s*(\d+)", result.stderr)
    return int(counts[-1]) if counts else 0


class GifProcessorTests(unittest.TestCase):
    def test_short_gif_keeps_all_frames_and_adaptive_sheet(self):
        raw = make_gif()
        self.assertEqual(gp._round_duration_frames(2.0), 4)
        sheets, meta = gp.build_contact_sheets(raw)
        self.assertEqual(len(sheets), 1)
        self.assertEqual(meta["sampled_frames"], 12)
        self.assertEqual((meta["layouts"][0]["cols"], meta["layouts"][0]["rows"]), (4, 3))
        with Image.open(io.BytesIO(sheets[0])) as sheet:
            self.assertEqual(sheet.format, "JPEG")

    def test_long_gif_is_not_capped_at_eight_frames(self):
        raw = make_gif(frame_count=25, duration_ms=492, size=(64, 64))
        info = gp.inspect_gif(raw)
        self.assertEqual(info["duration_ms"], 12250)
        video_indices = gp._sample_indices(info, "video")
        self.assertEqual(len(video_indices), 24)
        sheets, meta = gp.build_contact_sheets(raw)
        self.assertEqual(meta["sampled_frames"], 25)
        self.assertEqual(len(sheets), 1)
        self.assertEqual((meta["layouts"][0]["cols"], meta["layouts"][0]["rows"]), (5, 5))

    def test_sheet_sampling_is_capped_at_25_frames(self):
        raw = make_gif(frame_count=32, duration_ms=80, size=(64, 64))
        _, meta = gp.build_contact_sheets(raw)
        self.assertEqual(meta["frames"], 32)
        self.assertEqual(meta["sampled_frames"], 25)
        self.assertEqual(len(meta["layouts"]), 1)

    def test_short_dense_gif_uses_80ms_base_interval(self):
        raw = make_gif(frame_count=20, duration_ms=25, size=(64, 64))
        _, meta = gp.build_contact_sheets(raw)
        expected = min(meta["unique_frames"], max(1, math.ceil(meta["duration_ms"] / 80)))
        self.assertEqual(meta["sampled_frames"], expected)
        self.assertLess(meta["sampled_frames"], meta["frames"])

    def test_duplicate_animation_falls_back_to_static(self):
        raw = make_gif(frame_count=6, duplicate=True)
        self.assertFalse(gp.inspect_gif(raw)["animated"])

    def test_wide_gif_uses_vertical_strip_without_downscaling(self):
        raw = make_gif(frame_count=4, duration_ms=500, size=(480, 120))
        _, meta = gp.build_contact_sheets(raw)
        layout = meta["layouts"][0]
        self.assertEqual((layout["cols"], layout["rows"]), (1, 4))

    @unittest.skipUnless(os.environ.get("RUN_GIF_FFMPEG_TEST") == "1", "需要显式启用本地 ffmpeg 集成测试")
    def test_real_video_contains_only_m4_sampled_frames(self):
        raw = make_gif(frame_count=25, duration_ms=492, size=(64, 64))
        video, meta = gp.encode_m4_video(raw)
        self.assertEqual(meta["fps"], 2)
        self.assertEqual(meta["sampled_frames"], 24)
        self.assertEqual(decoded_video_frames(video), 24)
        self.assertTrue(video[4:8] == b"ftyp")


class ChatMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ic._gif_source_cache.clear()
        ic._gif_derived_cache.clear()
        ic._video_source_urls.clear()

    async def test_profile_routing_and_notes(self):
        raw = make_gif()
        source = as_data_uri(raw)
        self.assertEqual(ic.resolve_gif_mode({"model": "MiniMax-M4", "protocol": "openai"}), "contact_sheet")
        self.assertEqual(ic.resolve_gif_mode({"model": "MiniMax-M4", "gif_mode": "video"}), "video")
        self.assertEqual(ic.resolve_gif_mode({"model": "deepseek-flash"}), "contact_sheet")
        parts, meta = await ic._resolve_chat_media_one(source, {"model": "MiniMax-M4"})
        self.assertEqual(parts[0]["type"], "image_url")
        self.assertEqual(meta["kind"], "contact_sheet")
        self.assertIn("4列3行", ic.format_gif_note(1, meta))

    async def test_provider_video_rejection_reuses_same_source_for_sheet(self):
        source = as_data_uri(make_gif())
        with patch.object(gp, "encode_m4_video", return_value=(b"fake-mp4", {
            "duration_ms": 2000, "frames": 12, "sampled_frames": 4,
        })):
            parts, meta = await ic._resolve_chat_media_one(source, {"gif_mode": "video"})
        self.assertEqual(parts[0]["type"], "video_url")
        self.assertEqual(parts[0]["video_url"]["fps"], 2)
        messages = [{"role": "user", "content": [{"type": "text", "text": "[图片1]"}, parts[0]]}]
        fallback, changed = await ic.fallback_videos_to_sheets(messages)
        self.assertTrue(changed)
        self.assertEqual(fallback[0]["content"][1]["type"], "image_url")
        self.assertTrue(fallback[0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    async def test_prompt_keeps_number_and_appends_sheet_note(self):
        source = as_data_uri(make_gif())
        item = types.SimpleNamespace(
            role="user", context_only=False, is_impression=False, images=[source],
            timestamp=0, sender="甲",
        )
        normal_messages = [{"role": "user", "content": "[00:00] 甲: [图片1]"}]
        fake_self = types.SimpleNamespace(
            get_active_profile=lambda: "test",
            _is_supported_image_url=lambda url: url.startswith("data:image/"),
            _image_expiry_cutoff=prompt_module.ChatPromptMixin._image_expiry_cutoff,
        )
        table = await prompt_module.ChatPromptMixin._apply_image_policy(
            fake_self, normal_messages, [item], {id(item): 0},
        )
        self.assertEqual(table, {1: source})
        content = normal_messages[0]["content"]
        self.assertIn("[图片1为动图", content[0]["text"])
        self.assertIn("4列3行", content[0]["text"])
        self.assertEqual(content[1]["type"], "image_url")

    async def test_static_gif_stays_normal_image(self):
        raw = make_gif(frame_count=1)
        parts, meta = await ic._resolve_chat_media_one(as_data_uri(raw), {"model": "MiniMax-M4"})
        self.assertEqual(parts[0]["type"], "image_url")
        self.assertTrue(parts[0]["image_url"]["url"].startswith("data:image/gif;base64,"))
        self.assertEqual(meta, {})

    async def test_remote_static_gif_uses_existing_image_cache(self):
        raw = make_gif(frame_count=1)
        url = "https://example.test/static.gif"
        with patch.object(ic, "_download_raw_image", return_value=(raw, "image/gif")) as download:
            first, _ = await ic._resolve_chat_media_one(url, {})
            second, _ = await ic._resolve_chat_media_one(url, {})
        self.assertEqual(download.call_count, 1)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
