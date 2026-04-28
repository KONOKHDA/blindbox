from __future__ import annotations

import asyncio
import importlib.util
import io
import sys
import types
import uuid
from pathlib import Path

from PIL import Image as PILImage


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_MAIN = PLUGIN_ROOT / "main.py"
PLUGIN_WEBUI = PLUGIN_ROOT / "webui.py"


class _RequestStub:
    def __init__(self) -> None:
        self.args: dict[str, str] = {}
        self._json: dict[str, str] | None = None
        self._multipart: _FakeReader | None = None

    async def get_json(self, silent: bool = True):  # noqa: ARG002
        return self._json

    async def multipart(self):
        return self._multipart


class _FakeField:
    def __init__(
        self,
        name: str,
        *,
        text: str = "",
        filename: str = "",
        content: bytes = b"",
        content_type: str = "",
    ) -> None:
        self.name = name
        self.filename = filename
        self._text = text
        self._content = content
        self.headers = {"Content-Type": content_type}

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._content


class _FakeReader:
    def __init__(self, fields: list[_FakeField]) -> None:
        self._fields = fields
        self._index = 0

    async def next(self) -> _FakeField | None:
        if self._index >= len(self._fields):
            return None
        field = self._fields[self._index]
        self._index += 1
        return field


def _install_stub_modules(data_dir: Path) -> _RequestStub:
    for name in (
        "quart",
        "astrbot",
        "astrbot.api",
        "astrbot.api.event",
        "astrbot.api.message_components",
        "astrbot.api.star",
    ):
        sys.modules.pop(name, None)

    request_stub = _RequestStub()
    quart_module = types.ModuleType("quart")

    class _Response:
        def __init__(self, body=None, status: int = 200, mimetype: str | None = None):
            self.body = body
            self.status = status
            self.mimetype = mimetype

    async def _send_file(path, mimetype=None, conditional=False):  # noqa: ANN001
        return {
            "path": str(path),
            "mimetype": mimetype,
            "conditional": conditional,
        }

    quart_module.Response = _Response
    quart_module.jsonify = lambda payload: payload
    quart_module.request = request_stub
    quart_module.send_file = _send_file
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

    return request_stub


def _load_module(module_path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _build_plugin_and_webui(tmp_path: Path):
    request_stub = _install_stub_modules(tmp_path / "plugin-data")
    main_module = _load_module(PLUGIN_MAIN, f"astrbot_plugin_gacha_main_webui_test_{uuid.uuid4().hex}")
    webui_module = _load_module(PLUGIN_WEBUI, f"astrbot_plugin_gacha_webui_test_{uuid.uuid4().hex}")
    plugin = main_module.GachaGalleryPlugin(
        main_module.Context(),
        config={
            "max_image_size_mb": 1.0,
            "max_gif_size_mb": 10.0,
            "max_video_size_mb": 10.0,
        },
    )
    return main_module, webui_module, plugin, request_stub


def _png_bytes() -> bytes:
    image = PILImage.new("RGB", (48, 48), (120, 90, 180))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _run(coro):
    return asyncio.run(coro)


def test_webui_get_raw_records_supports_dict_store(tmp_path: Path) -> None:
    _main_module, webui_module, _plugin, _request_stub = _build_plugin_and_webui(tmp_path)
    store = {
        "images": {
            "record-1": {
                "image_id": "record-1",
                "gallery": "猫猫",
                "filename": "cat.png",
                "record_type": "image",
                "added_at": "2026-04-21T12:00:00+08:00",
                "added_by_id": "webui",
            }
        },
        "galleries": {"猫猫": ["record-1"]},
        "sent_messages": {},
    }

    items = webui_module._get_raw_records(store)

    assert len(items) == 1
    assert items[0]["record_id"] == "record-1"
    assert items[0]["gallery"] == "猫猫"
    assert items[0]["type"] == "image"


def test_webui_delete_record_handles_dict_store(tmp_path: Path) -> None:
    _main_module, webui_module, plugin, request_stub = _build_plugin_and_webui(tmp_path)
    result = _run(plugin._store_webui_upload("猫猫", "cat.png", _png_bytes(), "image/png"))
    record_id = result["record_id"]
    stored_record = plugin._load_store_unlocked()["images"][record_id]
    stored_path = plugin._media_path_from_record(stored_record)

    request_stub._json = {"id": record_id}
    response = _run(webui_module._delete_record(plugin))

    assert response["status"] == "ok"
    assert response["data"]["id"] == record_id
    assert plugin._load_store_unlocked()["images"] == {}
    assert not stored_path.exists()


def test_webui_upload_records_returns_per_file_results(tmp_path: Path) -> None:
    _main_module, webui_module, plugin, request_stub = _build_plugin_and_webui(tmp_path)
    request_stub._multipart = _FakeReader(
        [
            _FakeField("gallery", text="管理台图库"),
            _FakeField(
                "files",
                filename="cat.png",
                content=_png_bytes(),
                content_type="image/png",
            ),
            _FakeField(
                "files",
                filename="note.txt",
                content=b"hello",
                content_type="text/plain",
            ),
        ]
    )

    response = _run(webui_module._upload_records(plugin))

    assert response["status"] == "ok"
    assert response["data"]["summary"]["success"] == 1
    assert response["data"]["summary"]["error"] == 1
    assert len(response["data"]["items"]) == 2
    assert len(plugin._load_store_unlocked()["images"]) == 1


def test_register_gacha_webui_uses_plugin_name_prefix(tmp_path: Path) -> None:
    _main_module, webui_module, plugin, _request_stub = _build_plugin_and_webui(tmp_path)
    registered: list[tuple[str, tuple[str, ...], str]] = []

    def _register(route, _handler, methods=None, desc=""):  # noqa: ANN001
        registered.append((route, tuple(methods or ()), desc))

    plugin.context.register_web_api = _register

    _run(webui_module.register_gacha_webui(plugin))

    routes = {item[0] for item in registered}
    assert "/astrbot_plugin_gacha/webui" in routes
    assert "/astrbot_plugin_gacha/webui/overview" in routes
    assert "/astrbot_plugin_gacha/ui" in routes


def test_webui_normalizes_legacy_voice_record_type_aliases(tmp_path: Path) -> None:
    _main_module, webui_module, _plugin, _request_stub = _build_plugin_and_webui(tmp_path)

    assert webui_module._raw_record_type({"record_type": "record", "filename": "clip.amr"}) == "voice"
    assert webui_module._raw_record_type({"type": "audio", "filename": "clip.mp3"}) == "voice"
    assert webui_module._raw_record_type({"record_type": "chat_render", "filename": "clip.png"}) == "image"


def test_webui_preview_type_distinguishes_playable_and_download_only_voice(tmp_path: Path) -> None:
    _main_module, webui_module, _plugin, _request_stub = _build_plugin_and_webui(tmp_path)

    assert webui_module._preview_type("voice", "clip.mp3") == "audio"
    assert webui_module._preview_type("voice", "clip.wav") == "audio"
    assert webui_module._preview_type("voice", "clip.amr") == "file"
    assert webui_module._preview_type("voice", "clip.silk") == "file"


def test_webui_serve_media_uses_voice_extension_mimetype_and_download_only_preview(tmp_path: Path) -> None:
    _main_module, webui_module, plugin, request_stub = _build_plugin_and_webui(tmp_path)
    result = _run(
        plugin._store_webui_upload(
            "语音库",
            "clip.amr",
            b"#!AMR\nvoice-payload",
            "audio/amr",
        )
    )
    record_id = result["record_id"]
    store = plugin._load_store_unlocked()
    record = store["images"][record_id]
    record["record_type"] = "record"
    plugin._save_store_unlocked(store)

    serialized = _run(webui_module._serialize_record(plugin, record_id, record))

    assert serialized["type"] == "voice"
    assert serialized["type_label"] == "语音"
    assert serialized["preview_type"] == "file"

    request_stub.args = {"id": record_id}
    response = _run(webui_module._serve_media(plugin))

    assert response["mimetype"] == "audio/amr"
