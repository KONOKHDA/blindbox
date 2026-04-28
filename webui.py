from __future__ import annotations

import json
import logging
import mimetypes
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from quart import Response, jsonify, request, send_file

logger = logging.getLogger("astrbot")

PLUGIN_DIR = Path(__file__).parent
WEBUI_INDEX = PLUGIN_DIR / "webui" / "index.html"


class _NullAsyncContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


async def register_gacha_webui(plugin: Any) -> None:
    if getattr(plugin, "_gacha_webui_registered", False):
        return

    register = getattr(plugin.context, "register_web_api", None)
    if not callable(register):
        logger.warning("[gacha] 当前 AstrBot 版本不支持插件 Web API")
        return

    async def serve_index():
        return await _serve_index()

    async def serve_overview():
        return await _serve_overview(plugin)

    async def serve_galleries():
        return await _serve_galleries(plugin)

    async def serve_records():
        return await _serve_records(plugin)

    async def serve_media():
        return await _serve_media(plugin)

    async def delete_record():
        return await _delete_record(plugin)

    async def upload_records():
        return await _upload_records(plugin)

    plugin_name = _normalize_str(getattr(plugin, "name", None)) or "astrbot_plugin_gacha"
    for prefix in (
        f"/{plugin_name}/ui",
        f"/{plugin_name}/webui",
    ):
        _safe_register(register, prefix, serve_index, ["GET"], "gacha webui")
        _safe_register(register, f"{prefix}/overview", serve_overview, ["GET"], "gacha overview")
        _safe_register(register, f"{prefix}/galleries", serve_galleries, ["GET"], "gacha galleries")
        _safe_register(register, f"{prefix}/records", serve_records, ["GET"], "gacha records")
        _safe_register(register, f"{prefix}/media", serve_media, ["GET"], "gacha media")
        _safe_register(register, f"{prefix}/delete", delete_record, ["POST"], "gacha delete")
        _safe_register(register, f"{prefix}/upload", upload_records, ["POST"], "gacha upload")
    setattr(plugin, "_gacha_webui_registered", True)


def _safe_register(register: Any, route: str, handler: Any, methods: list[str], desc: str) -> None:
    try:
        register(route, handler, methods=methods, desc=desc)
    except TypeError:
        register(route, handler, methods, desc)


async def _serve_index() -> Response:
    if not WEBUI_INDEX.exists():
        return Response("Gacha WebUI not found.", status=404, mimetype="text/plain")
    return Response(WEBUI_INDEX.read_text(encoding="utf-8"), mimetype="text/html")


async def _serve_overview(plugin: Any):
    store = await _load_clean_store(plugin)
    raw_records = _get_raw_records(store)
    gallery_names = sorted({item["gallery"] for item in raw_records if item["gallery"]})
    type_counts: dict[str, int] = {}
    last_added_at = ""

    for item in raw_records:
        record_type = item["type"]
        type_counts[record_type] = type_counts.get(record_type, 0) + 1
        if item["added_at_sort"] > last_added_at:
            last_added_at = item["added_at_sort"]

    return jsonify(
        {
            "status": "ok",
            "data": {
                "total_records": len(raw_records),
                "total_galleries": len(gallery_names),
                "type_counts": type_counts,
                "last_added_at": _display_datetime(last_added_at),
            },
        }
    )


async def _serve_galleries(plugin: Any):
    store = await _load_clean_store(plugin)
    raw_records = _get_raw_records(store)
    gallery_map: dict[str, dict[str, Any]] = {}

    for item in raw_records:
        gallery = item["gallery"] or "未命名图库"
        current = gallery_map.setdefault(
            gallery,
            {
                "gallery": gallery,
                "count": 0,
                "type_counts": {},
                "latest_at_sort": "",
                "latest_at": "",
            },
        )
        current["count"] += 1
        record_type = item["type"]
        current["type_counts"][record_type] = current["type_counts"].get(record_type, 0) + 1
        if item["added_at_sort"] > current["latest_at_sort"]:
            current["latest_at_sort"] = item["added_at_sort"]
            current["latest_at"] = item["added_at"]

    items = sorted(
        gallery_map.values(),
        key=lambda item: (-item["count"], item["gallery"].lower()),
    )
    for item in items:
        item.pop("latest_at_sort", None)
    return jsonify({"status": "ok", "data": {"items": items}})


async def _serve_records(plugin: Any):
    store = await _load_clean_store(plugin)
    raw_records = _get_raw_records(store)

    gallery = (request.args.get("gallery") or "").strip()
    keyword = (request.args.get("keyword") or "").strip().lower()
    record_type = (request.args.get("record_type") or "").strip().lower()
    page = _parse_positive_int(request.args.get("page"), 1)
    page_size = _parse_positive_int(request.args.get("page_size"), 24)
    page_size = min(page_size, 100)

    filtered: list[dict[str, Any]] = []
    for item in raw_records:
        if gallery and item["gallery"] != gallery:
            continue
        if record_type and record_type != "all" and item["type"] != record_type:
            continue
        if keyword and keyword not in _record_keyword_blob(item):
            continue
        filtered.append(item)

    filtered.sort(key=lambda item: item["added_at_sort"], reverse=True)
    total = len(filtered)
    start = (page - 1) * page_size
    end = start + page_size
    page_items = filtered[start:end]
    items = [
        await _serialize_record(plugin, item["record_id"], item["record"])
        for item in page_items
    ]

    return jsonify(
        {
            "status": "ok",
            "data": {
                "items": items,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": max((total + page_size - 1) // page_size, 1),
                },
            },
        }
    )


async def _serve_media(plugin: Any):
    record_id = (request.args.get("id") or "").strip()
    if not record_id:
        return jsonify({"status": "error", "message": "缺少记录 ID"}), 400

    record = await _find_record(plugin, record_id)
    if record is None:
        return jsonify({"status": "error", "message": "记录不存在"}), 404

    media_path = _resolve_media_path(plugin, record)
    if media_path is None or not media_path.exists():
        return jsonify({"status": "error", "message": "素材文件不存在"}), 404

    mimetype = _guess_mimetype(media_path, _raw_record_type(record))
    return await send_file(media_path, mimetype=mimetype, conditional=True)


async def _delete_record(plugin: Any):
    payload = await request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "message": "请求格式错误"}), 400

    record_id = str(payload.get("id", "")).strip()
    if not record_id:
        return jsonify({"status": "error", "message": "缺少记录 ID"}), 400

    deleted_record: dict[str, Any] | None = None
    deleted_path: Path | None = None
    async with _plugin_lock(plugin):
        store = _load_store_unlocked(plugin)
        changed = _cleanup_store_unlocked(plugin, store)
        images = store.get("images")
        if not isinstance(images, dict):
            return jsonify({"status": "error", "message": "图库索引无效"}), 500

        deleted_record = images.pop(record_id, None)
        if not isinstance(deleted_record, dict):
            if changed:
                _save_store_unlocked(plugin, store)
            return jsonify({"status": "error", "message": "记录不存在"}), 404

        deleted_path = _resolve_media_path(plugin, deleted_record)
        gallery_name = _record_gallery(deleted_record)
        gallery_ids = [
            image_id
            for image_id in store.get("galleries", {}).get(gallery_name, [])
            if image_id != record_id and image_id in images
        ]
        if gallery_ids:
            store["galleries"][gallery_name] = gallery_ids
        else:
            store.get("galleries", {}).pop(gallery_name, None)

        sent_messages = store.get("sent_messages")
        if isinstance(sent_messages, dict):
            store["sent_messages"] = {
                message_id: item
                for message_id, item in sent_messages.items()
                if not (
                    isinstance(item, Mapping)
                    and _normalize_str(item.get("image_id")) == record_id
                )
            }

        _save_store_unlocked(plugin, store)

    if deleted_path and deleted_path.exists():
        try:
            deleted_path.unlink()
        except OSError as exc:
            logger.warning(f"[gacha] WebUI 删除素材文件失败: {exc}")
        else:
            _remove_empty_parent_dir(deleted_path.parent)

    return jsonify(
        {
            "status": "ok",
            "data": {
                "id": record_id,
                "gallery": _record_gallery(deleted_record),
            },
        }
    )


async def _upload_records(plugin: Any):
    upload_handler = getattr(plugin, "_store_webui_upload", None)
    if not callable(upload_handler):
        return jsonify({"status": "error", "message": "当前插件不支持 WebUI 上传。"}), 500

    reader = await request.multipart()
    gallery_name = ""
    uploads: list[dict[str, Any]] = []

    while True:
        field = await reader.next()
        if field is None:
            break

        if field.name == "gallery":
            gallery_name = (await field.text()).strip()
            continue

        if field.name != "files":
            continue

        uploads.append(
            {
                "filename": _normalize_str(getattr(field, "filename", "")),
                "content_type": _normalize_str(field.headers.get("Content-Type")),
                "content": await field.read(),
            }
        )

    sanitized_gallery_name = _sanitize_gallery_name(plugin, gallery_name)
    if not sanitized_gallery_name:
        return jsonify({"status": "error", "message": "请选择或填写图库名。"}), 400
    if not uploads:
        return jsonify({"status": "error", "message": "请至少上传一个文件。"}), 400

    items: list[dict[str, Any]] = []
    success_count = 0
    duplicate_count = 0
    error_count = 0
    resolved_gallery_name = sanitized_gallery_name

    for upload in uploads:
        filename = upload["filename"] or "未命名文件"
        if not upload["filename"]:
            error_count += 1
            items.append(
                {
                    "filename": filename,
                    "status": "error",
                    "message": "上传文件缺少文件名。",
                }
            )
            continue
        if not upload["content"]:
            error_count += 1
            items.append(
                {
                    "filename": filename,
                    "status": "error",
                    "message": "上传文件内容为空。",
                }
            )
            continue

        try:
            result = await upload_handler(
                sanitized_gallery_name,
                upload["filename"],
                upload["content"],
                upload["content_type"],
            )
            resolved_gallery_name = _normalize_str(result.get("gallery")) or resolved_gallery_name
            record = result.get("record")
            record_type = ""
            if isinstance(record, Mapping):
                record_type = _raw_record_type(record)

            if result.get("status") == "duplicate":
                duplicate_count += 1
                items.append(
                    {
                        "filename": filename,
                        "status": "duplicate",
                        "message": "该素材已存在，已跳过。",
                        "record_id": _normalize_str(result.get("record_id")),
                        "gallery": resolved_gallery_name,
                        "type": record_type,
                        "type_label": _display_type(record_type),
                    }
                )
                continue

            if result.get("status") == "stored":
                success_count += 1
                items.append(
                    {
                        "filename": filename,
                        "status": "success",
                        "message": "上传成功。",
                        "record_id": _normalize_str(result.get("record_id")),
                        "gallery": resolved_gallery_name,
                        "type": record_type,
                        "type_label": _display_type(record_type),
                    }
                )
                continue

            error_count += 1
            items.append(
                {
                    "filename": filename,
                    "status": "error",
                    "message": "上传结果异常。",
                }
            )
        except ValueError as exc:
            error_count += 1
            items.append(
                {
                    "filename": filename,
                    "status": "error",
                    "message": _normalize_str(exc) or "上传失败。",
                }
            )
        except Exception as exc:
            logger.warning(f"[gacha] WebUI 上传失败: {exc}")
            error_count += 1
            items.append(
                {
                    "filename": filename,
                    "status": "error",
                    "message": "上传失败：" + _normalize_str(exc),
                }
            )

    return jsonify(
        {
            "status": "ok",
            "data": {
                "gallery": resolved_gallery_name,
                "summary": {
                    "total": len(items),
                    "success": success_count,
                    "duplicate": duplicate_count,
                    "error": error_count,
                },
                "items": items,
            },
        }
    )


async def _serialize_record(plugin: Any, record_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    media_path = _resolve_media_path(plugin, record)
    file_size = None
    exists = False
    if media_path is not None and media_path.exists():
        exists = True
        try:
            file_size = media_path.stat().st_size
        except OSError:
            file_size = None

    record_type = _raw_record_type(record)
    filename = _record_filename(record)
    width = _safe_int(record.get("width"))
    height = _safe_int(record.get("height"))
    return {
        "id": record_id,
        "gallery": _record_gallery(record),
        "type": record_type,
        "type_label": _display_type(record_type),
        "filename": filename,
        "added_by_id": _record_added_by_id(record),
        "added_at": _display_datetime(_record_added_at_sort(record)),
        "exists": exists,
        "size_bytes": file_size,
        "size_text": _format_size(file_size),
        "preview_type": _preview_type(record_type, filename),
        "media_url": f"./media?id={record_id}",
        "record_id": record_id,
        "platform": _normalize_str(record.get("platform")) or "-",
        "session_id": _normalize_str(record.get("session_id")) or "-",
        "source_message_id": _normalize_str(record.get("source_message_id")) or "-",
        "compressed": bool(record.get("compressed")),
        "dimensions_text": (
            f"{width} × {height}" if width > 0 and height > 0 else "-"
        ),
    }


async def _find_record(plugin: Any, record_id: str) -> dict[str, Any] | None:
    store = await _load_clean_store(plugin)
    images = store.get("images")
    if not isinstance(images, dict):
        return None
    record = images.get(record_id)
    if isinstance(record, Mapping):
        return dict(record)
    return None


async def _load_clean_store(plugin: Any) -> dict[str, Any]:
    async with _plugin_lock(plugin):
        store = _load_store_unlocked(plugin)
        changed = _cleanup_store_unlocked(plugin, store)
        if changed:
            _save_store_unlocked(plugin, store)
        return store


def _load_store_unlocked(plugin: Any) -> dict[str, Any]:
    loader = getattr(plugin, "_load_store_unlocked", None)
    if callable(loader):
        result = loader()
        if isinstance(result, dict):
            return result

    store_path = _guess_store_path(plugin)
    if store_path and store_path.exists():
        try:
            payload = json.loads(store_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload.setdefault("images", {})
                payload.setdefault("galleries", {})
                payload.setdefault("sent_messages", {})
                return payload
        except Exception as exc:
            logger.warning(f"[gacha] WebUI 读取索引文件失败: {exc}")
    return {"images": {}, "galleries": {}, "sent_messages": {}}


def _save_store_unlocked(plugin: Any, store: dict[str, Any]) -> None:
    saver = getattr(plugin, "_save_store_unlocked", None)
    if callable(saver):
        saver(store)
        return

    store_path = _guess_store_path(plugin)
    if not store_path:
        raise RuntimeError("未找到索引文件路径")
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def _cleanup_store_unlocked(plugin: Any, store: dict[str, Any]) -> bool:
    cleaner = getattr(plugin, "_cleanup_store_unlocked", None)
    if callable(cleaner):
        return bool(cleaner(store))
    return False


def _plugin_lock(plugin: Any) -> Any:
    lock = getattr(plugin, "_store_lock", None)
    if lock is not None and hasattr(lock, "__aenter__") and hasattr(lock, "__aexit__"):
        return lock
    return _NullAsyncContext()


def _get_raw_records(store: dict[str, Any]) -> list[dict[str, Any]]:
    images = store.get("images")
    if not isinstance(images, dict):
        return []

    items: list[dict[str, Any]] = []
    for record_id, record in images.items():
        if not isinstance(record, Mapping):
            continue
        items.append(
            {
                "record_id": _normalize_str(record_id),
                "record": dict(record),
                "gallery": _record_gallery(record),
                "type": _raw_record_type(record),
                "added_at": _display_datetime(_record_added_at_sort(record)),
                "added_at_sort": _record_added_at_sort(record),
            }
        )
    return items


def _guess_store_path(plugin: Any) -> Path | None:
    attr_candidates = ["store_file", "store_path", "index_file", "index_path"]
    for attr_name in attr_candidates:
        value = getattr(plugin, attr_name, None)
        path = _coerce_path(value)
        if path is not None:
            return path

    plugin_name = getattr(plugin, "name", None) or "astrbot_plugin_gacha"
    candidates = [
        PLUGIN_DIR / "data" / "index.json",
        PLUGIN_DIR / "index.json",
        PLUGIN_DIR.parent.parent / "plugin_data" / plugin_name / "index.json",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _plugin_search_dirs(plugin: Any) -> list[Path]:
    dirs: list[Path] = [PLUGIN_DIR, PLUGIN_DIR / "data"]
    plugin_name = getattr(plugin, "name", None) or "astrbot_plugin_gacha"
    dirs.append(PLUGIN_DIR.parent.parent / "plugin_data" / plugin_name)

    galleries_dir = _coerce_path(getattr(plugin, "galleries_dir", None))
    if galleries_dir is not None:
        dirs.append(galleries_dir)

    uniq: list[Path] = []
    seen: set[str] = set()
    for item in dirs:
        key = str(item.resolve()) if item.exists() else str(item)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(item)
    return uniq


def _resolve_media_path(plugin: Any, record: Mapping[str, Any]) -> Path | None:
    resolver = getattr(plugin, "_media_path_from_record", None)
    if callable(resolver):
        try:
            resolved = resolver(record)
            if isinstance(resolved, Path):
                return resolved
        except Exception:
            pass

    gallery = _record_gallery(record)
    filename = _record_filename(record)
    if gallery and filename:
        for base_dir in _plugin_search_dirs(plugin):
            candidate = base_dir / gallery / filename
            if candidate.exists():
                return candidate

    for value in (
        record.get("path"),
        record.get("file_path"),
        record.get("stored_path"),
        record.get("media_path"),
        record.get("filename"),
    ):
        path = _coerce_path(value)
        if path is None:
            continue
        if path.is_absolute() and path.exists():
            return path
        if not path.is_absolute():
            for base_dir in _plugin_search_dirs(plugin):
                candidate = base_dir / path
                if candidate.exists():
                    return candidate
    return None


def _record_gallery(record: Mapping[str, Any]) -> str:
    for key in ("gallery", "gallery_name", "name", "category"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _raw_record_type(record: Mapping[str, Any]) -> str:
    for key in ("type", "record_type", "media_type", "kind"):
        normalized = _normalize_record_type_alias(record.get(key))
        if normalized:
            return normalized

    filename = _record_filename(record).lower()
    if filename.endswith(".gif"):
        return "gif"
    if filename.endswith((".mp4", ".mov", ".webm", ".mkv")):
        return "video"
    if filename.endswith((".amr", ".mp3", ".wav", ".ogg", ".m4a", ".silk", ".aac", ".flac")):
        return "voice"
    return "image"


def _record_filename(record: Mapping[str, Any]) -> str:
    for key in ("filename", "file_name", "name", "file"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value.strip()).name
    return ""


def _record_added_by_id(record: Mapping[str, Any]) -> str:
    for key in ("added_by_id", "added_by", "creator_id", "user_id"):
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return "-"


def _record_added_at_sort(record: Mapping[str, Any]) -> str:
    for key in ("added_at", "created_at", "timestamp", "time"):
        normalized = _normalize_datetime_value(record.get(key))
        if normalized:
            return normalized
    return ""


def _normalize_datetime_value(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ""
        if stripped.isdigit():
            try:
                return datetime.fromtimestamp(int(stripped)).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                return stripped
        try:
            return datetime.fromisoformat(stripped.replace("Z", "+00:00")).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except Exception:
            return stripped
    return str(value)


def _display_datetime(value: str) -> str:
    return value or "-"


def _display_type(record_type: str) -> str:
    mapping = {
        "image": "图片",
        "gif": "GIF",
        "video": "视频",
        "voice": "语音",
    }
    return mapping.get(record_type, record_type or "未知")


def _preview_type(record_type: str, filename: str = "") -> str:
    if record_type == "video":
        return "video"
    if record_type == "voice":
        return "audio" if _supports_inline_voice_preview(filename) else "file"
    return "image"


def _record_keyword_blob(item: dict[str, Any]) -> str:
    record = item["record"]
    values = [
        item["record_id"],
        item["gallery"],
        item["type"],
        _record_filename(record),
        _record_added_by_id(record),
        item["added_at"],
        str(record.get("source_message_id", "")),
        str(record.get("session_id", "")),
        str(record.get("platform", "")),
    ]
    return " ".join(value.lower() for value in values if value)


def _format_size(size: int | None) -> str:
    if size in (None, 0):
        return "-"
    units = ["B", "KB", "MB", "GB"]
    size_float = float(size)
    unit_index = 0
    while size_float >= 1024 and unit_index < len(units) - 1:
        size_float /= 1024
        unit_index += 1
    if unit_index == 0:
        return f"{int(size_float)} {units[unit_index]}"
    return f"{size_float:.2f} {units[unit_index]}"


def _parse_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(str(value))
        return parsed if parsed > 0 else default
    except Exception:
        return default


def _guess_mimetype(path: Path, record_type: str) -> str:
    if record_type == "voice":
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            return "audio/mpeg"
        if suffix == ".wav":
            return "audio/wav"
        if suffix == ".ogg":
            return "audio/ogg"
        if suffix == ".m4a":
            return "audio/mp4"
        if suffix == ".aac":
            return "audio/aac"
        if suffix == ".flac":
            return "audio/flac"
        if suffix == ".amr":
            return "audio/amr"
        if suffix == ".silk":
            return "application/octet-stream"

    guessed = mimetypes.guess_type(path.name)[0]
    if guessed:
        return guessed
    if record_type == "video":
        return "video/mp4"
    if record_type == "voice":
        return "audio/mpeg" if not path.suffix else "application/octet-stream"
    return "image/png"


def _normalize_record_type_alias(value: Any) -> str:
    normalized = _normalize_str(value).strip().lower()
    if normalized in {"image", "img", "picture", "photo", "chat_render"}:
        return "image"
    if normalized == "gif":
        return "gif"
    if normalized == "video":
        return "video"
    if normalized in {"voice", "record", "audio"}:
        return "voice"
    return ""


def _supports_inline_voice_preview(filename: str) -> bool:
    suffix = Path(_normalize_str(filename)).suffix.lower()
    if not suffix:
        return True
    return suffix in {".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac"}


def _sanitize_gallery_name(plugin: Any, value: Any) -> str:
    sanitizer = getattr(plugin, "_sanitize_gallery_name", None)
    if callable(sanitizer):
        return sanitizer(value)
    cleaned = _normalize_text(value)
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", cleaned)
    cleaned = cleaned.strip(". ")
    return cleaned[:64]


def _remove_empty_parent_dir(path: Path) -> None:
    try:
        if path.exists() and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        return


def _coerce_path(value: Any) -> Path | None:
    if isinstance(value, Path):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if stripped.startswith(("http://", "https://", "base64://")):
            return None
        return Path(stripped)
    return None


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except Exception:
        return 0


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", _normalize_str(value)).strip()


def _normalize_str(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:
        return ""
