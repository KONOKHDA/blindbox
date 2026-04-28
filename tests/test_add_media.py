from __future__ import annotations

import asyncio
import importlib.util
import io
import sys
import types
import uuid
from pathlib import Path

import pytest
from PIL import Image as PILImage


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_MAIN = PLUGIN_ROOT / "main.py"


def _install_stub_modules(data_dir: Path) -> None:
    for name in (
        "quart",
        "astrbot",
        "astrbot.api",
        "astrbot.api.event",
        "astrbot.api.message_components",
        "astrbot.api.star",
    ):
        sys.modules.pop(name, None)

    quart_module = types.ModuleType("quart")
    quart_module.Response = type("Response", (), {})
    quart_module.jsonify = lambda *args, **kwargs: None
    quart_module.request = object()
    quart_module.send_file = lambda *args, **kwargs: None
    sys.modules["quart"] = quart_module

    astrbot_module = types.ModuleType("astrbot")
    api_module = types.ModuleType("astrbot.api")
    event_module = types.ModuleType("astrbot.api.event")
    message_components_module = types.ModuleType("astrbot.api.message_components")
    star_module = types.ModuleType("astrbot.api.star")

    class _Logger:
        def warning(self, *_args, **_kwargs) -> None:
            return None

        def debug(self, *_args, **_kwargs) -> None:
            return None

    class _Filter:
        class EventMessageType:
            ALL = "ALL"

        @staticmethod
        def event_message_type(_message_type):
            def _decorator(func):
                return func

            return _decorator

    class _Image:
        def __init__(self, **kwargs) -> None:
            self.raw_data = kwargs.pop("raw_data", {})
            for key, value in kwargs.items():
                setattr(self, key, value)

    class _Context:
        def get_config(self) -> dict[str, object]:
            return {}

    class _Star:
        def __init__(self, context) -> None:
            self.context = context

    class _StarTools:
        @staticmethod
        def get_data_dir() -> str:
            return str(data_dir)

    def _register(*_args, **_kwargs):
        def _decorator(cls):
            return cls

        return _decorator

    api_module.AstrBotConfig = dict
    api_module.logger = _Logger()
    event_module.AstrMessageEvent = object
    event_module.filter = _Filter()
    message_components_module.Image = _Image
    star_module.Context = _Context
    star_module.Star = _Star
    star_module.StarTools = _StarTools
    star_module.register = _register

    astrbot_module.api = api_module
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = api_module
    sys.modules["astrbot.api.event"] = event_module
    sys.modules["astrbot.api.message_components"] = message_components_module
    sys.modules["astrbot.api.star"] = star_module


def _load_plugin_module(data_dir: Path):
    _install_stub_modules(data_dir)
    module_name = f"astrbot_plugin_gacha_main_test_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, PLUGIN_MAIN)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 gacha 插件模块")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class _DummyMessage:
    def __init__(self, components: list[object] | None = None, message_id: str = "current-msg"):
        self.message = components or []
        self.message_id = message_id
        self.session_id = "session-1"
        self.raw_message = None


class _DummyBotAPI:
    async def call_action(self, *_args, **_kwargs):
        raise AssertionError("测试不应调用真实 OneBot API")


class _DummyBot:
    def __init__(self) -> None:
        self.api = _DummyBotAPI()


class _DummyEvent:
    def __init__(
        self,
        *,
        message_components: list[object] | None = None,
        message_str: str = "添加猫猫",
        sender_id: str = "10001",
    ) -> None:
        self.message_obj = _DummyMessage(message_components)
        self.message_str = message_str
        self.session_id = "session-1"
        self.bot = _DummyBot()
        self._sender_id = sender_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return "99999"

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_group_id(self) -> str:
        return "123456"


def _build_plugin(
    tmp_path: Path,
    *,
    max_image_size_mb: float = 1.0,
    max_gif_size_mb: float = 10.0,
    max_video_size_mb: float = 10.0,
):
    module = _load_plugin_module(tmp_path / "plugin-data")
    plugin = module.GachaGalleryPlugin(
        module.Context(),
        config={
            "max_image_size_mb": max_image_size_mb,
            "max_gif_size_mb": max_gif_size_mb,
            "max_video_size_mb": max_video_size_mb,
        },
    )
    return module, plugin


def _png_bytes(size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (220, 80, 80)) -> bytes:
    image = PILImage.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _gif_bytes(size: tuple[int, int] = (32, 32)) -> bytes:
    first = PILImage.new("P", size, 0)
    second = PILImage.new("P", size, 1)
    buffer = io.BytesIO()
    first.save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=[second],
        duration=80,
        loop=0,
    )
    return buffer.getvalue()


def _noisy_png_bytes(size: tuple[int, int] = (512, 512)) -> bytes:
    image = PILImage.effect_noise(size, 100).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", compress_level=0)
    return buffer.getvalue()


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "raw_message",
    [
        {"message": [{"type": "text", "data": {"text": "hello"}}]},
        {
            "message": [
                {"type": "image", "data": {"url": "https://example.com/cat.png"}},
                {"type": "text", "data": {"text": "caption"}},
            ]
        },
        {"message": [{"type": "file", "data": {"name": "doc.txt"}}]},
        {"message": [{"type": "forward", "data": {"id": "forward-1"}}]},
        {"message": [{"type": "reply", "data": {"id": "msg-1"}}]},
    ],
)
def test_classify_add_target_message_rejects_non_media_messages(tmp_path: Path, raw_message: dict[str, object]) -> None:
    _module, plugin = _build_plugin(tmp_path)
    assert plugin._classify_add_target_message(raw_message) == "unsupported"


@pytest.mark.parametrize(
    ("source", "expected_kind"),
    [
        ("https://example.com/cat.png", "image"),
        ("https://example.com/cat.gif", "gif"),
    ],
)
def test_extract_current_media_source_accepts_direct_image_and_gif(
    tmp_path: Path,
    source: str,
    expected_kind: str,
) -> None:
    module, plugin = _build_plugin(tmp_path)
    image_component = module.Image(url=source, raw_data={"type": "image", "url": source})
    event = _DummyEvent(message_components=[image_component])

    assert plugin._extract_current_media_source(event) == (
        source,
        "current-msg",
        expected_kind,
    )


def test_extract_current_media_source_rejects_direct_voice_and_video(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    class VoiceComponent:
        def __init__(self) -> None:
            self.raw_data = {"type": "record", "file": "voice.amr"}
            self.file = "voice.amr"

    class VideoComponent:
        def __init__(self) -> None:
            self.raw_data = {"type": "video", "file": "video.mp4"}
            self.file = "video.mp4"

    event = _DummyEvent(message_components=[VoiceComponent(), VideoComponent()])
    assert plugin._extract_current_media_source(event) is None


def test_extract_media_sources_from_raw_message_prefers_direct_voice_url(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    raw_message = {
        "message": [
            {
                "type": "record",
                "data": {
                    "file": "voice-token",
                    "url": "https://example.com/voice.amr",
                },
            }
        ]
    }

    assert plugin._extract_media_sources_from_raw_message(raw_message) == [
        ("voice", "https://example.com/voice.amr")
    ]


@pytest.mark.parametrize(
    ("message_text", "expected_gallery"),
    [
        ("来只猫猫", "猫猫"),
        ("来个猫猫", "猫猫"),
        ("来头猫猫", "猫猫"),
        ("来张猫猫", "猫猫"),
        ("来发猫猫", "猫猫"),
    ],
)
def test_extract_draw_gallery_name_accepts_common_quantifiers(
    tmp_path: Path,
    message_text: str,
    expected_gallery: str,
) -> None:
    _module, plugin = _build_plugin(tmp_path)
    assert plugin._extract_draw_gallery_name(message_text) == expected_gallery


def test_extract_draw_gallery_name_rejects_non_draw_command(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    assert plugin._extract_draw_gallery_name("抽猫猫") is None


def test_download_media_via_onebot_prefers_direct_voice_url_from_response(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    event = _DummyEvent()

    class VoiceBotAPI:
        async def call_action(self, action: str, **kwargs):  # noqa: ANN003
            assert action == "get_record"
            assert kwargs
            return {
                "data": {
                    "file": "voice-token",
                    "url": "https://example.com/voice.amr",
                }
            }

    event.bot.api = VoiceBotAPI()

    async def _download_binary_payload(source: str) -> tuple[bytes, str]:
        assert source == "https://example.com/voice.amr"
        return b"\x00voice", "audio/amr"

    plugin._download_binary_payload = _download_binary_payload

    assert _run(plugin._download_media_via_onebot(event, "voice-token", "voice")) == (
        b"\x00voice",
        "audio/amr",
    )


def test_handle_delete_allows_record_owner(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    gallery_dir = plugin.galleries_dir / "猫猫"
    gallery_dir.mkdir(parents=True, exist_ok=True)
    media_path = gallery_dir / "cat.png"
    media_path.write_bytes(b"cat-image")

    store = plugin._default_store()
    store["images"]["record-1"] = {
        "image_id": "record-1",
        "gallery": "猫猫",
        "filename": "cat.png",
        "added_by_id": "10001",
    }
    store["galleries"]["猫猫"] = ["record-1"]
    store["sent_messages"]["reply-1"] = {"image_id": "record-1"}
    plugin._save_store_unlocked(store)

    event = _DummyEvent(sender_id="10001")
    plugin._extract_reply_message_id = lambda _event: "reply-1"
    plugin._is_admin = lambda _event: False

    assert _run(plugin._handle_delete(event)) == "成功删除"
    assert plugin._load_store_unlocked()["images"] == {}
    assert not media_path.exists()


def test_handle_delete_rejects_non_admin_non_owner(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    gallery_dir = plugin.galleries_dir / "猫猫"
    gallery_dir.mkdir(parents=True, exist_ok=True)
    media_path = gallery_dir / "cat.png"
    media_path.write_bytes(b"cat-image")

    store = plugin._default_store()
    store["images"]["record-1"] = {
        "image_id": "record-1",
        "gallery": "猫猫",
        "filename": "cat.png",
        "added_by_id": "10001",
    }
    store["galleries"]["猫猫"] = ["record-1"]
    store["sent_messages"]["reply-1"] = {"image_id": "record-1"}
    plugin._save_store_unlocked(store)

    event = _DummyEvent(sender_id="10002")
    plugin._extract_reply_message_id = lambda _event: "reply-1"
    plugin._is_admin = lambda _event: False

    assert _run(plugin._handle_delete(event)) == "只有管理员或素材添加者才能删除图库素材。"
    assert "record-1" in plugin._load_store_unlocked()["images"]
    assert media_path.exists()


def test_handle_add_rejects_reply_message_with_text_and_image(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    event = _DummyEvent()

    async def _fetch_raw_message_by_id(_event, _message_id):
        return {
            "message": [
                {"type": "image", "data": {"url": "https://example.com/cat.png"}},
                {"type": "text", "data": {"text": "caption"}},
            ]
        }

    plugin._extract_reply_message_id = lambda _event: "reply-1"
    plugin._fetch_raw_message_by_id = _fetch_raw_message_by_id
    plugin._extract_current_media_source = lambda _event: None

    result = _run(plugin._handle_add(event, "猫猫"))
    assert (
        result
        == "请引用一条图片、GIF、语音或视频消息后发送“添加xx”，或直接携带图片/GIF 发送“添加xx”。"
    )


def test_handle_add_rejects_reply_message_with_text_only_using_basic_prompt(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    event = _DummyEvent()

    async def _fetch_raw_message_by_id(_event, _message_id):
        return {
            "message": [
                {"type": "text", "data": {"text": "hello"}},
            ]
        }

    plugin._extract_reply_message_id = lambda _event: "reply-1"
    plugin._fetch_raw_message_by_id = _fetch_raw_message_by_id
    plugin._extract_current_media_source = lambda _event: None

    result = _run(plugin._handle_add(event, "猫猫"))
    assert (
        result
        == "请引用一条图片、GIF、语音或视频消息后发送“添加xx”，或直接携带图片/GIF 发送“添加xx”。"
    )


def test_cleanup_store_unlocked_removes_legacy_chat_render_records(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    legacy_dir = plugin.galleries_dir / "旧图库"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = legacy_dir / "legacy.png"
    legacy_path.write_bytes(b"legacy-image")

    store = plugin._default_store()
    store["images"]["legacy-id"] = {
        "image_id": "legacy-id",
        "gallery": "旧图库",
        "filename": "legacy.png",
        "record_type": "chat_render",
        "added_at": "2026-04-21T12:00:00+08:00",
    }
    store["galleries"]["旧图库"] = ["legacy-id"]
    store["sent_messages"]["message-1"] = {
        "image_id": "legacy-id",
        "sent_at": "2026-04-21T12:00:00+08:00",
    }

    changed = plugin._cleanup_store_unlocked(store)

    assert changed is True
    assert store["images"] == {}
    assert store["galleries"] == {}
    assert store["sent_messages"] == {}
    assert not legacy_path.exists()


def test_store_webui_upload_saves_webui_metadata(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    result = _run(
        plugin._store_webui_upload(
            "管理台图库",
            "cat.png",
            _png_bytes(),
            "image/png",
        )
    )

    assert result["status"] == "stored"
    store = plugin._load_store_unlocked()
    record = store["images"][result["record_id"]]
    assert record["gallery"] == "管理台图库"
    assert record["added_by_id"] == "webui"
    assert record["platform"] == "webui"
    assert record["session_id"] == "webui"
    assert record["source_message_id"] == ""


def test_store_webui_upload_reports_duplicate_without_second_record(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    content = _png_bytes()

    first = _run(plugin._store_webui_upload("猫猫", "cat.png", content, "image/png"))
    second = _run(plugin._store_webui_upload("猫猫", "cat.png", content, "image/png"))

    assert first["status"] == "stored"
    assert second["status"] == "duplicate"
    assert len(plugin._load_store_unlocked()["images"]) == 1


def test_store_webui_upload_rejects_unsupported_file_type(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    with pytest.raises(ValueError, match="只支持上传图片、GIF、语音或视频文件。"):
        _run(plugin._store_webui_upload("测试图库", "note.txt", b"hello", "text/plain"))


def test_handle_add_media_source_stores_image_and_rejects_duplicate(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    event = _DummyEvent()
    image_bytes = _png_bytes()

    async def _download_media_bytes(_event, _source, _kind):
        return image_bytes, "image/png"

    plugin._download_media_bytes = _download_media_bytes

    first = _run(
        plugin._handle_add_media_source(
            event,
            "猫猫",
            ("https://example.com/cat.png", "reply-msg-1", "image"),
        )
    )
    second = _run(
        plugin._handle_add_media_source(
            event,
            "猫猫",
            ("https://example.com/cat.png", "reply-msg-1", "image"),
        )
    )

    store = plugin._load_store_unlocked()
    record = next(iter(store["images"].values()))
    assert first == "成功添加"
    assert "这条素材已经在" in second
    assert record["record_type"] == "image"
    assert record["compressed"] is False


def test_handle_add_media_source_compresses_large_image(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path, max_image_size_mb=0.1)
    event = _DummyEvent()
    image_bytes = _noisy_png_bytes()

    async def _download_media_bytes(_event, _source, _kind):
        return image_bytes, "image/png"

    plugin._download_media_bytes = _download_media_bytes
    result = _run(
        plugin._handle_add_media_source(
            event,
            "风景",
            ("https://example.com/large.png", "reply-msg-2", "image"),
        )
    )

    store = plugin._load_store_unlocked()
    record = next(iter(store["images"].values()))
    assert result == "成功添加"
    assert record["record_type"] == "image"
    assert record["compressed"] is True
    assert record["stored_size"] < record["original_size"]
    assert record["filename"].endswith(".jpg")


def test_prepare_media_for_storage_preserves_gif_record_type(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)
    content = _gif_bytes()

    stored_bytes, extension, info = plugin._prepare_media_for_storage(
        content,
        "https://example.com/cat.gif",
        "gif",
        plugin._image_size_limit_bytes(),
        "image/gif",
    )

    assert stored_bytes == content
    assert extension == ".gif"
    assert info["record_type"] == "gif"
    assert info["compressed"] is False
    assert info["width"] > 0
    assert info["height"] > 0
    assert plugin._gif_size_limit_bytes() >= len(content)


def test_prepare_media_for_storage_rejects_large_gif(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path, max_gif_size_mb=0.5)
    plugin._validate_image_bytes = lambda *_args, **_kwargs: {  # noqa: ARG005
        "format": "GIF",
        "width": 10,
        "height": 10,
    }

    expected_message = f"GIF 不能超过 {plugin._format_size(plugin._gif_size_limit_bytes())}。"
    with pytest.raises(ValueError, match=expected_message):
        plugin._prepare_media_for_storage(
            b"x" * (plugin._gif_size_limit_bytes() + 1),
            "https://example.com/cat.gif",
            "gif",
            plugin._image_size_limit_bytes(),
            "image/gif",
        )


def test_prepare_media_for_storage_rejects_invalid_voice_payload(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    with pytest.raises(ValueError, match="素材下载结果不是有效语音数据"):
        plugin._prepare_media_for_storage(
            b"<html>bad gateway</html>",
            "https://example.com/voice.amr",
            "voice",
            plugin._image_size_limit_bytes(),
            "text/html",
        )


def test_prepare_media_for_storage_rejects_invalid_video_payload(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path)

    with pytest.raises(ValueError, match="素材下载结果不是有效视频数据"):
        plugin._prepare_media_for_storage(
            b'{"error":"bad gateway"}',
            "https://example.com/video.mp4",
            "video",
            plugin._image_size_limit_bytes(),
            "application/json",
        )


def test_prepare_media_for_storage_compresses_oversized_video(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path, max_video_size_mb=0.1)
    compressed_bytes = b"\x00" * 128

    def _compress_video_to_limit(content: bytes, source: str, limit_bytes: int) -> bytes:
        assert content.startswith(b"\x00")
        assert source.endswith(".mp4")
        assert limit_bytes == plugin._video_size_limit_bytes()
        return compressed_bytes

    plugin._compress_video_to_limit = _compress_video_to_limit

    stored_bytes, extension, info = plugin._prepare_media_for_storage(
        b"\x00" * 200000,
        "https://example.com/video.mp4",
        "video",
        plugin._image_size_limit_bytes(),
        "video/mp4",
    )

    assert stored_bytes == compressed_bytes
    assert extension == ".mp4"
    assert info["record_type"] == "video"
    assert info["compressed"] is True


def test_prepare_media_for_storage_rejects_oversized_video_without_ffmpeg(tmp_path: Path) -> None:
    _module, plugin = _build_plugin(tmp_path, max_video_size_mb=0.1)

    def _compress_video_to_limit(_content: bytes, _source: str, _limit_bytes: int) -> bytes:
        raise ValueError("当前环境未安装 ffmpeg，无法压缩超限视频。")

    plugin._compress_video_to_limit = _compress_video_to_limit

    with pytest.raises(ValueError, match="当前环境未安装 ffmpeg，无法压缩超限视频。"):
        plugin._prepare_media_for_storage(
            b"\x00" * 200000,
            "https://example.com/video.mp4",
            "video",
            plugin._image_size_limit_bytes(),
            "video/mp4",
        )


def test_compress_video_to_limit_requires_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module, plugin = _build_plugin(tmp_path)

    monkeypatch.setattr(module.shutil, "which", lambda _name: None)

    with pytest.raises(ValueError, match="当前环境未安装 ffmpeg，无法压缩超限视频。"):
        plugin._compress_video_to_limit(b"\x00" * 1024, "https://example.com/video.mp4", 512)


def test_compress_video_to_limit_uses_profile_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, plugin = _build_plugin(tmp_path)
    commands: list[list[str]] = []

    def _fake_run(command: list[str], check: bool, stdout, stderr) -> None:  # noqa: ANN001
        assert check is True
        commands.append(command)
        output_path = Path(command[-1])
        if len(commands) == 1:
            output_path.write_bytes(b"\x00" * 600)
            return None
        output_path.write_bytes(b"\x00" * 400)
        return None

    monkeypatch.setattr(module.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(module.subprocess, "run", _fake_run)

    result = plugin._compress_video_to_limit(
        b"\x00" * 2048,
        "https://example.com/video.mov",
        512,
    )

    assert len(result) == 400
    assert len(commands) == 2
    assert "-vf" not in commands[0]
    assert "scale=w=1280:h=1280:force_original_aspect_ratio=decrease" in commands[1]
