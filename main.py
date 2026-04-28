from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import mimetypes
import random
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import aiohttp
from PIL import Image as PILImage
from PIL import ImageOps
from quart import Response as QuartResponse
from quart import jsonify, request, send_file

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star, StarTools, register

STORE_VERSION = 1
MAX_ACTIVE_MEDIA = 3
DEFAULT_GIF_SIZE_MB = 10.0
DEFAULT_VIDEO_SIZE_MB = 10.0
VIDEO_COMPRESSION_PROFILES = (
    (32, None),
    (36, 1280),
    (40, 960),
)


@register(
    "astrbot_plugin_gacha",
    "Codex",
    "通过引用图片、GIF、语音或视频维护图库，并支持随机抽取、群访问控制、图库规则、查询与删除的 gacha 图库插件",
    "1.4.4",
)
class GachaGalleryPlugin(Star):
    async def initialize(self) -> None:
        try:
            import importlib.util

            webui_file = Path(__file__).with_name("webui.py")
            if not webui_file.exists():
                return
            spec = importlib.util.spec_from_file_location(
                "astrbot_plugin_gacha_webui", webui_file
            )
            if spec is None or spec.loader is None:
                return
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            register_webui = getattr(module, "register_gacha_webui", None)
            if callable(register_webui):
                await register_webui(self)
        except Exception as exc:
            logger.warning(f"[gacha] WebUI 初始化失败: {exc}")
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = Path(StarTools.get_data_dir())
        self.galleries_dir = self.data_dir / "galleries"
        self.store_file = self.data_dir / "index.json"
        self._store_lock = asyncio.Lock()
        self._withdraw_tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_sent_messages: dict[str, deque[str]] = {}
        self._napcat_token = self._load_napcat_token()
        self._http_timeout = aiohttp.ClientTimeout(total=30)
        self._ensure_storage()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_message(self, event: AstrMessageEvent):
        if self._is_self_message(event):
            return

        message_text = self._normalize_text(event.message_str)
        if not message_text:
            return

        add_match = re.fullmatch(r"添加\s*(.+)", message_text)
        draw_gallery_name = self._extract_draw_gallery_name(message_text)
        query_match = re.fullmatch(r"(?:查|查询)", message_text)
        delete_match = re.fullmatch(r"删除", message_text)

        if add_match:
            access_message = self._check_group_access(event)
            event.stop_event()
            if access_message:
                yield event.plain_result(access_message)
                return
            result = await self._handle_add(event, add_match.group(1))
            if result:
                yield event.plain_result(result)
            return

        if draw_gallery_name:
            access_message = self._check_group_access(event)
            event.stop_event()
            if access_message:
                yield event.plain_result(access_message)
                return
            result = await self._handle_draw(event, draw_gallery_name)
            if result:
                yield event.plain_result(result)
            return

        if query_match:
            access_message = self._check_group_access(event)
            event.stop_event()
            if access_message:
                yield event.plain_result(access_message)
                return
            result = await self._handle_query(event)
            if result:
                yield event.plain_result(result)
            return

        if delete_match:
            access_message = self._check_group_access(event)
            event.stop_event()
            if access_message:
                yield event.plain_result(access_message)
                return
            result = await self._handle_delete(event)
            if result:
                yield event.plain_result(result)

    async def terminate(self):
        for task in list(self._withdraw_tasks.values()):
            task.cancel()
        self._withdraw_tasks.clear()

    async def _handle_add(self, event: AstrMessageEvent, raw_gallery_name: str) -> str:
        gallery_name = self._sanitize_gallery_name(raw_gallery_name)
        if not gallery_name:
            return "图库名不能为空。"
        add_usage_message = (
            "请引用一条图片、GIF、语音或视频消息后发送“添加xx”，"
            "或直接携带图片/GIF 发送“添加xx”。"
        )

        reply_message_id = self._extract_reply_message_id(event)
        if reply_message_id:
            raw_message = await self._fetch_raw_message_by_id(event, reply_message_id)
            if raw_message:
                add_mode = self._classify_add_target_message(raw_message)
                if add_mode != "media_only":
                    return add_usage_message
                media_sources = self._extract_media_sources_from_raw_message(raw_message)
                if media_sources:
                    source_kind, source_value = media_sources[0]
                    return await self._handle_add_media_source(
                        event,
                        gallery_name,
                        (
                            source_value,
                            str(raw_message.get("message_id") or reply_message_id),
                            source_kind,
                        ),
                    )
                return add_usage_message
            elif not self._extract_current_media_source(event):
                return "引用消息读取失败，请稍后重试。"

        source = await self._resolve_add_source(event)
        if not source:
            return add_usage_message
        return await self._handle_add_media_source(event, gallery_name, source)

    async def _handle_add_media_source(
        self,
        event: AstrMessageEvent,
        gallery_name: str,
        source: tuple[str, str, str],
    ) -> str:
        source_url, source_message_id, source_kind = source
        try:
            original_bytes, content_type = await self._download_media_bytes(
                event,
                source_url,
                source_kind,
            )
        except ValueError as exc:
            logger.warning(f"[gacha] 下载素材失败: {exc}")
            return "素材下载失败：" + self._normalize_str(exc)
        except Exception as exc:
            logger.warning(f"[gacha] 下载素材失败: {exc}")
            return "素材下载失败：" + str(exc)

        try:
            stored_bytes, extension, media_info = await asyncio.to_thread(
                self._prepare_media_for_storage,
                original_bytes,
                source_url,
                source_kind,
                self._image_size_limit_bytes(),
                content_type,
            )
        except ValueError as exc:
            logger.warning(f"[gacha] 处理素材失败: {exc}")
            return self._normalize_str(exc)
        except Exception as exc:
            logger.warning(f"[gacha] 处理素材失败: {exc}")
            return "素材处理失败：" + str(exc)

        store_result = await self._store_prepared_media(
            gallery_name,
            original_bytes,
            stored_bytes,
            extension,
            media_info,
            source_kind=source_kind,
            added_by_id=str(event.get_sender_id()),
            source_message_id=str(source_message_id or ""),
            platform=self._normalize_str(event.get_platform_name()),
            session_id=self._get_session_id(event),
        )
        if store_result["status"] == "duplicate":
            return (
                "这条素材已经在「"
                + self._normalize_str(store_result.get("gallery"))
                + "」图库里了。记录 ID："
                + self._normalize_str(store_result.get("record_id"))[:8]
            )
        return "成功添加"

    async def _store_webui_upload(
        self,
        gallery_name: str,
        source_name: str,
        content: bytes,
        content_type: str = "",
    ) -> dict[str, Any]:
        normalized_gallery_name = self._sanitize_gallery_name(gallery_name)
        if not normalized_gallery_name:
            raise ValueError("图库名不能为空。")

        normalized_source_name = self._normalize_str(source_name)
        if not normalized_source_name:
            raise ValueError("上传文件缺少文件名。")
        if not content:
            raise ValueError("上传文件内容为空。")

        media_kind = self._guess_uploaded_media_kind(normalized_source_name, content_type)
        if not media_kind:
            raise ValueError("只支持上传图片、GIF、语音或视频文件。")

        stored_bytes, extension, media_info = await asyncio.to_thread(
            self._prepare_media_for_storage,
            content,
            normalized_source_name,
            media_kind,
            self._image_size_limit_bytes(),
            content_type,
        )
        return await self._store_prepared_media(
            normalized_gallery_name,
            content,
            stored_bytes,
            extension,
            media_info,
            source_kind=media_kind,
            added_by_id="webui",
            source_message_id="",
            platform="webui",
            session_id="webui",
        )

    async def _store_prepared_media(
        self,
        gallery_name: str,
        original_bytes: bytes,
        stored_bytes: bytes,
        extension: str,
        media_info: Mapping[str, Any],
        *,
        source_kind: str,
        added_by_id: str,
        source_message_id: str = "",
        platform: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        normalized_gallery_name = self._sanitize_gallery_name(gallery_name)
        if not normalized_gallery_name:
            raise ValueError("图库名不能为空。")

        added_at = datetime.now().astimezone().isoformat()
        original_hash = hashlib.sha256(original_bytes).hexdigest()
        image_id = uuid.uuid4().hex
        record_type = self._normalize_str(media_info.get("record_type")) or source_kind or "image"

        async with self._store_lock:
            store = self._load_store_unlocked()
            changed = self._cleanup_store_unlocked(store)
            resolved_gallery_name = (
                self._resolve_gallery_name_unlocked(store, normalized_gallery_name)
                or normalized_gallery_name
            )

            duplicate = self._find_duplicate_unlocked(store, resolved_gallery_name, original_hash)
            if duplicate:
                if changed:
                    self._save_store_unlocked(store)
                return {
                    "status": "duplicate",
                    "gallery": resolved_gallery_name,
                    "record_id": self._normalize_str(duplicate.get("image_id")),
                    "record": dict(duplicate),
                }

            filename = (
                f"{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                f"_{image_id[:8]}{extension}"
            )
            gallery_dir = self.galleries_dir / resolved_gallery_name
            gallery_dir.mkdir(parents=True, exist_ok=True)
            file_path = gallery_dir / filename

            try:
                file_path.write_bytes(stored_bytes)
                record = {
                    "image_id": image_id,
                    "gallery": resolved_gallery_name,
                    "filename": filename,
                    "record_type": record_type,
                    "added_at": added_at,
                    "added_by_id": self._normalize_str(added_by_id),
                    "source_message_id": self._normalize_str(source_message_id),
                    "platform": self._normalize_str(platform),
                    "session_id": self._normalize_str(session_id),
                    "original_sha256": original_hash,
                    "stored_sha256": hashlib.sha256(stored_bytes).hexdigest(),
                    "original_size": len(original_bytes),
                    "stored_size": len(stored_bytes),
                    "compressed": bool(media_info.get("compressed")),
                    "width": int(media_info.get("width", 0) or 0),
                    "height": int(media_info.get("height", 0) or 0),
                }
                store["images"][image_id] = record
                store["galleries"].setdefault(resolved_gallery_name, []).append(image_id)
                self._save_store_unlocked(store)
            except Exception:
                if file_path.exists():
                    try:
                        file_path.unlink()
                    except OSError:
                        logger.warning(f"[gacha] 回滚文件失败: {file_path}")
                raise

        return {
            "status": "stored",
            "gallery": resolved_gallery_name,
            "record_id": image_id,
            "record": dict(record),
        }

    async def _handle_draw(self, event: AstrMessageEvent, raw_gallery_name: str) -> str | None:
        if not self._supports_onebot_actions(event):
            return "当前平台暂不支持 gacha 素材发送，请在 OneBot / NapCat 场景下使用。"

        requested_gallery = self._sanitize_gallery_name(raw_gallery_name)
        if not requested_gallery:
            return "图库名不能为空。"

        async with self._store_lock:
            store = self._load_store_unlocked()
            changed = self._cleanup_store_unlocked(store)
            gallery_name = self._resolve_gallery_name_unlocked(store, requested_gallery)
            if not gallery_name:
                if changed:
                    self._save_store_unlocked(store)
                return self._gallery_not_found_message(store, requested_gallery)

            draw_access_message = self._check_gallery_draw_access(event, gallery_name)
            if draw_access_message:
                if changed:
                    self._save_store_unlocked(store)
                return draw_access_message

            image_ids = [
                image_id
                for image_id in store["galleries"].get(gallery_name, [])
                if image_id in store["images"]
            ]
            if not image_ids:
                if changed:
                    self._save_store_unlocked(store)
                return "图库为空"

            image_id = random.choice(image_ids)
            image_record = store["images"][image_id]
            image_path = self._media_path_from_record(image_record)
            if changed:
                self._save_store_unlocked(store)

        if not image_path.exists():
            return "素材文件不存在，请重新添加后再试。"

        send_result = await self._send_gallery_media(event, image_record, image_path, image_id)
        if send_result is not None:
            return send_result
        return None

    async def _handle_query(self, event: AstrMessageEvent) -> str:
        reply_message_id = self._extract_reply_message_id(event)
        if not reply_message_id:
            return "请引用本插件发出的消息后再发送“查”或“查询”。"

        async with self._store_lock:
            store = self._load_store_unlocked()
            changed = self._cleanup_store_unlocked(store)
            sent_entry = store["sent_messages"].get(reply_message_id)
            if not sent_entry:
                if changed:
                    self._save_store_unlocked(store)
                return "没有查到这条记录。请确认你引用的是本插件发出的消息。"

            image_id = self._normalize_str(sent_entry.get("image_id"))
            image_record = store["images"].get(image_id)
            if changed:
                self._save_store_unlocked(store)

        if not image_record:
            return "这条消息对应的图库记录已经不存在了。"

        return self._build_query_message(image_record)

    async def _handle_delete(self, event: AstrMessageEvent) -> str:
        reply_message_id = self._extract_reply_message_id(event)
        if not reply_message_id:
            return "请引用本插件发出的消息后再发送“删除”。"

        deleted_path: Path | None = None
        deleted_gallery = ""

        async with self._store_lock:
            store = self._load_store_unlocked()
            changed = self._cleanup_store_unlocked(store)
            sent_entry = store["sent_messages"].get(reply_message_id)
            if not sent_entry:
                if changed:
                    self._save_store_unlocked(store)
                return "没有查到这条记录，无法删除。"

            image_id = self._normalize_str(sent_entry.get("image_id"))
            image_record = store["images"].get(image_id)
            if not image_record:
                store["sent_messages"].pop(reply_message_id, None)
                self._save_store_unlocked(store)
                return "这条消息对应的图库记录已经不存在了。"

            if not self._can_delete_record(event, image_record):
                if changed:
                    self._save_store_unlocked(store)
                return "只有管理员或素材添加者才能删除图库素材。"

            deleted_path = self._media_path_from_record(image_record)
            deleted_gallery = self._normalize_str(image_record.get("gallery"))

            store["images"].pop(image_id, None)
            gallery_ids = [
                item
                for item in store["galleries"].get(deleted_gallery, [])
                if item != image_id
            ]
            if gallery_ids:
                store["galleries"][deleted_gallery] = gallery_ids
            else:
                store["galleries"].pop(deleted_gallery, None)

            stale_message_ids = [
                message_id
                for message_id, payload in store["sent_messages"].items()
                if self._normalize_str(payload.get("image_id")) == image_id
            ]
            for message_id in stale_message_ids:
                store["sent_messages"].pop(message_id, None)

            self._save_store_unlocked(store)

        if deleted_path and deleted_path.exists():
            try:
                deleted_path.unlink()
            except OSError as exc:
                logger.warning(f"[gacha] 删除文件失败: {exc}")

        return "成功删除"

    async def _resolve_add_source(self, event: AstrMessageEvent) -> tuple[str, str, str] | None:
        return self._extract_current_media_source(event)

    def _extract_draw_gallery_name(self, message_text: str) -> str | None:
        match = re.fullmatch(
            (
                r"来(?:只|个|条|张|头|发|份|套|部|本|位|名|口|辆|台|朵|支|首|杯|碗|把|串|盒|包|枚|轮|场|次)"
                r"\s*(.+)"
            ),
            self._normalize_text(message_text),
        )
        if not match:
            return None
        return self._normalize_str(match.group(1))

    def _classify_add_target_message(self, raw_message: Mapping[str, Any]) -> str:
        message_segments = raw_message.get("message", [])
        if not isinstance(message_segments, list):
            return "unsupported"

        has_media = False

        for segment in message_segments:
            if not isinstance(segment, Mapping):
                return "unsupported"

            segment_type = self._normalize_str(segment.get("type")).casefold()
            if segment_type == "reply":
                continue
            if segment_type == "text":
                segment_data = segment.get("data", {})
                if not isinstance(segment_data, Mapping):
                    return "unsupported"
                if self._coerce_segment_text(segment_data.get("text")).strip():
                    return "unsupported"
                continue
            if segment_type == "at":
                return "unsupported"
            if self._segment_media_kind(segment_type):
                has_media = True
                continue
            return "unsupported"

        if has_media:
            return "media_only"
        return "unsupported"

    async def _fetch_raw_message_by_id(
        self, event: AstrMessageEvent, message_id: str
    ) -> dict[str, Any] | None:
        if not self._supports_onebot_actions(event):
            return None

        try:
            result = await event.bot.api.call_action(
                "get_msg",
                message_id=self._coerce_onebot_id(message_id),
            )
        except Exception as exc:
            logger.warning(f"[gacha] 获取引用消息失败: {exc}")
            return None

        if not isinstance(result, Mapping):
            return None

        data = result.get("data")
        if isinstance(data, Mapping):
            return dict(data)
        return dict(result)

    async def _send_gallery_media(
        self,
        event: AstrMessageEvent,
        image_record: Mapping[str, Any],
        image_path: Path,
        image_id: str,
    ) -> str | None:
        if not self._supports_onebot_actions(event):
            return "当前平台暂不支持 gacha 素材发送，请在 OneBot / NapCat 场景下使用。"

        message_chain = [self._build_send_message_segment(image_record, image_path)]

        try:
            if event.get_group_id():
                result = await event.bot.api.call_action(
                    "send_group_msg",
                    group_id=int(event.get_group_id()),
                    message=message_chain,
                )
            else:
                result = await event.bot.api.call_action(
                    "send_private_msg",
                    user_id=int(event.get_sender_id()),
                    message=message_chain,
                )
        except Exception as exc:
            logger.warning(f"[gacha] 发送素材失败: {exc}")
            return "发送素材失败：" + str(exc)

        message_id = self._extract_message_id(result)
        if message_id is None:
            logger.warning(f"[gacha] 无法解析发送结果中的 message_id: {result!r}")
            return "素材已经发出了，但这次没有拿到消息 ID，无法继续做查询/撤回追踪。"

        session_id = self._get_session_id(event)
        evicted = await self._register_sent_message(session_id, str(message_id), image_id)
        self._schedule_auto_withdraw(event.bot, str(message_id))

        for stale_message_id in evicted:
            await self._delete_onebot_message(event.bot, stale_message_id)

        return None

    async def _register_sent_message(
        self, session_id: str, message_id: str, image_id: str
    ) -> list[str]:
        async with self._store_lock:
            store = self._load_store_unlocked()
            self._cleanup_store_unlocked(store)
            store["sent_messages"][message_id] = {
                "image_id": image_id,
                "session_id": session_id,
                "sent_at": datetime.now().astimezone().isoformat(),
            }
            self._save_store_unlocked(store)

            queue = self._active_sent_messages.setdefault(session_id, deque())
            if message_id in queue:
                queue.remove(message_id)
            queue.append(message_id)

            evicted: list[str] = []
            while len(queue) > MAX_ACTIVE_MEDIA:
                evicted.append(queue.popleft())
            if not queue:
                self._active_sent_messages.pop(session_id, None)

        return evicted

    def _schedule_auto_withdraw(self, bot: Any, message_id: str) -> None:
        delay = self._auto_withdraw_seconds()
        if delay <= 0:
            return

        old_task = self._withdraw_tasks.pop(message_id, None)
        if old_task and not old_task.done():
            old_task.cancel()

        async def _runner():
            try:
                await asyncio.sleep(delay)
                await self._delete_onebot_message(bot, message_id)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(f"[gacha] 自动撤回失败: {exc}")
            finally:
                current = self._withdraw_tasks.get(message_id)
                if current is asyncio.current_task():
                    self._withdraw_tasks.pop(message_id, None)

        task = asyncio.create_task(_runner())
        self._withdraw_tasks[message_id] = task

    async def _delete_onebot_message(self, bot: Any, message_id: str) -> None:
        task = self._withdraw_tasks.pop(message_id, None)
        current_task = asyncio.current_task()
        if task and task is not current_task and not task.done():
            task.cancel()

        try:
            await bot.api.call_action(
                "delete_msg",
                message_id=self._coerce_onebot_id(message_id),
            )
        except Exception as exc:
            logger.debug(f"[gacha] 删除 bot 消息失败: {exc}")
        finally:
            await self._forget_sent_message(message_id)

    def _build_send_message_segment(
        self,
        image_record: Mapping[str, Any],
        image_path: Path,
    ) -> dict[str, Any]:
        record_type = self._normalize_str(image_record.get("record_type")) or "image"
        file_uri = image_path.resolve().as_uri()

        if record_type == "voice":
            return {"type": "record", "data": {"file": file_uri}}
        if record_type == "video":
            return {"type": "video", "data": {"file": file_uri}}
        if record_type in {"image", "gif"}:
            return {"type": "image", "data": {"file": file_uri}}
        return {"type": "image", "data": {"file": file_uri}}

    async def _forget_sent_message(self, message_id: str) -> None:
        async with self._store_lock:
            store = self._load_store_unlocked()
            changed = self._cleanup_store_unlocked(store)
            if message_id in store["sent_messages"]:
                store["sent_messages"].pop(message_id, None)
                changed = True
            if changed:
                self._save_store_unlocked(store)

            empty_sessions: list[str] = []
            for session_id, queue in self._active_sent_messages.items():
                if message_id in queue:
                    queue.remove(message_id)
                if not queue:
                    empty_sessions.append(session_id)
            for session_id in empty_sessions:
                self._active_sent_messages.pop(session_id, None)

    def _iter_media_source_candidates(
        self,
        payload: Mapping[str, Any],
        media_kind: str,
    ) -> list[Any]:
        kind = self._normalize_str(media_kind).casefold()
        if kind == "voice":
            key_order = ("path", "file", "url", "src")
        elif kind == "video":
            key_order = ("file", "path", "url", "src")
        else:
            key_order = ("url", "file", "src", "path")

        direct_candidates: list[str] = []
        deferred_candidates: list[str] = []
        seen: set[str] = set()
        for key in key_order:
            value = payload.get(key)
            if value is not None:
                normalized = self._normalize_str(value)
                if not normalized or normalized in seen:
                    continue
                seen.add(normalized)
                if self._looks_like_download_source(normalized):
                    direct_candidates.append(normalized)
                else:
                    deferred_candidates.append(normalized)
        return direct_candidates + deferred_candidates

    async def _download_media_bytes(
        self,
        event: AstrMessageEvent,
        source: str,
        media_kind: str,
    ) -> tuple[bytes, str]:
        normalized_source = self._normalize_str(source)
        if not normalized_source:
            raise ValueError("素材来源为空")

        normalized_kind = self._normalize_str(media_kind).casefold()
        direct_error: Exception | None = None
        onebot_error: Exception | None = None

        if normalized_kind in {"voice", "video"} and self._supports_onebot_actions(event):
            try:
                return await self._download_media_via_onebot(
                    event,
                    normalized_source,
                    normalized_kind,
                )
            except Exception as exc:
                onebot_error = exc
                logger.debug(f"[gacha] OneBot 文件接口获取素材失败，准备尝试直接读取: {exc}")

        if self._looks_like_download_source(normalized_source):
            try:
                return await self._download_binary_payload(normalized_source)
            except Exception as exc:
                direct_error = exc
                logger.debug(f"[gacha] 直接下载素材失败: {exc}")

        if onebot_error is not None and direct_error is not None:
            raise ValueError(f"OneBot 文件接口失败: {onebot_error}; 直接读取失败: {direct_error}")

        if direct_error is not None:
            raise direct_error
        if onebot_error is not None:
            raise onebot_error
        raise ValueError("素材来源不可下载")

    async def _download_media_via_onebot(
        self,
        event: AstrMessageEvent,
        source: str,
        media_kind: str,
    ) -> tuple[bytes, str]:
        if media_kind == "voice":
            for params in (
                {"file": source},
                {"file_id": source},
                {"file": source, "out_format": "amr"},
                {"file_id": source, "out_format": "amr"},
            ):
                try:
                    logger.debug(f"[gacha] 尝试 get_record 参数: {params}")
                    result = await event.bot.api.call_action("get_record", **params)
                except Exception:
                    continue
                payload = self._extract_onebot_action_data(result)
                for candidate in self._iter_media_source_candidates(payload, media_kind):
                    data = self._normalize_str(candidate)
                    if not data or not self._looks_like_download_source(data):
                        continue
                    return await self._download_binary_payload(data)
                base64_payload = self._normalize_str(payload.get("base64"))
                if base64_payload:
                    return base64.b64decode(base64_payload), ""
            raise ValueError("无法通过 get_record 获取语音文件")

        if media_kind == "video":
            for params in (
                {"file": source},
                {"file_id": source},
                {"file": source, "type": "video"},
                {"file_id": source, "type": "video"},
            ):
                try:
                    logger.debug(f"[gacha] 尝试 get_file 参数: {params}")
                    result = await event.bot.api.call_action("get_file", **params)
                except Exception:
                    continue
                payload = self._extract_onebot_action_data(result)
                for candidate in self._iter_media_source_candidates(payload, media_kind):
                    data = self._normalize_str(candidate)
                    if not data or not self._looks_like_download_source(data):
                        continue
                    return await self._download_binary_payload(data)
                base64_payload = self._normalize_str(payload.get("base64"))
                if base64_payload:
                    return base64.b64decode(base64_payload), ""
            raise ValueError("无法通过 get_file 获取视频文件")

        raise ValueError("当前媒体类型不支持 OneBot 文件回退")

    def _extract_onebot_action_data(self, payload: Any) -> Mapping[str, Any]:
        if not isinstance(payload, Mapping):
            return {}
        data = payload.get("data")
        if isinstance(data, Mapping):
            return data
        return payload

    def _looks_like_download_source(self, source: str) -> bool:
        normalized_source = self._normalize_str(source)
        if not normalized_source:
            return False

        lowered = normalized_source.casefold()
        if lowered.startswith(("http://", "https://", "base64://")):
            return True

        parsed = urlparse(normalized_source)
        if parsed.scheme == "file":
            file_candidate = self._file_url_to_local_path(normalized_source)
            return bool(file_candidate and file_candidate.exists())

        if Path(normalized_source).exists():
            return True
        return False

    def _file_url_to_local_path(self, source: str) -> Path | None:
        parsed = urlparse(source)
        if parsed.scheme != "file":
            return None

        raw_path = url2pathname(unquote(parsed.path))
        if parsed.netloc and raw_path:
            if raw_path.startswith("/"):
                return Path(f"//{parsed.netloc}{raw_path}")
            return Path(f"{parsed.netloc}:{raw_path}")
        if raw_path:
            return Path(raw_path)
        return None

    async def _download_binary_payload(self, source: str) -> tuple[bytes, str]:
        normalized_source = self._normalize_str(source)
        if not normalized_source:
            raise ValueError("素材链接为空")

        if normalized_source.startswith("base64://"):
            return base64.b64decode(normalized_source[9:]), ""

        parsed = urlparse(normalized_source)
        if parsed.scheme == "file":
            local_path = self._file_url_to_local_path(normalized_source)
            if local_path is None:
                raise ValueError("文件 URL 无法解析为本地路径")
            return (
                local_path.read_bytes(),
                mimetypes.guess_type(local_path.name)[0] or "",
            )

        possible_path = Path(normalized_source)
        if possible_path.exists():
            return (
                possible_path.read_bytes(),
                mimetypes.guess_type(possible_path.name)[0] or "",
            )

        if "multimedia.nt.qq.com.cn" in normalized_source:
            normalized_source = normalized_source.replace("https://", "http://", 1)

        headers = {"User-Agent": "AstrBot-Gacha/1.0"}
        if self._napcat_token:
            headers["Authorization"] = f"Bearer {self._napcat_token}"

        last_error: Exception | None = None
        for _ in range(2):
            connector = aiohttp.TCPConnector(ssl=False)
            async with aiohttp.ClientSession(
                timeout=self._http_timeout,
                connector=connector,
                headers=headers,
            ) as session:
                try:
                    async with session.get(normalized_source) as response:
                        if response.status != 200:
                            raise ValueError(f"HTTP {response.status}")
                        return (
                            await response.read(),
                            self._normalize_str(response.headers.get("Content-Type")),
                        )
                except Exception as exc:
                    last_error = exc

        if last_error is not None:
            raise last_error
        raise ValueError("下载失败")

    def _validate_image_bytes(
        self,
        content: bytes,
        content_type: str = "",
        invalid_message: str = "素材不是有效图片",
        non_image_message: str = "素材下载结果不是图片数据",
    ) -> dict[str, Any]:
        if not content:
            raise ValueError(non_image_message)

        normalized_content_type = (
            self._normalize_str(content_type).split(";", 1)[0].strip().casefold()
        )
        if normalized_content_type.startswith("text/") or normalized_content_type in {
            "application/json",
            "application/javascript",
            "application/xml",
            "text/xml",
        }:
            raise ValueError(non_image_message)

        prefix = content[:256].lstrip().lower()
        if prefix.startswith((b"<!doctype html", b"<html", b"<?xml", b"<body")):
            raise ValueError(non_image_message)

        try:
            with PILImage.open(io.BytesIO(content)) as image:
                image.verify()
            with PILImage.open(io.BytesIO(content)) as image:
                normalized = ImageOps.exif_transpose(image)
                return {
                    "format": self._normalize_str(image.format).upper(),
                    "width": int(normalized.size[0]),
                    "height": int(normalized.size[1]),
                }
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(invalid_message) from exc

    def _validate_binary_media_bytes(
        self,
        content: bytes,
        content_type: str,
        invalid_message: str,
    ) -> None:
        if not content:
            raise ValueError(invalid_message)

        normalized_content_type = (
            self._normalize_str(content_type).split(";", 1)[0].strip().casefold()
        )
        if normalized_content_type.startswith("text/") or normalized_content_type in {
            "application/json",
            "application/javascript",
            "application/xml",
            "text/xml",
        }:
            raise ValueError(invalid_message)

        prefix = content[:256].lstrip().lower()
        if prefix.startswith((b"<!doctype html", b"<html", b"<?xml", b"<body")):
            raise ValueError(invalid_message)

    def _prepare_media_for_storage(
        self,
        content: bytes,
        source: str,
        media_kind: str,
        limit_bytes: int,
        content_type: str = "",
    ) -> tuple[bytes, str, dict[str, Any]]:
        info = {
            "record_type": "image",
            "compressed": False,
            "width": 0,
            "height": 0,
        }
        normalized_media_kind = self._normalize_str(media_kind).casefold() or "image"
        extension = self._guess_extension_from_source(source, normalized_media_kind)

        if normalized_media_kind == "voice":
            self._validate_binary_media_bytes(
                content,
                content_type,
                "素材下载结果不是有效语音数据",
            )
            info["record_type"] = "voice"
            return content, extension, info

        if normalized_media_kind == "video":
            self._validate_binary_media_bytes(
                content,
                content_type,
                "素材下载结果不是有效视频数据",
            )
            video_limit_bytes = self._video_size_limit_bytes()
            if len(content) > video_limit_bytes:
                content = self._compress_video_to_limit(content, source, video_limit_bytes)
                info["compressed"] = True
                extension = ".mp4"
            info["record_type"] = "video"
            return content, extension, info

        image_info = self._validate_image_bytes(content, content_type)
        info["width"] = int(image_info["width"])
        info["height"] = int(image_info["height"])
        extension = self._extension_from_format(image_info["format"]) or extension
        if image_info["format"] == "GIF":
            gif_limit_bytes = self._gif_size_limit_bytes()
            if len(content) > gif_limit_bytes:
                raise ValueError(
                    f"GIF 不能超过 {self._format_size(gif_limit_bytes)}。"
                )
            info["record_type"] = "gif"
            return content, ".gif", info

        info["record_type"] = "image"

        if len(content) <= limit_bytes:
            return content, extension, info

        with PILImage.open(io.BytesIO(content)) as image:
            normalized = ImageOps.exif_transpose(image)
            if getattr(normalized, "is_animated", False):
                try:
                    normalized.seek(0)
                except Exception:
                    pass
            compressed_bytes, final_size = self._compress_image_to_limit(
                normalized,
                limit_bytes,
            )
            info["compressed"] = True
            info["width"], info["height"] = final_size
            return compressed_bytes, ".jpg", info

    def _compress_video_to_limit(
        self,
        content: bytes,
        source: str,
        limit_bytes: int,
    ) -> bytes:
        ffmpeg_path = shutil.which("ffmpeg")
        if not ffmpeg_path:
            raise ValueError("当前环境未安装 ffmpeg，无法压缩超限视频。")

        input_suffix = self._guess_extension_from_source(source, "video") or ".mp4"
        if input_suffix == ".bin":
            input_suffix = ".mp4"

        with tempfile.TemporaryDirectory(prefix="astrbot-gacha-video-") as temp_dir:
            temp_path = Path(temp_dir)
            input_path = temp_path / f"input{input_suffix}"
            input_path.write_bytes(content)

            for index, (crf, max_edge) in enumerate(VIDEO_COMPRESSION_PROFILES, start=1):
                output_path = temp_path / f"output_{index}.mp4"
                command = [
                    ffmpeg_path,
                    "-y",
                    "-i",
                    str(input_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-sn",
                    "-dn",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    str(crf),
                    "-pix_fmt",
                    "yuv420p",
                ]
                if max_edge is not None:
                    command.extend(
                        [
                            "-vf",
                            (
                                "scale="
                                f"w={max_edge}:h={max_edge}:"
                                "force_original_aspect_ratio=decrease"
                            ),
                        ]
                    )
                command.extend(
                    [
                        "-movflags",
                        "+faststart",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "96k",
                        str(output_path),
                    ]
                )

                try:
                    subprocess.run(
                        command,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                except FileNotFoundError as exc:
                    raise ValueError("当前环境未安装 ffmpeg，无法压缩超限视频。") from exc
                except subprocess.CalledProcessError as exc:
                    stderr = exc.stderr.decode("utf-8", errors="ignore")
                    logger.warning(f"[gacha] ffmpeg 压缩视频失败: {stderr or exc}")
                    raise ValueError("视频压缩失败，请稍后重试。") from exc

                if not output_path.exists():
                    raise ValueError("视频压缩失败，请稍后重试。")

                output_bytes = output_path.read_bytes()
                if output_bytes and len(output_bytes) <= limit_bytes:
                    return output_bytes

        raise ValueError("视频压缩后仍超过限制，请换更短或更小的视频。")

    def _compress_image_to_limit(
        self, image: PILImage.Image, limit_bytes: int
    ) -> tuple[bytes, tuple[int, int]]:
        if image.mode == "P":
            image = image.convert("RGBA")

        if image.mode in ("RGBA", "LA"):
            rgba = image.convert("RGBA")
            background = PILImage.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            working_image = background
        else:
            working_image = image.convert("RGB")

        resampling = getattr(getattr(PILImage, "Resampling", PILImage), "LANCZOS")
        base_image = working_image
        scale = 1.0
        quality = 92
        best_bytes = b""
        best_size = base_image.size

        while True:
            candidate = base_image
            if scale < 0.999:
                width = max(1, int(base_image.width * scale))
                height = max(1, int(base_image.height * scale))
                candidate = base_image.resize((width, height), resampling)

            output = io.BytesIO()
            candidate.save(
                output,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
            )
            payload = output.getvalue()

            if not best_bytes or len(payload) < len(best_bytes):
                best_bytes = payload
                best_size = candidate.size

            if len(payload) <= limit_bytes:
                return payload, candidate.size

            if quality > 45:
                quality -= 10
                continue

            if min(candidate.size) <= 320 and scale <= 0.35:
                return best_bytes, best_size

            scale *= 0.85
            quality = 88

    def _extract_current_media_source(
        self, event: AstrMessageEvent
    ) -> tuple[str, str, str] | None:
        message_components = getattr(event.message_obj, "message", []) or []
        for component in message_components:
            media_kind = self._component_media_kind(component)
            if media_kind != "image":
                continue

            raw_data = getattr(component, "raw_data", None)
            payload: dict[str, Any] = {}
            for key in ("url", "file", "src", "path"):
                payload[key] = getattr(component, key, None)
            if isinstance(raw_data, Mapping):
                for key in ("url", "file", "src", "path"):
                    payload[key] = raw_data.get(key, payload.get(key))

            candidates = self._iter_media_source_candidates(payload, media_kind)
            for candidate in candidates:
                normalized = self._normalize_str(candidate)
                if normalized:
                    return (
                        normalized,
                        self._normalize_str(getattr(event.message_obj, "message_id", "")),
                        self._resolve_supported_media_kind(normalized, media_kind),
                    )
        return None

    def _extract_media_sources_from_raw_message(
        self, raw_message: Mapping[str, Any]
    ) -> list[tuple[str, str]]:
        message_segments = raw_message.get("message", [])
        if not isinstance(message_segments, list):
            return []

        media_sources: list[tuple[str, str]] = []
        for segment in message_segments:
            if not isinstance(segment, Mapping):
                continue
            segment_type = self._normalize_str(segment.get("type"))
            media_kind = self._segment_media_kind(segment_type)
            if not media_kind:
                continue

            data = segment.get("data", {})
            if not isinstance(data, Mapping):
                continue

            for source in self._iter_media_source_candidates(data, media_kind):
                source = self._normalize_str(source)
                if source:
                    media_sources.append(
                        (self._resolve_supported_media_kind(source, media_kind), source)
                    )
                    break
        return media_sources

    def _extract_reply_message_id(self, event: AstrMessageEvent) -> str | None:
        if hasattr(event, "get_reply_info"):
            try:
                reply_info = event.get_reply_info()
            except Exception:
                reply_info = None
            if isinstance(reply_info, Mapping):
                for key in ("message_id", "reply_id", "msg_id", "id"):
                    reply_id = self._normalize_str(reply_info.get(key))
                    if reply_id:
                        return reply_id

        message_components = getattr(event.message_obj, "message", []) or []
        for component in message_components:
            raw_data = getattr(component, "raw_data", None)
            if isinstance(raw_data, Mapping):
                for key in ("reply_id", "message_id", "id"):
                    reply_id = self._normalize_str(raw_data.get(key))
                    if reply_id:
                        return reply_id

            for attr in ("reply_id", "message_id", "id"):
                reply_id = self._normalize_str(getattr(component, attr, None))
                if reply_id and component.__class__.__name__.lower() == "reply":
                    return reply_id

        raw_message = getattr(event.message_obj, "raw_message", None)
        raw_segments = getattr(raw_message, "message", raw_message)
        if isinstance(raw_segments, list):
            for segment in raw_segments:
                if not isinstance(segment, Mapping):
                    continue
                if self._normalize_str(segment.get("type")) != "reply":
                    continue
                data = segment.get("data", {})
                if isinstance(data, Mapping):
                    reply_id = self._normalize_str(data.get("id"))
                    if reply_id:
                        return reply_id

        text = self._normalize_str(event.message_str)
        cq_match = re.search(r"\[CQ:reply,id=([^\],]+)", text)
        if cq_match:
            return cq_match.group(1)

        return None

    def _build_query_message(self, image_record: Mapping[str, Any]) -> str:
        added_by_id = self._normalize_str(image_record.get("added_by_id")) or "未知"
        added_at = self._format_datetime(image_record.get("added_at"))

        return (
            f"添加人ID：{added_by_id}\n"
            f"添加时间：{added_at}"
        )

    def _gallery_not_found_message(self, store: Mapping[str, Any], requested: str) -> str:
        del store, requested
        return "没有这个图库"

    def _find_duplicate_unlocked(
        self, store: Mapping[str, Any], gallery_name: str, original_hash: str
    ) -> Mapping[str, Any] | None:
        for image in store.get("images", {}).values():
            if not isinstance(image, Mapping):
                continue
            if self._normalize_str(image.get("gallery")) != gallery_name:
                continue
            if self._normalize_str(image.get("original_sha256")) != original_hash:
                continue
            return image
        return None

    def _resolve_gallery_name_unlocked(
        self, store: Mapping[str, Any], requested_name: str
    ) -> str | None:
        normalized_requested = self._normalize_gallery_key(requested_name)
        if not normalized_requested:
            return None

        for gallery_name in store.get("galleries", {}).keys():
            if self._normalize_gallery_key(gallery_name) == normalized_requested:
                return gallery_name
        return None

    def _cleanup_store_unlocked(self, store: dict[str, Any]) -> bool:
        changed = False
        store.setdefault("version", STORE_VERSION)
        store.setdefault("images", {})
        store.setdefault("galleries", {})
        store.setdefault("sent_messages", {})

        images = store["images"]
        galleries = store["galleries"]
        sent_messages = store["sent_messages"]

        valid_images: dict[str, Any] = {}
        for image_id, image_record in list(images.items()):
            if not isinstance(image_record, Mapping):
                changed = True
                continue
            gallery_name = self._normalize_str(image_record.get("gallery"))
            filename = self._normalize_str(image_record.get("filename"))
            if not gallery_name or not filename:
                changed = True
                continue
            record_type = self._normalize_str(image_record.get("record_type")).casefold()
            if record_type == "chat_render":
                changed = True
                legacy_path = self._media_path_from_record(image_record)
                if legacy_path.exists():
                    try:
                        legacy_path.unlink()
                    except OSError as exc:
                        logger.warning(f"[gacha] 删除遗留 chat_render 文件失败: {exc}")
                continue
            if not self._media_path_from_record(image_record).exists():
                changed = True
                continue
            valid_images[image_id] = dict(image_record)

        if len(valid_images) != len(images):
            store["images"] = valid_images
            images = store["images"]

        normalized_galleries: dict[str, list[str]] = {}
        for gallery_name, image_ids in list(galleries.items()):
            if not isinstance(image_ids, list):
                changed = True
                continue
            valid_ids: list[str] = []
            seen_ids: set[str] = set()
            for image_id in image_ids:
                if image_id in images and image_id not in seen_ids:
                    valid_ids.append(image_id)
                    seen_ids.add(image_id)
                else:
                    changed = True
            if valid_ids:
                normalized_galleries[gallery_name] = valid_ids
            else:
                changed = True
        store["galleries"] = normalized_galleries
        galleries = store["galleries"]

        for image_id, image_record in images.items():
            gallery_name = self._normalize_str(image_record.get("gallery"))
            gallery_ids = galleries.setdefault(gallery_name, [])
            if image_id not in gallery_ids:
                gallery_ids.append(image_id)
                changed = True

        cutoff = datetime.now().astimezone() - timedelta(days=7)
        for message_id, payload in list(sent_messages.items()):
            if not isinstance(payload, Mapping):
                sent_messages.pop(message_id, None)
                changed = True
                continue
            image_id = self._normalize_str(payload.get("image_id"))
            if image_id not in images:
                sent_messages.pop(message_id, None)
                changed = True
                continue
            sent_at = self._parse_datetime(payload.get("sent_at"))
            if sent_at and sent_at < cutoff:
                sent_messages.pop(message_id, None)
                changed = True

        return changed

    def _ensure_storage(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.galleries_dir.mkdir(parents=True, exist_ok=True)
        if not self.store_file.exists():
            self._save_store_unlocked(self._default_store())
        store = self._load_store_unlocked()
        if self._cleanup_store_unlocked(store):
            self._save_store_unlocked(store)

    def _default_store(self) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "images": {},
            "galleries": {},
            "sent_messages": {},
        }

    def _load_store_unlocked(self) -> dict[str, Any]:
        if not self.store_file.exists():
            return self._default_store()
        try:
            with self.store_file.open("r", encoding="utf-8") as fp:
                payload = json.load(fp)
            if not isinstance(payload, dict):
                return self._default_store()
            payload.setdefault("version", STORE_VERSION)
            payload.setdefault("images", {})
            payload.setdefault("galleries", {})
            payload.setdefault("sent_messages", {})
            return payload
        except Exception as exc:
            logger.warning(f"[gacha] 读取索引失败，已重置为空索引: {exc}")
            return self._default_store()

    def _save_store_unlocked(self, store: Mapping[str, Any]) -> None:
        with self.store_file.open("w", encoding="utf-8") as fp:
            json.dump(store, fp, ensure_ascii=False, indent=2)

    def _load_napcat_token(self) -> str:
        user_token = self._normalize_str(self.config.get("napcat_token", ""))
        if user_token:
            return user_token

        try:
            adapter_config = getattr(self.context, "_adapter_config", None) or getattr(
                self.context, "adapter_config", None
            )
            if isinstance(adapter_config, Mapping):
                for key, value in adapter_config.items():
                    if "onebot" not in str(key).lower() and "napcat" not in str(key).lower():
                        continue
                    if not isinstance(value, Mapping):
                        continue
                    token = self._normalize_str(value.get("token") or value.get("access_token"))
                    if token:
                        return token

            for adapter in getattr(self.context, "adapters", []) or []:
                adapter_name = self._normalize_str(getattr(adapter, "name", "")).lower()
                if "onebot" not in adapter_name and "napcat" not in adapter_name:
                    continue
                token = self._normalize_str(
                    getattr(adapter, "token", None) or getattr(adapter, "access_token", None)
                )
                if token:
                    return token
                adapter_inner_config = getattr(adapter, "config", None)
                token = self._normalize_str(
                    getattr(adapter_inner_config, "token", None)
                    or getattr(adapter_inner_config, "access_token", None)
                )
                if token:
                    return token
        except Exception as exc:
            logger.debug(f"[gacha] 自动读取 NapCat token 失败: {exc}")

        return ""

    def _media_path_from_record(self, image_record: Mapping[str, Any]) -> Path:
        gallery = self._normalize_str(image_record.get("gallery"))
        filename = self._normalize_str(image_record.get("filename"))
        return self.galleries_dir / gallery / filename

    def _image_size_limit_bytes(self) -> int:
        return self._config_size_limit_bytes("max_image_size_mb", 1.0)

    def _gif_size_limit_bytes(self) -> int:
        return self._config_size_limit_bytes("max_gif_size_mb", DEFAULT_GIF_SIZE_MB)

    def _video_size_limit_bytes(self) -> int:
        return self._config_size_limit_bytes("max_video_size_mb", DEFAULT_VIDEO_SIZE_MB)

    def _config_size_limit_bytes(self, key: str, default_mb: float) -> int:
        raw_value = self.config.get(key, default_mb)
        try:
            limit_mb = float(raw_value)
        except Exception:
            limit_mb = default_mb
        limit_mb = max(0.1, limit_mb)
        return int(limit_mb * 1024 * 1024)

    def _auto_withdraw_seconds(self) -> int:
        raw_value = self.config.get("auto_withdraw_seconds", 30)
        try:
            seconds = int(raw_value)
        except Exception:
            seconds = 30
        return max(0, seconds)

    def _group_access_mode(self) -> str:
        mode = self._normalize_str(self.config.get("group_access_mode", "off")).casefold()
        if mode not in {"off", "whitelist", "blacklist"}:
            return "off"
        return mode

    def _group_access_list(self) -> set[str]:
        return self._normalize_id_collection(self.config.get("group_access_list", []))

    def _gallery_rules(self) -> dict[str, dict[str, Any]]:
        raw_value = self.config.get("gallery_rules", [])
        parsed_value = self._parse_structured_config_value(raw_value)
        rules: dict[str, dict[str, Any]] = {}

        if isinstance(parsed_value, Mapping):
            if self._is_gallery_rule_mapping(parsed_value):
                self._append_gallery_rule(rules, parsed_value)
            else:
                for gallery_name, rule_payload in parsed_value.items():
                    if isinstance(rule_payload, Mapping):
                        rule_data = dict(rule_payload)
                        rule_data.setdefault("gallery", gallery_name)
                        self._append_gallery_rule(rules, rule_data)
        elif isinstance(parsed_value, list):
            for rule_payload in parsed_value:
                if isinstance(rule_payload, Mapping):
                    self._append_gallery_rule(rules, rule_payload)

        if rules:
            return rules

        for gallery_name in self._iter_config_list(self.config.get("draw_blacklist", [])):
            normalized_key = self._normalize_gallery_key(gallery_name)
            sanitized_name = self._sanitize_gallery_name(gallery_name)
            if not normalized_key or not sanitized_name:
                continue
            rules[normalized_key] = {
                "gallery": sanitized_name,
                "mode": "disabled",
                "groups": set(),
            }
        return rules

    def _check_group_access(self, event: AstrMessageEvent) -> str | None:
        group_id = self._current_group_id(event)
        if not group_id:
            return None

        mode = self._group_access_mode()
        if mode == "off":
            return None

        group_list = self._group_access_list()
        if mode == "whitelist" and group_id not in group_list:
            return "当前群不可用"
        if mode == "blacklist" and group_id in group_list:
            return "当前群不可用"
        return None

    def _check_gallery_draw_access(
        self, event: AstrMessageEvent, gallery_name: str
    ) -> str | None:
        group_id = self._current_group_id(event)
        if not group_id:
            return None

        rule = self._gallery_rules().get(self._normalize_gallery_key(gallery_name))
        if not rule:
            return None

        mode = self._normalize_str(rule.get("mode")).casefold()
        groups = rule.get("groups")
        if not isinstance(groups, set):
            groups = set()

        if mode == "disabled":
            return "该图库不可抽取"
        if mode == "allow_only_groups" and group_id not in groups:
            return "当前群不可抽取该图库"
        if mode == "deny_groups" and group_id in groups:
            return "当前群不可抽取该图库"
        return None

    def _append_gallery_rule(
        self, rules: dict[str, dict[str, Any]], rule_payload: Mapping[str, Any]
    ) -> None:
        gallery_name = self._sanitize_gallery_name(rule_payload.get("gallery"))
        if not gallery_name:
            return

        mode = self._normalize_str(rule_payload.get("mode")).casefold()
        if mode not in {"disabled", "allow_only_groups", "deny_groups"}:
            return

        normalized_key = self._normalize_gallery_key(gallery_name)
        if not normalized_key:
            return

        rules[normalized_key] = {
            "gallery": gallery_name,
            "mode": mode,
            "groups": self._normalize_id_collection(rule_payload.get("groups", [])),
        }

    def _is_gallery_rule_mapping(self, value: Mapping[str, Any]) -> bool:
        keys = {self._normalize_str(key).casefold() for key in value.keys()}
        return "gallery" in keys or "mode" in keys

    def _iter_config_list(self, value: Any) -> list[Any]:
        parsed_value = self._parse_structured_config_value(value)
        if isinstance(parsed_value, (list, tuple, set)):
            return list(parsed_value)
        if isinstance(parsed_value, str):
            text = parsed_value.strip()
            if not text:
                return []
            return [item for item in re.split(r"[\r\n,，]+", text) if item.strip()]
        return []

    def _normalize_id_collection(self, value: Any) -> set[str]:
        return {
            normalized
            for item in self._iter_config_list(value)
            for normalized in [self._normalize_str(item)]
            if normalized
        }

    def _parse_structured_config_value(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        text = value.strip()
        if not text:
            return []
        if text[:1] not in {"[", "{"}:
            return value

        try:
            return json.loads(text)
        except Exception:
            return []

    def _is_self_message(self, event: AstrMessageEvent) -> bool:
        try:
            return str(event.get_sender_id()) == str(event.get_self_id())
        except Exception:
            return False

    def _supports_onebot_actions(self, event: AstrMessageEvent) -> bool:
        return (
            self._normalize_str(event.get_platform_name()) == "aiocqhttp"
            and hasattr(event, "bot")
            and hasattr(getattr(event, "bot", None), "api")
        )

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if bool(event.is_admin()):
                return True
        except Exception:
            pass

        try:
            admins = self.context.get_config().get("admins_id", [])
        except Exception:
            admins = []
        return str(event.get_sender_id()) in {str(item) for item in admins}

    def _can_delete_record(
        self,
        event: AstrMessageEvent,
        image_record: Mapping[str, Any],
    ) -> bool:
        if self._is_admin(event):
            return True
        return self._normalize_str(image_record.get("added_by_id")) == self._normalize_str(
            event.get_sender_id()
        )

    def _current_group_id(self, event: AstrMessageEvent) -> str:
        group_id = self._normalize_str(event.get_group_id())
        if group_id == "0":
            return ""
        return group_id

    def _get_session_id(self, event: AstrMessageEvent) -> str:
        return self._normalize_str(
            getattr(event, "session_id", None)
            or getattr(getattr(event, "message_obj", None), "session_id", None)
            or self._current_group_id(event)
            or event.get_sender_id()
        )

    def _normalize_text(self, value: Any) -> str:
        text = self._normalize_str(value)
        return re.sub(r"\s+", " ", text).strip()

    def _sanitize_gallery_name(self, value: Any) -> str:
        cleaned = self._normalize_text(value)
        cleaned = re.sub(r'[<>:"/\\|?*]+', "_", cleaned)
        cleaned = cleaned.strip(". ")
        return cleaned[:64]

    def _normalize_gallery_key(self, value: Any) -> str:
        return self._sanitize_gallery_name(value).casefold()

    def _normalize_str(self, value: Any) -> str:
        if value is None:
            return ""
        try:
            return str(value).strip()
        except Exception:
            return ""

    def _coerce_segment_text(self, value: Any) -> str:
        if value is None:
            return ""
        try:
            return str(value).replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            return ""

    def _format_size(self, size_value: Any) -> str:
        try:
            size = float(size_value)
        except Exception:
            size = 0.0

        units = ["B", "KB", "MB", "GB"]
        for unit in units:
            if size < 1024 or unit == units[-1]:
                if unit == "B":
                    return f"{int(size)} {unit}"
                return f"{size:.2f} {unit}"
            size /= 1024
        return "0 B"

    def _format_datetime(self, value: Any) -> str:
        dt = self._parse_datetime(value)
        if not dt:
            return "未知"
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")

    def _parse_datetime(self, value: Any) -> datetime | None:
        text = self._normalize_str(value)
        if not text:
            return None
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None

    def _segment_media_kind(self, segment_type: str) -> str:
        normalized = self._normalize_str(segment_type).casefold()
        if normalized == "image":
            return "image"
        if normalized in {"record", "voice", "audio"}:
            return "voice"
        if normalized == "video":
            return "video"
        return ""

    def _component_media_kind(self, component: Any) -> str:
        raw_data = getattr(component, "raw_data", None)
        raw_type = ""
        if isinstance(raw_data, Mapping):
            raw_type = self._normalize_str(raw_data.get("type")).casefold()

        if isinstance(component, Image):
            return "image"

        component_name = component.__class__.__name__.casefold()
        if raw_type == "image" or "image" in component_name:
            return "image"
        if raw_type in {"record", "voice", "audio"} or any(
            token in component_name for token in ("record", "voice", "audio")
        ):
            return "voice"
        if raw_type == "video" or "video" in component_name:
            return "video"
        return ""

    def _resolve_supported_media_kind(self, source: str, media_kind: str) -> str:
        normalized_kind = self._normalize_str(media_kind).casefold() or "image"
        if normalized_kind == "image" and self._guess_extension_from_source(source, "image") == ".gif":
            return "gif"
        return normalized_kind

    def _extension_from_format(self, image_format: Any) -> str | None:
        mapping = {
            "JPEG": ".jpg",
            "JPG": ".jpg",
            "PNG": ".png",
            "GIF": ".gif",
            "WEBP": ".webp",
            "BMP": ".bmp",
        }
        normalized = self._normalize_str(image_format).upper()
        return mapping.get(normalized)

    def _guess_extension_from_source(self, source: str, media_kind: str = "") -> str:
        parsed = urlparse(source)
        suffix = Path(parsed.path).suffix.lower()

        image_suffixes = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
        voice_suffixes = {".amr", ".silk", ".ogg", ".wav", ".mp3", ".m4a", ".aac", ".flac"}
        video_suffixes = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}

        if suffix in image_suffixes | voice_suffixes | video_suffixes:
            return ".jpg" if suffix == ".jpeg" else suffix

        kind = self._normalize_str(media_kind).casefold()
        if kind == "gif":
            return ".gif"
        if kind == "voice":
            guessed_from_bytes = self._guess_audio_extension_from_source(source)
            if guessed_from_bytes:
                return guessed_from_bytes
            return ".amr"
        if kind == "video":
            return ".mp4"
        return ".bin"

    def _guess_audio_extension_from_source(self, source: str) -> str:
        lowered = self._normalize_str(source).casefold()
        for suffix in (".amr", ".silk", ".ogg", ".wav", ".mp3", ".m4a", ".aac", ".flac"):
            if suffix in lowered:
                return suffix
        return ""

    def _guess_uploaded_media_kind(self, source_name: str, content_type: str = "") -> str | None:
        normalized_content_type = (
            self._normalize_str(content_type).split(";", 1)[0].strip().casefold()
        )
        if normalized_content_type.startswith("image/"):
            return "image"
        if normalized_content_type.startswith("audio/"):
            return "voice"
        if normalized_content_type.startswith("video/"):
            return "video"

        suffix = Path(self._normalize_str(source_name)).suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}:
            return "image"
        if suffix in {".amr", ".silk", ".ogg", ".wav", ".mp3", ".m4a", ".aac", ".flac"}:
            return "voice"
        if suffix in {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}:
            return "video"
        return None

    def _extract_message_id(self, payload: Any) -> str | None:
        if not isinstance(payload, Mapping):
            return None
        if "message_id" in payload:
            return self._normalize_str(payload.get("message_id"))
        data = payload.get("data")
        if isinstance(data, Mapping) and "message_id" in data:
            return self._normalize_str(data.get("message_id"))
        return None

    def _coerce_onebot_id(self, value: Any) -> Any:
        text = self._normalize_str(value)
        if text.isdigit():
            try:
                return int(text)
            except Exception:
                return text
        return value
