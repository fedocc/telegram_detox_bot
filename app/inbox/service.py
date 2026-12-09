from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import math
import secrets
import time
import warnings
from collections import Counter, OrderedDict
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import delete
from telethon import utils
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChannelPublicGroupNaError,
    ChatIdInvalidError,
    FloodWaitError,
    PeerIdInvalidError,
    RPCError,
    UserIdInvalidError,
)
from telethon.tl import types as tl_types
from telethon.tl.functions.account import GetPrivacyRequest
from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest
from telethon.tl.functions.users import GetUsersRequest
from telethon.tl.types import (
    Channel,
    Chat,
    InputMessagesFilterPinned,
    InputPeerChannel,
    InputPeerChat,
    InputPeerUser,
    MessageEntityCustomEmoji,
    MessageEntityTextUrl,
    MessageEntityUrl,
    PeerChannel,
    User,
)

from app.db.tables import InboxSend
from app.inbox.avatars import AvatarCache
from app.inbox.bot_buttons import inline_keyboard
from app.inbox.content import content_preview, message_content
from app.inbox.errors import InboxError
from app.inbox.interactions import InteractionMixin
from app.inbox.library import SAVED_MESSAGES, LibraryChat, peer_type_for_marked_id
from app.inbox.push import WebPushService
from app.inbox.store import InboxStore
from app.services.attention import INBOX_TRIGGER_TYPES, classify_incoming
from app.services.mentions import has_exact_fedocc_mention
from app.telegram.mapper import display_name

MAX_IMAGE = 10 * 1024 * 1024
MAX_MEDIA = 256 * 1024 * 1024
MAX_CACHE = 256 * 1024 * 1024
INLINE_MEDIA_TYPES = frozenset({
    "image/jpeg", "image/png", "image/webp", "video/mp4", "video/webm",
    "audio/ogg", "audio/mpeg", "audio/mp4", "audio/wav",
})
LIBRARY_PAGE_SIZE = 50
SEARCH_PAGE_SIZE = 30
PIN_CACHE_SECONDS = 60
LIBRARY_WRITE_CACHE_SECONDS = 60
MEDIA_ALLOW_SECONDS = 120
PEER_RETRY_SECONDS = 60
PRESENCE_CACHE_SECONDS = 20
PRESENCE_AUDIENCES = {
    tl_types.PrivacyValueAllowAll: "everyone",
    tl_types.PrivacyValueAllowContacts: "contacts",
    tl_types.PrivacyValueDisallowAll: "private",
}
PEER_ERRORS = (
    PeerIdInvalidError,
    ChannelInvalidError,
    ChannelPrivateError,
    ChannelPublicGroupNaError,
    ChatIdInvalidError,
    UserIdInvalidError,
)
RESOLUTION_ERRORS = (ValueError, *PEER_ERRORS)
logger = logging.getLogger(__name__)
DIGEST_DIALOG_CONCURRENCY = 4
DIGEST_PAGE_SIZE = 100


class PeerRefreshUnavailable(Exception):
    """A transient Telegram failure, distinct from a completed no-match scan."""


def reply_preview_text(message) -> str:
    text = getattr(message, "raw_text", None)
    if text:
        return text[:500]
    system = service_message_text(message)
    if system:
        return system[:500]
    content = message_content(message)
    if content:
        return content_preview(content)[:500]
    for kind, label in (
        ("sticker", "Стикер"), ("photo", "Фото"), ("voice", "Голосовое"),
        ("audio", "Аудиофайл"), ("video_note", "Видеосообщение"), ("video", "Видео"),
    ):
        if getattr(message, kind, None):
            return label
    file = getattr(message, "file", None)
    return (getattr(file, "name", None) or "[Вложение]")[:500]


def message_preview_text(message, *, own=False) -> str:
    text = " ".join((getattr(message, "raw_text", None) or "").split())
    label = next((label for kind, label in (
        ("voice", "Голосовое сообщение"), ("video_note", "Кружок"),
        ("sticker", "Стикер"), ("gif", "GIF"), ("photo", "Фото"),
        ("audio", "Аудиофайл"), ("video", "Видео"), ("poll", "Опрос"),
        ("contact", "Контакт"), ("venue", "Место"), ("geo", "Геопозиция"),
    ) if getattr(message, kind, None)), None)
    file = getattr(message, "file", None)
    if label is None and file is not None:
        name = getattr(file, "name", None)
        label = f"Файл: {name}" if name else "Файл"
    if label:
        preview = f"{label}: {text}" if text else label
    else:
        preview = text or service_message_text(message) or (
            "Вложение" if getattr(message, "media", None) else "Сообщение")
    return (("Вы: " if own else "") + preview)[:500]


def _service_person(entity) -> str:
    if entity is None:
        return ""
    return " ".join(display_name(entity).split())[:160]


def _service_title(value) -> str:
    return " ".join(str(value or "").split())[:300]


def service_message_text(message) -> str | None:
    """Render Telegram service actions using only entities resolved with the message batch."""
    action = getattr(message, "action", None)
    if action is None:
        return None
    actor = _service_person(getattr(message, "sender", None))
    entities = [entity for entity in (getattr(message, "_action_entities", ()) or ())
                if entity is not None]
    people = [_service_person(entity) for entity in entities]
    people = [name for name in people if name]

    if isinstance(action, tl_types.MessageActionChatAddUser):
        ids = list(getattr(action, "users", ()) or ())
        if len(ids) == 1 and ids[0] == getattr(message, "sender_id", None):
            return f"{actor or (people[0] if people else 'Участник')} присоединился к группе"
        if people:
            noun = "участника" if len(people) == 1 else "участников"
            if actor:
                return f"{actor} добавил {noun}: {', '.join(people)}"
            return (f"Добавлен участник: {people[0]}" if len(people) == 1
                    else f"Добавлены участники: {', '.join(people)}")
        return f"{actor} добавил участника" if actor else "Добавлен участник"
    if isinstance(action, tl_types.MessageActionChatJoinedByLink):
        return f"{actor or 'Участник'} присоединился по ссылке"
    if isinstance(action, tl_types.MessageActionChatJoinedByRequest):
        return f"{actor or 'Участник'} присоединился по запросу"
    if isinstance(action, tl_types.MessageActionChatDeleteUser):
        target = people[0] if people else ""
        if getattr(action, "user_id", None) == getattr(message, "sender_id", None):
            return f"{target or actor or 'Участник'} покинул группу"
        if actor and target:
            return f"{actor} удалил участника: {target}"
        if target:
            return f"Участник удалён: {target}"
        return f"{actor} удалил участника" if actor else "Участник покинул группу"
    if isinstance(action, tl_types.MessageActionChatCreate):
        title = _service_title(action.title)
        return f"{actor or 'Создатель'} создал группу «{title}»" if title else "Группа создана"
    if isinstance(action, tl_types.MessageActionChannelCreate):
        title = _service_title(action.title)
        return f"{actor or 'Создатель'} создал канал «{title}»" if title else "Канал создан"
    if isinstance(action, tl_types.MessageActionChatEditTitle):
        title = _service_title(action.title)
        return (f"{actor} изменил название на «{title}»" if actor and title
                else f"Название группы изменено на «{title}»" if title
                else "Название группы изменено")
    if isinstance(action, tl_types.MessageActionChatEditPhoto):
        return f"{actor} изменил фото группы" if actor else "Фото группы изменено"
    if isinstance(action, tl_types.MessageActionChatDeletePhoto):
        return f"{actor} удалил фото группы" if actor else "Фото группы удалено"
    if isinstance(action, tl_types.MessageActionPinMessage):
        return f"{actor} закрепил сообщение" if actor else "Сообщение закреплено"
    if isinstance(action, tl_types.MessageActionChatMigrateTo):
        return "Группа преобразована в супергруппу"
    if isinstance(action, tl_types.MessageActionChannelMigrateFrom):
        return "История группы перенесена в супергруппу"
    if isinstance(action, tl_types.MessageActionTopicCreate):
        title = _service_title(action.title)
        return f"Создана тема «{title}»" if title else "Создана тема"
    if isinstance(action, tl_types.MessageActionTopicEdit):
        title = _service_title(getattr(action, "title", None))
        return f"Тема переименована в «{title}»" if title else "Настройки темы изменены"
    if isinstance(action, tl_types.MessageActionCustomAction):
        return _service_title(action.message) or "Системное событие"
    return "Системное событие"


def forum_thread(message):
    header = getattr(message, "reply_to", None)
    if header and getattr(header, "forum_topic", False):
        return header.reply_to_top_id or header.reply_to_msg_id or 1
    return 1


async def thread_context(message, chat, *, peer_type=None):
    # Telegram reply metadata is not a conversation identity in private dialogs.
    # Treating reply_to_top_id as a thread there causes a phantom projection and
    # makes Telethon issue messages.GetReplies against an InputPeerUser.
    if peer_type == "user" or isinstance(chat, User):
        return 0, False
    if getattr(chat, "forum", False):
        return forum_thread(message), True
    header = getattr(message, "reply_to", None)
    if header and getattr(header, "reply_to_top_id", None):
        return header.reply_to_top_id, False
    # Ordinary group replies remain peer-wide. Discussion replies are rooted in
    # the automatically forwarded channel post in the discussion group.
    parent = message
    for _ in range(12):
        forwarded = getattr(parent, "fwd_from", None)
        if forwarded and isinstance(getattr(forwarded, "from_id", None), PeerChannel):
            if getattr(forwarded, "channel_post", None):
                return parent.id, False
        if not getattr(parent, "reply_to_msg_id", None):
            break
        parent = await parent.get_reply_message()
        if parent is None:
            break
    return 0, False


def normalize_image(raw):
    if not raw or len(raw) > MAX_IMAGE:
        raise InboxError("Изображение должно быть не больше 10 МБ.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as picture:
                # The JPEG decoder can identify multi-picture JPEGs as MPO.
                # Pillow opens their primary photo first.
                if picture.format not in {"JPEG", "MPO", "PNG", "WEBP"}:
                    raise InboxError("Можно отправлять только JPEG, PNG и WebP.")
                if picture.format != "MPO" and getattr(picture, "n_frames", 1) != 1:
                    raise InboxError("Анимированные изображения не поддерживаются.")
                if picture.width * picture.height > 20_000_000:
                    raise InboxError("Изображение слишком большое: максимум 20 мегапикселей.")
                picture.load()
                picture = ImageOps.exif_transpose(picture)
                picture.thumbnail((2560, 2560))
                rgba = picture.convert("RGBA")
                background = Image.new("RGB", picture.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                output = io.BytesIO()
                background.save(output, format="JPEG", quality=90)
                output.seek(0)
                output.name = "image.jpg"
                return output
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        raise InboxError("Не удалось прочитать изображение.") from None


def conversation_json(row):
    return {name: getattr(row, name) for name in (
        "id", "title", "topic_title", "preview", "trigger_id", "activated_at", "opened_at",
        "latest_relevant_message_id", "last_seen_message_id", "unread_count",
    )} | {"thread_id": row.thread_id,
          "expires_at": row.expires_at if row.opened_at is not None else None}


def rich_text_segments(text, entities, custom_emoji=None):
    """Split Telegram UTF-16 entities without disturbing overlapping entity offsets."""
    if not text:
        return []
    encoded = text.encode("utf-16-le")
    spans = []
    for entity in entities or ():
        if not isinstance(entity, (MessageEntityTextUrl, MessageEntityUrl,
                                   MessageEntityCustomEmoji)):
            continue
        start, end = entity.offset * 2, (entity.offset + entity.length) * 2
        if start < 0 or end > len(encoded) or start >= end:
            continue
        try:
            label = encoded[start:end].decode("utf-16-le")
        except UnicodeDecodeError:
            continue
        if isinstance(entity, MessageEntityCustomEmoji):
            document_id = int(entity.document_id)
            detail = (custom_emoji or {}).get(document_id)
            spans.append((start, end, {"text": label, "custom_emoji": detail or {
                "document_id": str(document_id), "available": False,
            }}))
            continue
        url = entity.url if isinstance(entity, MessageEntityTextUrl) else label
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        spans.append((start, end, {"text": label, "url": url}))
    if not spans:
        return []
    boundaries = {0, len(encoded)}
    for start, end, _ in spans:
        boundaries.update((start, end))
    points = sorted(boundaries)
    segments = []
    for start, end in zip(points, points[1:], strict=False):
        try:
            label = encoded[start:end].decode("utf-16-le")
        except UnicodeDecodeError:
            return []
        segment = {"text": label}
        covering = [value for left, right, value in spans if left <= start and end <= right]
        emoji = next((value.get("custom_emoji") for value in covering
                      if value.get("custom_emoji") is not None), None)
        link = next((value.get("url") for value in covering if value.get("url")), None)
        if emoji is not None:
            segment["custom_emoji"] = emoji
        if link is not None:
            segment["url"] = link
        segments.append(segment)
    return segments


def safe_link_segments(text, entities):
    """Compatibility wrapper used by callers and tests."""
    return rich_text_segments(text, entities)


class InboxService(InteractionMixin):
    def __init__(self, client, factory, ignored, cache_dir, self_id, clock=time.time,
                 library=None, upload_max_mb=100, upload_concurrency=2,
                 upload_stale_hours=24, web_push_private_key="", web_push_subject="",
                 timezone="Europe/Moscow"):
        self.client = client
        self.store = InboxStore(factory, ignored, clock)
        self.store.clamp_existing_lifetimes()
        self.clock = clock
        self.self_id = self_id
        self.timezone = timezone
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.avatars = AvatarCache(client, self.cache_dir.parent / "avatar_cache", clock)
        self.snapshots = OrderedDict()
        self.history_lock = asyncio.Lock()
        self.presence_lock = asyncio.Lock()
        self.presence_cache = None
        self.presence_cached_until = 0.0
        self.action_lock = asyncio.Lock()
        self.media_lock = asyncio.Lock()
        self.stream_slots = asyncio.Semaphore(2)
        self.library = tuple(library or (SAVED_MESSAGES,))
        self.library_by_id = {row.id: row for row in self.library}
        self.store.seed_library(self.library)
        self.library_snapshots = OrderedDict()
        self.library_write_permissions = OrderedDict()
        self.pin_snapshots = OrderedDict()
        self.full_poll_results = OrderedDict()
        self.media_allowances = OrderedDict()
        self.dialog_tokens = OrderedDict()
        self.peer_failures = {}
        self.custom_emoji_documents = {}
        self.custom_emoji_failures = {}
        self.last_digest_report = None
        self.telegram_blocked_until = 0.0
        self.upload_max = upload_max_mb * 1024 * 1024
        self.upload_stale = upload_stale_hours * 3600
        self.upload_dir = self.cache_dir.parent / "outbox_tmp"
        self.upload_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.upload_slots = asyncio.Semaphore(upload_concurrency)
        self.push = WebPushService(
            factory, self.store, web_push_private_key, web_push_subject, clock=clock,
        )

    def require(self, key):
        row = self.store.get(key)
        if row is None:
            stored = self.store.get_any(key)
            if stored is not None and stored.quarantined_at is not None:
                raise InboxError("Разговор больше недоступен в Telegram.", 410)
            raise InboxError("Разговор закрыт или время активности истекло.", 404)
        return row

    @staticmethod
    def _input_identity(input_peer, marked_id, chat=None):
        access_hash = getattr(input_peer, "access_hash", None)
        if isinstance(input_peer, InputPeerUser) or isinstance(chat, User):
            peer_type = "user"
        elif isinstance(input_peer, InputPeerChannel) or isinstance(chat, Channel):
            peer_type = "channel"
        elif isinstance(input_peer, InputPeerChat) or isinstance(chat, Chat):
            peer_type = "chat"
        else:
            peer_type = peer_type_for_marked_id(marked_id)
            access_hash = access_hash if access_hash is not None else getattr(
                chat, "access_hash", None
            )
        return peer_type, str(int(marked_id)), access_hash

    async def _event_identity(self, event, chat):
        input_peer = None
        getter = getattr(event, "get_input_chat", None)
        if getter is not None:
            try:
                input_peer = await getter()
            except (RPCError, ValueError):
                input_peer = None
        return self._input_identity(input_peer, event.chat_id, chat)

    async def refresh_previews(self):
        # Recover only the latest preview of accessible chats after a server restart.
        # This does not open a conversation, acknowledge messages or create attention.
        for index, row in enumerate(self.store.active()):
            if index:
                await asyncio.sleep(3)
            row = self.store.get(row.id)
            if row is None:
                continue
            if str(row.peer_id) == "777000":
                self.store.update_preview(row.id, row.trigger_id, "Новый код Telegram")
                continue
            try:
                self._check_telegram_cooldown()
                async with asyncio.timeout(8):
                    messages = await self._peer_call(row, lambda peer, thread=row.thread_id:
                        self.client.get_messages(peer, limit=1, reply_to=thread or None))
                latest = max((m for m in messages if m), key=lambda m: m.id, default=None)
                current = self.store.get(row.id)
                if latest and current and await self.belongs(latest, current):
                    self.store.update_preview(row.id, latest.id, message_preview_text(
                        latest, own=bool(getattr(latest, "out", False))))
            except FloodWaitError as exc:
                self._flood_wait_error(exc)
                return
            except InboxError as exc:
                if exc.status == 429:
                    return
            except (RPCError, ValueError, OSError, TimeoutError):
                continue

    async def observe(self, event, *, trigger=None, sender_is_bot=False):
        if str(event.chat_id) in self.store.ignored():
            return
        for row in self.store.active():
            if str(row.peer_id) == str(event.chat_id) and await self.belongs(event.message, row):
                preview = ("Новый код Telegram" if str(event.chat_id) == "777000" else
                           message_preview_text(event.message,
                               own=event.out or event.sender_id == self.self_id))
                self.store.update_preview(row.id, event.id, preview)
        if event.out or event.sender_id == self.self_id:
            return
        source = self.store.library_source_for_peer(event.chat_id)
        # Bots remain excluded from ordinary Inbox/email, but an explicitly
        # selected Library bot still gets its one attention projection.
        if sender_is_bot and source is None and trigger != "telegram_code":
            return
        if trigger is None and source is None:
            trigger = await classify_incoming(event.message, self_id=self.self_id,
                                               text=event.raw_text, sender_id=event.sender_id)
        if source is None and trigger not in INBOX_TRIGGER_TYPES:
            return
        chat = await event.get_chat()
        peer_type, peer_id, access_hash = await self._event_identity(event, chat)
        if trigger == "telegram_code":
            thread, forum = 0, False
            reason = "telegram_code"
            title = "Telegram"
        elif source is not None:
            # A selected source has one peer-wide attention projection even when
            # the source itself is a forum with many topics.
            thread, forum = 0, False
            reason = trigger if trigger in INBOX_TRIGGER_TYPES else "library_message"
            title = source.display_title or display_name(chat)
        else:
            thread, forum = await thread_context(
                event.message, chat, peer_type=peer_type
            )
            reason = trigger
            title = display_name(chat)
        self.store.activate(
            peer_id=peer_id,
            peer_type=peer_type,
            access_hash=access_hash,
            thread_id=thread,
            is_forum=forum,
            title=title,
            trigger_id=event.id,
            preview=("Новый код Telegram" if trigger == "telegram_code"
                     else message_preview_text(event.message)),
            reason=reason,
            library_source_id=source.id if source else None,
            notifications_muted=bool(source and source.notifications_muted),
        )

    def _source_json(self, source):
        if isinstance(source, LibraryChat):
            return {
                "id": source.id,
                "title": source.title,
                "writable": self._source_writable(source),
                "notifications_muted": False,
                "allow_bot_write": False,
                "digest_excluded": False,
                "sort_order": 0,
                "is_bot": False,
            }
        return {
            "id": source.id,
            "title": source.display_title,
            "writable": self._source_writable(source),
            "notifications_muted": bool(source.notifications_muted),
            "allow_bot_write": bool(source.allow_bot_write),
            "digest_excluded": bool(source.digest_excluded),
            "sort_order": int(source.sort_order),
            "is_bot": bool(source.is_bot),
        }

    def library_json(self):
        persisted = self.store.library_sources(enabled_only=False)
        sources = [SAVED_MESSAGES, *(row for row in persisted if row.library_enabled)]
        known_ids = {SAVED_MESSAGES.id, *(row.id for row in persisted)}
        known_peers = {(row.peer_type, str(row.peer_id)) for row in persisted}
        # Backward compatibility for callers that replace ``service.library``
        # directly in tests or small integrations.  A persisted disabled source
        # is authoritative and must never be resurrected by the old static list.
        sources.extend(
            row for row in self.library
            if row.id not in known_ids
            and (
                peer_type_for_marked_id(row.peer_id), str(row.peer_id)
            ) not in known_peers
        )
        return [self._source_json(row) for row in sources]

    def _manual_source_json(self, source):
        access_until = float(source.manual_access_until or 0)
        return {
            "id": source.id,
            "title": source.display_title,
            "writable": True,
            "access_until": access_until if access_until > self.clock() else None,
        }

    def manual_open_status(self):
        return self.store.manual_open_status(self.timezone)

    def manual_write_source(self, source_id, *, require_access=False):
        source = self.store.manual_write_source(source_id, require_access=require_access)
        if source is None:
            message = ("Срок ручного доступа истёк. Повторное открытие доступно завтра."
                       if require_access else "Чат для ручного открытия не найден.")
            raise InboxError(message, 403 if require_access else 404)
        return source

    def library_source(self, source_id):
        if source_id == SAVED_MESSAGES.id:
            return SAVED_MESSAGES
        persisted = self.store.library_source(source_id, enabled_only=False)
        if persisted is not None:
            if not persisted.library_enabled:
                raise InboxError("Раздел библиотеки не найден.", 404)
            return persisted
        source = self.library_by_id.get(source_id)
        if source is not None and self.store.library_source_for_peer(
            source.peer_id, enabled_only=False
        ) is not None:
            # The DB preference (including a disabled preference) wins over the
            # compatibility-only static object even if their opaque IDs differ.
            source = None
        if source is None:
            raise InboxError("Раздел библиотеки не найден.", 404)
        return source

    @staticmethod
    def _source_title(source):
        return source.title if isinstance(source, LibraryChat) else source.display_title

    @staticmethod
    def _source_peer_type(source):
        return getattr(source, "peer_type", None) or peer_type_for_marked_id(source.peer_id)

    def _library_write_enabled(self, source):
        if source.id == SAVED_MESSAGES.id:
            return True
        if not getattr(source, "library_enabled", True):
            return False
        if str(source.peer_id) in {str(self.self_id), "777000"}:
            return False
        return not getattr(source, "is_bot", False) or bool(source.allow_bot_write)

    def _source_writable(self, source):
        if source.id == SAVED_MESSAGES.id:
            return True
        if not self._library_write_enabled(source):
            return False
        cached = self.library_write_permissions.get(source.id)
        if cached and self.clock() - cached[0] < LIBRARY_WRITE_CACHE_SECONDS:
            return cached[1]
        # Users and basic groups are known locally. A marked channel ID can
        # represent either a broadcast channel or a supergroup: resolve it first.
        return self._source_peer_type(source) in {"user", "chat"}

    @staticmethod
    def _library_entity_writable(entity, peer_type, permissions=None):
        if entity is None or any(getattr(entity, flag, False) for flag in (
            "deactivated", "deleted", "left", "is_self",
        )):
            return False
        if peer_type == "channel" and (
            getattr(entity, "broadcast", False)
            or not (getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False))
        ):
            return False
        if peer_type == "user":
            return True
        if peer_type not in {"chat", "channel"} or getattr(permissions, "has_left", False):
            return False
        participant = getattr(permissions, "participant", None)
        for rights in (getattr(entity, "banned_rights", None),
                       getattr(participant, "banned_rights", None)):
            if any(getattr(rights, flag, False) for flag in (
                "view_messages", "send_messages", "send_plain",
            )):
                return False
        admin = bool(getattr(entity, "creator", False)
                     or getattr(entity, "admin_rights", None)
                     or getattr(permissions, "is_admin", False))
        if admin:
            return True
        if getattr(entity, "gigagroup", False):
            return False
        defaults = getattr(entity, "default_banned_rights", None)
        return not any(getattr(defaults, flag, False) for flag in (
            "view_messages", "send_messages", "send_plain",
        ))

    async def _refresh_library_write(self, source, *, force=False, strict=False):
        if source.id == SAVED_MESSAGES.id:
            return True
        if not self._library_write_enabled(source):
            return False
        cached = self.library_write_permissions.get(source.id)
        if not force and cached and self.clock() - cached[0] < LIBRARY_WRITE_CACHE_SECONDS:
            return cached[1]
        peer_type = self._source_peer_type(source)
        getter = getattr(self.client, "get_entity", None)
        try:
            if getter is None:
                # Compatibility for local fixtures and lightweight clients.
                writable = peer_type in {"user", "chat"}
            else:
                entity = await self._peer_call(source, getter)
                permissions = None
                group = peer_type == "chat" or (peer_type == "channel" and (
                    getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False)
                ))
                get_permissions = getattr(self.client, "get_permissions", None)
                if group and get_permissions is not None:
                    permissions = await self._peer_call(
                        source, lambda peer: get_permissions(peer, "me")
                    )
                writable = self._library_entity_writable(entity, peer_type, permissions)
                if getattr(entity, "bot", False) and not getattr(source, "allow_bot_write", False):
                    writable = False
        except InboxError:
            if strict:
                raise
            return False
        except (RPCError, ValueError, OSError, TimeoutError):
            if strict:
                raise InboxError(
                    "Не удалось проверить права отправки. Черновик сохранён.", 503
                ) from None
            return False
        self.library_write_permissions[source.id] = (self.clock(), writable)
        self.library_write_permissions.move_to_end(source.id)
        while len(self.library_write_permissions) > 256:
            self.library_write_permissions.popitem(last=False)
        return writable

    async def _require_library_write(self, source):
        if not await self._refresh_library_write(source, force=True, strict=True):
            raise InboxError("Этот чат доступен только для чтения.", 403)

    def _flood_wait_error(self, exc=None):
        if exc is not None:
            seconds = max(1, int(getattr(exc, "seconds", 1) or 1))
            self.telegram_blocked_until = max(
                self.telegram_blocked_until, self.clock() + seconds
            )
        remaining = max(1, math.ceil(self.telegram_blocked_until - self.clock()))
        return InboxError(
            "Telegram временно ограничил запрос. Повторите позже.",
            429,
            retry_after=remaining,
        )

    def _check_telegram_cooldown(self):
        if self.clock() < self.telegram_blocked_until:
            raise self._flood_wait_error()

    async def account_presence(self):
        async with self.presence_lock:
            if not self.client.is_connected():
                return {"status": "unavailable"}
            self._check_telegram_cooldown()
            if self.clock() < self.presence_cached_until:
                return self.presence_cache

            try:
                async with asyncio.timeout(8):
                    privacy = await self.client(
                        GetPrivacyRequest(tl_types.InputPrivacyKeyStatusTimestamp()),
                        flood_sleep_threshold=0,
                    )
                    # The baseline audience excludes per-user and group exceptions.
                    audience = next((
                        PRESENCE_AUDIENCES[type(rule)]
                        for rule in privacy.rules if type(rule) in PRESENCE_AUDIENCES
                    ), "private")
                    if audience == "private":
                        presence = {"status": "hidden"}
                    else:
                        users = await self.client(
                            GetUsersRequest([tl_types.InputUserSelf()]), flood_sleep_threshold=0,
                        )
                        status = getattr(users[0], "status", None) if users else None
                        presence = {"status": "unavailable", "audience": audience}
                        if (isinstance(status, tl_types.UserStatusOffline)
                                and 0 < status.was_online.timestamp() <= self.clock()):
                            presence.update(
                                status="offline", last_seen=status.was_online.isoformat()
                            )
                        elif (isinstance(status, tl_types.UserStatusOnline)
                                and status.expires.timestamp() > self.clock()):
                            presence.update(status="online", expires=status.expires.timestamp())
                        elif isinstance(status, tl_types.UserStatusRecently):
                            presence.update(status="recently")
                        elif isinstance(status, tl_types.UserStatusLastWeek):
                            presence.update(status="last_week")
                        elif isinstance(status, tl_types.UserStatusLastMonth):
                            presence.update(status="last_month")
            except FloodWaitError as exc:
                raise self._flood_wait_error(exc) from None
            except (TimeoutError, RPCError, OSError):
                presence = {"status": "unavailable"}

            self.presence_cache = presence
            self.presence_cached_until = min(
                self.clock() + PRESENCE_CACHE_SECONDS, presence.get("expires", math.inf)
            )
            return presence

    async def _refresh_peer(self, peer_type, peer_id):
        failure_key = (peer_type, str(peer_id))
        failed_at = self.peer_failures.get(failure_key)
        if failed_at is not None and self.clock() - failed_at < PEER_RETRY_SECONDS:
            raise ValueError("peer resolution is temporarily quarantined")
        iterator = getattr(self.client, "iter_dialogs", None)
        if iterator is None:
            self.peer_failures[failure_key] = self.clock()
            raise ValueError("dialog resolution is unavailable")
        try:
            async for dialog in iterator(limit=200):
                if str(int(dialog.id)) != str(int(peer_id)):
                    continue
                input_peer = getattr(dialog, "input_entity", None)
                entity = getattr(dialog, "entity", None)
                resolved_type, marked, access_hash = self._input_identity(
                    input_peer, dialog.id, entity
                )
                self.store.remember_peer(
                    resolved_type,
                    marked,
                    access_hash,
                    title=getattr(dialog, "name", None) or display_name(entity),
                    is_bot=bool(getattr(entity, "bot", False)),
                )
                self.peer_failures.pop(failure_key, None)
                return input_peer or int(marked)
        except FloodWaitError:
            raise
        except RPCError as exc:
            raise PeerRefreshUnavailable("dialog resolution failed") from exc
        self.peer_failures[failure_key] = self.clock()
        raise ValueError("peer is no longer present in dialogs")

    async def _resolve_peer(self, target, *, force=False):
        if isinstance(target, LibraryChat) and target.peer_id == "me":
            return "me"
        peer_type = getattr(target, "peer_type", None) or peer_type_for_marked_id(
            target.peer_id
        )
        peer_id = str(int(target.peer_id))
        access_hash = getattr(target, "access_hash", None)
        if force:
            return await self._refresh_peer(peer_type, peer_id)
        resolver = getattr(self.client, "get_input_entity", None)
        if resolver is None:
            # Small fake clients and legacy adapters accept marked integer IDs.
            return int(peer_id)
        raw_id, _ = utils.resolve_id(int(peer_id))
        if peer_type == "chat":
            return InputPeerChat(raw_id)
        if access_hash is not None:
            if peer_type == "user":
                return InputPeerUser(raw_id, int(access_hash))
            if peer_type == "channel":
                return InputPeerChannel(raw_id, int(access_hash))
        try:
            return await resolver(int(peer_id))
        except RESOLUTION_ERRORS:
            return await self._refresh_peer(peer_type, peer_id)

    async def _peer_call(self, target, operation, *, quarantine_key=None):
        def gone():
            if quarantine_key:
                self.store.quarantine(quarantine_key, "invalid_peer")
                self.snapshots.pop(quarantine_key, None)
            return InboxError("Источник больше недоступен в Telegram.", 410)

        self._check_telegram_cooldown()
        try:
            peer = await self._resolve_peer(target)
        except FloodWaitError as exc:
            raise self._flood_wait_error(exc) from None
        except PeerRefreshUnavailable:
            raise InboxError("Telegram временно недоступен. Повторите позже.", 503) from None
        except RESOLUTION_ERRORS:
            try:
                peer = await self._resolve_peer(target, force=True)
            except FloodWaitError as exc:
                raise self._flood_wait_error(exc) from None
            except PeerRefreshUnavailable:
                raise InboxError(
                    "Telegram временно недоступен. Повторите позже.", 503
                ) from None
            except RESOLUTION_ERRORS:
                raise gone() from None
        try:
            return await operation(peer)
        except FloodWaitError as exc:
            raise self._flood_wait_error(exc) from None
        except PEER_ERRORS:
            try:
                peer = await self._resolve_peer(target, force=True)
            except FloodWaitError as exc:
                raise self._flood_wait_error(exc) from None
            except PeerRefreshUnavailable:
                raise InboxError(
                    "Telegram временно недоступен. Повторите позже.", 503
                ) from None
            except RESOLUTION_ERRORS:
                raise gone() from None
            try:
                return await operation(peer)
            except FloodWaitError as exc:
                raise self._flood_wait_error(exc) from None
            except PEER_ERRORS:
                raise gone() from None

    async def serialize_library(self, message, source_id, by_id, *, scope="library"):
        if isinstance(getattr(message, "media", None), tl_types.MessageMediaPoll):
            await self.complete_poll(self.interaction_target(scope, source_id), message)
        row = type("LibraryRow", (), {"id": source_id, "is_forum": False,
                                      "thread_id": 0})()
        result = await self.serialize(message, row, by_id)
        if result and result["media"]:
            result["media"]["url"] = f"/api/{scope}/{source_id}/media/{message.id}"
        return result

    async def serialize_many(
        self, messages, row, by_id, *, source_id=None, source_scope="library",
    ):
        await self._resolve_custom_emoji(messages)
        result = []
        for message in messages:
            item = (await self.serialize_library(
                message, source_id, by_id, scope=source_scope,
            )
                    if source_id is not None else await self.serialize(message, row, by_id))
            if item is not None:
                result.append(item)
        return result

    async def _resolve_custom_emoji(self, messages):
        ids = {int(entity.document_id) for message in messages
               for entity in (getattr(message, "entities", None) or ())
               if isinstance(entity, MessageEntityCustomEmoji)}
        ids.update(
            int(reaction.document_id)
            for message in messages
            for result in (getattr(getattr(message, "reactions", None), "results", None) or ())
            if isinstance((reaction := getattr(result, "reaction", None)),
                          tl_types.ReactionCustomEmoji)
        )
        now = self.clock()
        unknown = sorted(value for value in ids
                         if value not in self.custom_emoji_documents
                         and self.custom_emoji_failures.get(value, 0) <= now)
        if not unknown:
            return
        try:
            documents = await self.client(GetCustomEmojiDocumentsRequest(unknown))
        except (RPCError, ValueError, TypeError):
            for value in unknown:
                self.custom_emoji_failures[value] = now + 300
            return
        found = {int(document.id): document for document in documents}
        self.custom_emoji_documents.update(found)
        for value in unknown:
            if value not in found:
                self.custom_emoji_failures[value] = now + 300

    def _custom_emoji_payloads(self, entities):
        result = {}
        for entity in entities or ():
            if not isinstance(entity, MessageEntityCustomEmoji):
                continue
            document_id = int(entity.document_id)
            document = self.custom_emoji_documents.get(document_id)
            if document is None:
                continue
            mime = (getattr(document, "mime_type", "") or "").lower()
            if mime.startswith("image/"):
                kind = "static"
            elif mime == "video/webm":
                kind = "video"
            elif mime == "application/x-tgsticker":
                kind = "animated"
            else:
                kind = "unsupported"
            attribute = next((item for item in getattr(document, "attributes", ())
                              if isinstance(item, tl_types.DocumentAttributeCustomEmoji)), None)
            size = int(getattr(document, "size", 0) or 0)
            result[document_id] = {
                "document_id": str(document_id), "format": kind,
                "available": bool(size and size <= MAX_MEDIA and kind != "unsupported"),
                "text_color": bool(getattr(attribute, "text_color", False)),
                "url": f"/api/custom-emoji/{document_id}",
            }
        return result

    def _reaction_payloads(self, message):
        output = []
        results = getattr(getattr(message, "reactions", None), "results", None) or ()
        for result in results:
            count = int(getattr(result, "count", 0) or 0)
            if count <= 0:
                continue
            reaction = getattr(result, "reaction", None)
            if isinstance(reaction, tl_types.ReactionEmoji):
                output.append({"type": "emoji", "emoji": reaction.emoticon, "count": count})
            elif isinstance(reaction, tl_types.ReactionCustomEmoji):
                document_id = int(reaction.document_id)
                custom = self._custom_emoji_payloads((
                    MessageEntityCustomEmoji(0, 1, document_id),
                )).get(document_id, {
                    "document_id": str(document_id), "format": "unsupported",
                    "available": False, "text_color": False,
                    "url": f"/api/custom-emoji/{document_id}",
                })
                output.append({
                    "type": "custom", "emoji": "◉", "count": count,
                    "document_id": str(document_id), "custom_emoji": custom,
                })
            elif ((paid_type := getattr(tl_types, "ReactionPaid", None)) is not None
                  and isinstance(reaction, paid_type)):
                output.append({"type": "paid", "emoji": "⭐", "count": count})
            else:
                output.append({"type": "unknown", "emoji": "◉", "count": count})
            if getattr(result, "chosen_order", None) is not None:
                output[-1]["chosen"] = True
        return output

    async def library_history(self, source_id, before=None):
        source = self.library_source(source_id)
        if before is not None and (not isinstance(before, int) or before <= 0):
            raise InboxError("Некорректный cursor.")
        key = (source_id, before or 0)
        snapshot = self.library_snapshots.get(key)
        if snapshot and self.clock() - snapshot["fetched"] < 2:
            return snapshot["payload"]
        options = {"limit": LIBRARY_PAGE_SIZE + 1}
        if before:
            options["offset_id"] = before
        fetched = list(await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, **options)
        ))
        has_older = len(fetched) > LIBRARY_PAGE_SIZE
        fetched = fetched[:LIBRARY_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        await self._refresh_library_write(source)
        payload = {
            "source": self._source_json(source),
            "messages": await self.serialize_many(
                fetched, None, by_id, source_id=source_id
            ),
            "next_before": min(by_id) if has_older and by_id else None,
        }
        self.library_snapshots[key] = {"fetched": self.clock(), "messages": by_id,
                                       "payload": payload}
        self.library_snapshots.move_to_end(key)
        while len(self.library_snapshots) > 40:
            self.library_snapshots.popitem(last=False)
        return payload

    async def digest_rows(self, start, end):
        """Collect the digest window from non-private information dialogs only."""
        iterator = getattr(self.client, "iter_dialogs", None)
        if iterator is None:
            raise InboxError("Список Telegram-чатов сейчас недоступен.", 503)
        ignored = {str(value) for value in self.store.ignored()}
        library = {
            row.peer_id: row for row in self.store.library_sources(enabled_only=False)
        }
        stats = {
            "total_dialogs": 0, "included_groups": 0, "included_channels": 0,
            "included_bots": 0, "excluded_human_dms": 0, "ignored": 0,
            "unavailable": 0, "redactions": 0,
        }
        sources, seen_peers = [], set()
        try:
            async for dialog in iterator(limit=None):
                stats["total_dialogs"] += 1
                entity = getattr(dialog, "entity", None)
                if entity is None:
                    continue
                peer_type, marked, access_hash = self._input_identity(
                    getattr(dialog, "input_entity", None), dialog.id, entity,
                )
                marked = str(marked)
                seen_peers.add(marked)
                selected = library.get(marked)
                title = (getattr(dialog, "name", None) or display_name(entity)).strip()[:512]
                if marked in ignored:
                    stats["ignored"] += 1
                    continue
                if marked == "777000":
                    # Authentication codes never enter Morning Digest or Gemini context.
                    continue
                is_self = bool(getattr(entity, "is_self", False)) or (
                    peer_type == "user" and str(getattr(entity, "id", "")) == str(self.self_id)
                )
                is_bot = peer_type == "user" and bool(getattr(entity, "bot", False))
                unavailable = bool(getattr(entity, "deactivated", False)) or bool(
                    peer_type == "channel" and getattr(entity, "left", False)
                )
                if unavailable:
                    stats["unavailable"] += 1
                    if selected and selected.library_enabled:
                        self._disable_dead_library_source(selected, peer_type, title)
                    continue
                if peer_type == "user" and (is_self or not is_bot):
                    if not is_self:
                        stats["excluded_human_dms"] += 1
                    continue
                if peer_type == "chat":
                    source_type = "group"
                    stats["included_groups"] += 1
                elif peer_type == "channel":
                    source_type = "group" if bool(
                        getattr(entity, "megagroup", False)
                        or getattr(entity, "gigagroup", False)
                    ) else "channel"
                    stats[f"included_{source_type}s"] += 1
                elif is_bot:
                    source_type = "bot"
                    stats["included_bots"] += 1
                else:
                    continue
                opaque_id = selected.id if selected else "d" + hashlib.sha256(
                    f"{peer_type}:{marked}".encode()
                ).hexdigest()[:20]
                sources.append(SimpleNamespace(
                    id=opaque_id, peer_type=peer_type, peer_id=marked,
                    access_hash=access_hash, display_title=title,
                    input_entity=getattr(dialog, "input_entity", None),
                    source_type=source_type, library_source=selected,
                ))
        except FloodWaitError as exc:
            raise self._flood_wait_error(exc) from None
        except RPCError:
            raise InboxError("Telegram временно недоступен. Повторите позже.", 503) from None

        semaphore = asyncio.Semaphore(DIGEST_DIALOG_CONCURRENCY)

        async def fetch(source):
            async with semaphore:
                return await self._digest_source_rows(source, start, end, stats)

        async def reconcile_missing(source):
            if source.peer_id in seen_peers or not source.library_enabled:
                return
            async with semaphore:
                try:
                    await self._peer_call(
                        source, lambda peer: self.client.get_messages(peer, limit=1),
                    )
                except InboxError as exc:
                    if exc.status != 410:
                        raise
                    stats["unavailable"] += 1
                    self._disable_dead_library_source(
                        source, source.peer_type, source.display_title,
                    )

        results = await asyncio.gather(
            *(fetch(source) for source in sources),
            *(reconcile_missing(source) for source in library.values()),
        )
        rows = [row for result in results if result for row in result]
        self.last_digest_report = stats
        return rows

    def _disable_dead_library_source(self, source, source_type, title):
        self.store.update_library_source(source.id, library_enabled=False)
        self.library_snapshots.clear()
        self.pin_snapshots.clear()
        self.media_allowances.clear()
        safe_title = " ".join(str(title or "").split())[:80]
        logger.warning(
            "digest source skipped source_type=%s title=%s reason=unavailable",
            source_type, safe_title,
        )

    async def _digest_source_rows(self, source, start, end, stats):
        rows, offset_id = [], None
        try:
            while True:
                options = {"limit": DIGEST_PAGE_SIZE}
                if offset_id is None:
                    options["offset_date"] = end
                else:
                    options["offset_id"] = offset_id
                messages = list(await self._peer_call(
                    source, lambda peer, request=options: self.client.get_messages(
                        peer, **request
                    ),
                ))
                if not messages:
                    break
                oldest = None
                for message in messages:
                    try:
                        date = getattr(message, "date", None)
                        if date is None:
                            continue
                        if date.tzinfo is None:
                            date = date.replace(tzinfo=end.tzinfo)
                        oldest = date if oldest is None else min(oldest, date)
                        if not (start < date <= end):
                            continue
                        raw_text = getattr(message, "raw_text", None) or ""
                        forwarded = getattr(message, "fwd_from", None)
                        origin = getattr(forwarded, "from_id", None) if forwarded else None
                        original_id = (
                            getattr(forwarded, "channel_post", None) if forwarded else None
                        )
                        rows.append({
                            "source_id": source.id,
                            "source_peer": {"peer_type": source.peer_type,
                                "peer_id": source.peer_id, "access_hash": source.access_hash,
                                "display_title": source.display_title},
                            "source_title": source.display_title,
                            "message_id": int(message.id),
                            "timestamp": date.isoformat(),
                            "text": raw_text,
                            "caption": raw_text if getattr(message, "file", None) else "",
                            "service": getattr(message, "action", None) is not None,
                            "sticker_only": bool(
                                getattr(message, "sticker", None) and not raw_text
                            ),
                            "forward_identity": (
                                f"{origin!s}:{original_id}" if origin is not None
                                and original_id is not None else None
                            ),
                        })
                    except (AttributeError, TypeError, ValueError, OverflowError):
                        continue
                if len(messages) < DIGEST_PAGE_SIZE or (oldest is not None and oldest <= start):
                    break
                next_offset = min(int(message.id) for message in messages)
                if next_offset == offset_id:
                    break
                offset_id = next_offset
        except InboxError as exc:
            if exc.status != 410:
                raise
            stats["unavailable"] += 1
            stats[f"included_{source.source_type}s"] -= 1
            if source.library_source and source.library_source.library_enabled:
                self._disable_dead_library_source(
                    source.library_source, source.source_type, source.display_title,
                )
            else:
                logger.warning(
                    "digest source skipped source_type=%s title=%s reason=unavailable",
                    source.source_type, " ".join(source.display_title.split())[:80],
                )
        return rows

    async def library_dialogs(self, query=""):
        """Load Telegram dialogs only for an explicit management request.

        The browser receives short-lived opaque tokens, never peer IDs or hashes.
        """
        if not isinstance(query, str) or len(query) > 100:
            raise InboxError("Некорректный поиск чатов.")
        self._check_telegram_cooldown()
        iterator = getattr(self.client, "iter_dialogs", None)
        if iterator is None:
            raise InboxError("Список чатов сейчас недоступен.", 503)
        self.dialog_tokens.clear()
        existing = {
            row.peer_id: row for row in self.store.library_sources(enabled_only=False)
        }
        needle = query.strip().casefold()
        dialogs = []
        try:
            async for dialog in iterator(limit=200):
                entity = getattr(dialog, "entity", None)
                if entity is None or getattr(entity, "id", None) == self.self_id:
                    continue
                title = (getattr(dialog, "name", None) or display_name(entity)).strip()
                if needle and needle not in title.casefold():
                    continue
                input_peer = getattr(dialog, "input_entity", None)
                peer_type, marked, access_hash = self._input_identity(
                    input_peer, dialog.id, entity
                )
                if peer_type not in {"user", "chat", "channel"}:
                    continue
                token = secrets.token_urlsafe(24)
                selected = existing.get(marked)
                candidate = {
                    "purpose": "library",
                    "peer_type": peer_type,
                    "peer_id": marked,
                    "access_hash": access_hash,
                    "display_title": title[:512],
                    "is_bot": bool(getattr(entity, "bot", False)),
                    "can_write": self._entity_can_write(entity, peer_type),
                    "source_id": selected.id if selected else None,
                    "expires": self.clock() + 300,
                }
                self.dialog_tokens[token] = candidate
                dialogs.append({
                    "token": token,
                    "source_id": selected.id if selected else None,
                    "title": candidate["display_title"],
                    "is_bot": candidate["is_bot"],
                    "selected": bool(selected and selected.library_enabled),
                    "notifications_muted": bool(
                        selected and selected.notifications_muted
                    ),
                    "allow_bot_write": bool(selected and selected.allow_bot_write),
                    "digest_excluded": bool(selected and selected.digest_excluded),
                    "sort_order": int(selected.sort_order) if selected else None,
                })
        except FloodWaitError as exc:
            raise self._flood_wait_error(exc) from None
        except RPCError:
            raise InboxError("Не удалось загрузить список Telegram-чатов.", 503) from None
        return {"dialogs": dialogs}

    async def manual_open_dialogs(self, query=""):
        status = self.manual_open_status()
        if status["remaining"] == 0:
            return {"dialogs": [], "quota": status}
        if not isinstance(query, str) or len(query) > 100:
            raise InboxError("Некорректный поиск чатов.")
        contacts = await self._telegram_contacts()
        payload = await self.library_dialogs(query)
        ignored = {str(value) for value in self.store.ignored()} | {"777000", str(self.self_id)}
        candidates = {}
        for row in payload["dialogs"]:
            candidate = self.dialog_tokens.get(row["token"])
            if candidate is None:
                continue
            peer_id = str(candidate["peer_id"])
            if peer_id not in ignored and candidate["can_write"]:
                candidates[peer_id] = candidate

        needle = query.strip().casefold()
        usernames = {}
        for user in contacts:
            peer_id = str(user.id)
            if peer_id in ignored or not self._entity_can_write(user, "user"):
                continue
            usernames[peer_id] = getattr(user, "username", None)
            title = display_name(user).strip()
            if peer_id in candidates or needle and needle not in title.casefold():
                continue
            candidates[peer_id] = {
                "peer_type": "user", "peer_id": peer_id,
                "access_hash": getattr(user, "access_hash", None),
                "display_title": title[:512], "is_bot": bool(getattr(user, "bot", False)),
            }

        title_counts = Counter(item["display_title"].casefold() for item in candidates.values())
        expires = self.clock() + 300
        dialogs = []
        for peer_id, candidate in candidates.items():
            token = secrets.token_urlsafe(24)
            self.dialog_tokens[token] = {**candidate, "purpose": "manual_open", "expires": expires}
            title = candidate["display_title"]
            username = usernames.get(peer_id)
            if username and title_counts[title.casefold()] > 1:
                title = f"{title} (@{username})"
            dialogs.append({
                "token": token,
                "title": title,
                "is_bot": candidate["is_bot"],
            })
        return {"dialogs": dialogs, "quota": status}

    async def _verify_source_bot(self, source):
        if isinstance(source, LibraryChat):
            return False
        getter = getattr(self.client, "get_entity", None)
        if getter is None:
            return bool(source.is_bot)
        try:
            entity = await self._peer_call(source, lambda peer: getter(peer))
        except InboxError:
            raise
        is_bot = isinstance(entity, User) and bool(getattr(entity, "bot", False))
        self.store.remember_peer(
            source.peer_type,
            source.peer_id,
            getattr(entity, "access_hash", source.access_hash),
            title=display_name(entity),
            is_bot=is_bot,
        )
        return is_bot

    @staticmethod
    def _entity_can_write(entity, peer_type):
        if entity is None or getattr(entity, "deactivated", False):
            return False
        banned = getattr(entity, "banned_rights", None)
        if bool(getattr(banned, "send_messages", False)
                or getattr(banned, "send_plain", False)):
            return False
        if peer_type == "user":
            return not bool(getattr(entity, "is_self", False) or getattr(entity, "deleted", False))
        if peer_type == "chat":
            return not bool(getattr(entity, "left", False))
        if peer_type != "channel" or getattr(entity, "left", False):
            return False
        if getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False):
            return True
        rights = getattr(entity, "admin_rights", None)
        return bool(getattr(entity, "creator", False) or getattr(rights, "post_messages", False))

    async def _verify_manual_write(self, source):
        try:
            entity = await self._peer_call(
                source, lambda peer: self.client.get_entity(peer)
            )
        except AttributeError:
            return source.peer_type in {"user", "chat"}
        if not self._entity_can_write(entity, source.peer_type):
            return False
        if source.peer_type == "user":
            return str(getattr(entity, "id", "")) != str(self.self_id)
        get_permissions = getattr(self.client, "get_permissions", None)
        if get_permissions is None:
            return True
        permissions = await self._peer_call(
            source, lambda peer: get_permissions(peer, "me")
        )
        if getattr(permissions, "is_banned", False):
            return False
        allowed = getattr(permissions, "send_messages", None)
        return allowed is not False

    async def update_library(self, identifier, preferences=None, **changes):
        async with self.action_lock:
            return await self._update_library(identifier, preferences, **changes)

    async def _update_library(self, identifier, preferences=None, **changes):
        if preferences is not None:
            if not isinstance(preferences, dict):
                raise InboxError("Некорректные настройки библиотеки.")
            changes = {**preferences, **changes}
        allowed = {
            "library_enabled", "sort_order", "notifications_muted",
            "allow_bot_write", "digest_excluded",
        }
        if set(changes) - allowed:
            raise InboxError("Некорректные настройки библиотеки.")
        for key in allowed - {"sort_order"}:
            if key in changes and not isinstance(changes[key], bool):
                raise InboxError("Некорректные настройки библиотеки.")
        if "sort_order" in changes and (
            not isinstance(changes["sort_order"], int)
            or not 0 <= changes["sort_order"] <= 10_000
        ):
            raise InboxError("Некорректный порядок библиотеки.")

        source = self.store.library_source(identifier, enabled_only=False)
        candidate = self.dialog_tokens.get(identifier)
        if candidate is not None and candidate.get("purpose") != "library":
            candidate = None
        if source is None and candidate and candidate.get("source_id"):
            source = self.store.library_source(
                candidate["source_id"], enabled_only=False
            )
        if source is None and (
            candidate is None or candidate["expires"] < self.clock()
        ):
            raise InboxError("Обновите список Telegram-чатов и повторите.", 404)
        if source is None:
            requested_write = bool(changes.get("allow_bot_write", False))
            if requested_write and not candidate["is_bot"]:
                raise InboxError("Писать можно только явно выбранному Telegram-боту.", 422)
            source = self.store.upsert_library_source(
                peer_type=candidate["peer_type"],
                peer_id=candidate["peer_id"],
                access_hash=candidate["access_hash"],
                display_title=candidate["display_title"],
                is_bot=candidate["is_bot"],
                library_enabled=changes.get("library_enabled", True),
                notifications_muted=changes.get("notifications_muted", False),
                allow_bot_write=requested_write,
                digest_excluded=changes.get("digest_excluded", False),
                sort_order=changes.get("sort_order"),
            )
        else:
            if changes.get("allow_bot_write") and not await self._verify_source_bot(source):
                raise InboxError("Писать можно только Telegram-боту.", 422)
            source = self.store.update_library_source(source.id, **changes)
        self.library_snapshots.clear()
        self.library_write_permissions.pop(source.id, None)
        return self._source_json(source)

    async def open_manual_write(self, token):
        status = self.manual_open_status()
        if status["remaining"] == 0:
            raise InboxError(
                "Сегодня уже использованы два ручных открытия.",
                429, retry_after=status["retry_after"],
            )
        candidate = self.dialog_tokens.get(token)
        if (candidate is None or candidate.get("purpose") != "manual_open"
                or candidate["expires"] < self.clock()):
            raise InboxError("Обновите список Telegram-чатов и повторите.", 404)
        target = SimpleNamespace(
            peer_type=candidate["peer_type"], peer_id=candidate["peer_id"],
            access_hash=candidate["access_hash"], is_bot=candidate["is_bot"],
        )
        if not await self._verify_manual_write(target):
            raise InboxError("Telegram не разрешает отправку в этот чат.", 422)
        fetched = list(await self._peer_call(
            target, lambda peer: self.client.get_messages(
                peer, limit=LIBRARY_PAGE_SIZE + 1,
            ),
        ))
        source = self.store.library_source_for_peer(
            candidate["peer_id"], enabled_only=False,
        )
        if source is None:
            source = self.store.upsert_library_source(
                peer_type=candidate["peer_type"], peer_id=candidate["peer_id"],
                access_hash=candidate["access_hash"],
                display_title=candidate["display_title"],
                is_bot=candidate["is_bot"], library_enabled=False,
            )
        else:
            self.store.remember_peer(
                source.peer_type, source.peer_id, candidate["access_hash"],
                title=candidate["display_title"], is_bot=candidate["is_bot"],
            )
            source = self.store.library_source(source.id, enabled_only=False)
        has_older = len(fetched) > LIBRARY_PAGE_SIZE
        fetched = fetched[:LIBRARY_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        messages = await self.serialize_many(
            fetched, None, by_id, source_id=source.id, source_scope="quick-write",
        )
        latest = fetched[-1] if fetched else None
        source, conversation, status, consumed = self.store.consume_manual_open(
            source.id,
            self.timezone,
            latest_message_id=getattr(latest, "id", 0),
            preview=(getattr(latest, "raw_text", None) or ""),
        )
        if not consumed:
            raise InboxError(
                "Сегодня уже использованы два ручных открытия.",
                429, retry_after=status["retry_after"],
            )
        return {
            "source": self._manual_source_json(source),
            "conversation": conversation_json(conversation),
            "messages": messages,
            "next_before": min(by_id) if has_older and by_id else None,
            "quota": status,
        }

    async def manual_write_history(self, source_id, before=None):
        source = self.manual_write_source(source_id, require_access=True)
        if before is not None and (not isinstance(before, int) or before <= 0):
            raise InboxError("Некорректный cursor.")
        options = {"limit": LIBRARY_PAGE_SIZE + 1}
        if before:
            options["offset_id"] = before
        fetched = list(await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, **options)
        ))
        has_older = len(fetched) > LIBRARY_PAGE_SIZE
        fetched = fetched[:LIBRARY_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        return {
            "source": self._manual_source_json(source),
            "messages": await self.serialize_many(
                fetched, None, by_id, source_id=source_id, source_scope="quick-write",
            ),
            "next_before": min(by_id) if has_older and by_id else None,
        }

    async def manual_write_pins(self, source_id):
        source = self.manual_write_source(source_id, require_access=True)
        fetched = list(await self._peer_call(
            source, lambda peer: self.client.get_messages(
                peer, limit=20, filter=InputMessagesFilterPinned()
            ),
        ))
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        return {"pins": await self.serialize_many(
            fetched, None, by_id, source_id=source_id, source_scope="quick-write",
        )}

    async def manual_write_message(self, source_id, message_id):
        source = self.manual_write_source(source_id, require_access=True)
        if not isinstance(message_id, int) or message_id <= 0:
            raise InboxError("Некорректное сообщение.")
        message = await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, ids=message_id)
        )
        if not message:
            raise InboxError("Сообщение не найдено в этом чате.", 404)
        serialized = await self.serialize_library(
            message, source_id, {message.id: message}, scope="quick-write",
        )
        return {"source": self._manual_source_json(source), "message": serialized}

    async def manual_write_search(self, source_id, query, before=None):
        source = self.manual_write_source(source_id, require_access=True)
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 100:
            raise InboxError("Введите не меньше двух символов.")
        options = {"limit": SEARCH_PAGE_SIZE + 1, "search": query.strip()}
        if before:
            options["offset_id"] = before
        fetched = list(await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, **options)
        ))
        has_more = len(fetched) > SEARCH_PAGE_SIZE
        fetched = fetched[:SEARCH_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id, reverse=True)
        by_id = {message.id: message for message in fetched}
        return {"results": await self.serialize_many(
            fetched, None, by_id, source_id=source_id, source_scope="quick-write",
        ), "next_before": min(by_id) if has_more and by_id else None}

    def reorder_library(self, source_ids):
        if not isinstance(source_ids, list) or not all(
            isinstance(item, str) for item in source_ids
        ):
            raise InboxError("Некорректный порядок библиотеки.")
        if not self.store.reorder_library(source_ids):
            raise InboxError("Список источников изменился; обновите страницу.", 409)
        return {"sources": self.library_json()}

    def open_library(self, source_id):
        source = self.library_source(source_id)
        latest = int(getattr(source, "last_seen_message_id", 0) or 0)
        opened_conversation_ids = []
        for row in self.store.active():
            if row.library_source_id == source_id:
                latest = max(latest, int(row.latest_relevant_message_id or 0))
                opened = self.store.open(row.id)
                if opened is not None:
                    opened_conversation_ids.append(opened.id)
        if not isinstance(source, LibraryChat):
            source = self.store.mark_library_seen(source_id, latest)
        return {
            "source": self._source_json(source),
            "opened_conversation_ids": opened_conversation_ids,
        }

    async def library_pins(self, source_id):
        source = self.library_source(source_id)
        key = ("library", source_id)
        snapshot = self.pin_snapshots.get(key)
        if snapshot and self.clock() - snapshot["fetched"] < PIN_CACHE_SECONDS:
            return snapshot["payload"]
        fetched = list(await self._peer_call(source, lambda peer: self.client.get_messages(
            peer, limit=20, filter=InputMessagesFilterPinned()
        )))
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        payload = {"pins": await self.serialize_many(
            fetched, None, by_id, source_id=source_id
        )}
        self.pin_snapshots[key] = {"fetched": self.clock(), "payload": payload}
        return payload

    async def library_message(self, source_id, message_id):
        source = self.library_source(source_id)
        if not isinstance(message_id, int) or message_id <= 0:
            raise InboxError("Некорректное сообщение.")
        message = await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, ids=message_id)
        )
        if not message:
            raise InboxError("Сообщение не найдено в этом источнике.", 404)
        serialized = await self.serialize_library(message, source_id, {message.id: message})
        if serialized is None:
            raise InboxError("Сообщение не содержит отображаемых данных.", 404)
        return {"source": self._source_json(source), "message": serialized}

    async def library_search(self, source_id, query, before=None):
        source = self.library_source(source_id)
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 100:
            raise InboxError("Введите не меньше двух символов.")
        if before is not None and (not isinstance(before, int) or before <= 0):
            raise InboxError("Некорректный cursor.")
        options = {"limit": SEARCH_PAGE_SIZE + 1, "search": query.strip()}
        if before:
            options["offset_id"] = before
        fetched = list(await self._peer_call(
            source, lambda peer: self.client.get_messages(peer, **options)
        ))
        has_more = len(fetched) > SEARCH_PAGE_SIZE
        fetched = fetched[:SEARCH_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id, reverse=True)
        by_id = {message.id: message for message in fetched}
        return {
            "results": await self.serialize_many(
                fetched, None, by_id, source_id=source_id
            ),
            "next_before": min(by_id) if has_more and by_id else None,
        }

    async def conversation_pins(self, key):
        row = self.require(key)
        cache_key = ("inbox", key)
        snapshot = self.pin_snapshots.get(cache_key)
        if snapshot and self.clock() - snapshot["fetched"] < PIN_CACHE_SECONDS:
            return snapshot["payload"]
        fetched = list(await self._peer_call(
            row,
            lambda peer: self.client.get_messages(
                peer, limit=20, filter=InputMessagesFilterPinned()
            ),
            quarantine_key=key,
        ))
        fetched = [message for message in fetched if await self.belongs(message, row)]
        self._allow_conversation_media(key, fetched)
        fetched.sort(key=lambda message: message.id)
        by_id = {message.id: message for message in fetched}
        payload = {"pins": await self.serialize_many(fetched, row, by_id)}
        self.pin_snapshots[cache_key] = {"fetched": self.clock(), "payload": payload}
        return payload

    async def conversation_message(self, key, message_id):
        row = self.require(key)
        if not isinstance(message_id, int) or message_id <= 0:
            raise InboxError("Некорректное сообщение.")
        message = await self._peer_call(
            row,
            lambda peer: self.client.get_messages(peer, ids=message_id),
            quarantine_key=key,
        )
        if not message or not await self.belongs(message, row):
            raise InboxError("Сообщение не принадлежит этому разговору.", 404)
        self._allow_conversation_media(key, [message])
        serialized = await self.serialize(message, row, {message.id: message})
        if serialized is None:
            raise InboxError("Сообщение не содержит отображаемых данных.", 404)
        return {"conversation": conversation_json(row), "message": serialized}

    async def conversation_search(self, key, query, before=None):
        row = self.require(key)
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 100:
            raise InboxError("Введите не меньше двух символов.")
        if before is not None and (not isinstance(before, int) or before <= 0):
            raise InboxError("Некорректный cursor.")
        options = {"limit": SEARCH_PAGE_SIZE + 1, "search": query.strip()}
        if before:
            options["offset_id"] = before
        fetched = list(await self._peer_call(
            row,
            lambda peer: self.client.get_messages(peer, **options),
            quarantine_key=key,
        ))
        fetched = [message for message in fetched if await self.belongs(message, row)]
        self._allow_conversation_media(key, fetched)
        has_more = len(fetched) > SEARCH_PAGE_SIZE
        fetched = fetched[:SEARCH_PAGE_SIZE]
        fetched.sort(key=lambda message: message.id, reverse=True)
        by_id = {message.id: message for message in fetched}
        return {
            "results": await self.serialize_many(fetched, row, by_id),
            "next_before": min(by_id) if has_more and by_id else None,
        }

    async def belongs(self, message, row):
        if row.is_forum:
            return message.id == row.thread_id or forum_thread(message) == row.thread_id
        if not row.thread_id:
            return True
        if message.id == row.thread_id:
            return True
        thread, _ = await thread_context(message, None)
        return thread == row.thread_id

    async def serialize(self, message, row, by_id):
        if getattr(row, "peer_id", None):
            await self.complete_poll(row, message)
        sender = getattr(message, "sender", None)
        raw_text = getattr(message, "raw_text", None) or ""
        system = service_message_text(message)
        if system is not None:
            return {
                "id": message.id, "text": "", "own": False, "segments": [],
                "sender": "", "timestamp": message.date.isoformat(), "mention": False,
                "reply": None, "media": None, "system": system,
            }
        file = getattr(message, "file", None)
        content = message_content(message)
        keyboard = []
        if isinstance(getattr(message, "reply_markup", None), tl_types.ReplyInlineMarkup):
            source = self.store.library_source(row.id)
            if source is None and getattr(row, "peer_id", None):
                source = self.store.library_source_for_peer(row.peer_id)
            enabled = bool(source and source.library_enabled and source.is_bot
                           and source.allow_bot_write
                           and str(source.peer_id) not in self.store.ignored()
                           and str(getattr(message, "sender_id", "")) == str(source.peer_id))
            keyboard = inline_keyboard(message, enabled=enabled)
        if not raw_text and not file and not content and not keyboard:
            return None
        result = {
            "id": message.id, "text": raw_text, "own": bool(message.out),
            "segments": rich_text_segments(raw_text, getattr(message, "entities", None),
                                            self._custom_emoji_payloads(
                                                getattr(message, "entities", None))),
            "sender": display_name(sender) if sender else "Неизвестный отправитель",
            "timestamp": message.date.isoformat(),
            "mention": has_exact_fedocc_mention(raw_text) and not message.out,
            "reply": None, "media": None, "system": None,
            "reactions": self._reaction_payloads(message),
        }
        if content:
            result["content"] = content
        if keyboard:
            result["keyboard"] = keyboard
        reply_id = getattr(message, "reply_to_msg_id", None)
        if reply_id:
            header = getattr(message, "reply_to", None)
            quote = getattr(header, "quote_text", None)
            quote_entities = getattr(header, "quote_entities", None)
            parent = by_id.get(reply_id)
            if parent is None:
                parent = await message.get_reply_message()
            if parent is None or isinstance(parent, tl_types.MessageEmpty):
                result["reply"] = {"id": None, "sender": "",
                                   "text": quote or "Сообщение недоступно",
                                   "segments": safe_link_segments(quote, quote_entities)
                                   if quote else []}
            elif await self.belongs(parent, row):
                reply_text = quote if quote else reply_preview_text(parent)
                reply_entities = quote_entities if quote else (
                    getattr(parent, "entities", None)
                    if getattr(parent, "raw_text", None) else None)
                parent_sender = getattr(parent, "sender", None)
                result["reply"] = {"id": parent.id,
                                   "sender": display_name(parent_sender) if parent_sender else "",
                                   "text": reply_text,
                                   "segments": safe_link_segments(
                                       reply_text, reply_entities)}
        if file:
            kind = "file"
            sticker_format = None
            if getattr(message, "sticker", None):
                mime_type = (file.mime_type or "").lower()
                kind = "sticker"
                if mime_type.startswith("image/"):
                    sticker_format = "static"
                elif mime_type == "video/webm":
                    sticker_format = "video"
                elif mime_type == "application/x-tgsticker":
                    sticker_format = "animated"
                else:
                    sticker_format = "unsupported"
            elif message.photo:
                kind = "photo"
            elif message.voice:
                kind = "voice"
            elif message.audio:
                kind = "audio"
            elif message.video_note:
                # video also matches round videos; test the narrower property first.
                kind = "video_note"
            elif message.video:
                kind = "video"
            result["media"] = {
                "kind": kind, "name": file.name or {"photo": "Фото", "voice": "Голосовое",
                    "audio": "Аудиофайл", "video_note": "Видеосообщение",
                    "video": "Видео", "sticker": "Стикер"}.get(kind, "Файл"),
                "size": file.size or 0, "duration": file.duration or 0,
                "url": f"/api/conversations/{row.id}/media/{message.id}",
                "available": bool(file.size and file.size <= MAX_MEDIA),
            }
            if sticker_format is not None:
                result["media"]["sticker_format"] = sticker_format
        return result

    async def history(self, key):
        async with self.history_lock:
            row = self.require(key)
            snapshot = self.snapshots.get(key)
            if snapshot and self.clock() - snapshot["fetched"] < 2:
                return snapshot["payload"]
            return await self._peer_call(
                row,
                lambda peer: self._history_for_peer(key, row, snapshot, peer),
                quarantine_key=key,
            )

    async def _history_for_peer(self, key, row, snapshot, peer):
        if row.thread_id and not row.topic_title:
            root = await self.client.get_messages(peer, ids=row.thread_id)
            action = getattr(root, "action", None)
            title = getattr(action, "title", None)
            if row.is_forum and row.thread_id == 1:
                title = title or "Общая тема"
            if title:
                with self.store.factory() as session:
                    from app.db.tables import InboxConversation

                    record = session.get(InboxConversation, key)
                    record.topic_title = title[:512]
                    session.commit()
                row.topic_title = title[:512]
        options = {"reply_to": row.thread_id} if row.thread_id and not (
            row.is_forum and row.thread_id == 1) else {}
        if snapshot and snapshot["trigger"] == row.trigger_id:
            by_id = dict(snapshot["messages"])
            last_id = max(snapshot["cursor"], max(by_id, default=row.trigger_id))
            fetched = await self.client.get_messages(
                peer, limit=100, min_id=last_id, reverse=True, **options,
            )
        else:
            by_id = {}
            before = []
            offset = row.trigger_id + 1
            for _ in range(20 if row.is_forum and row.thread_id == 1 else 1):
                page = await self.client.get_messages(
                    peer, limit=100, offset_id=offset, **options,
                )
                before.extend([m for m in page if await self.belongs(m, row)])
                if len(before) >= 100 or len(page) < 100:
                    break
                offset = min(m.id for m in page)
            before = before[:100]
            after = await self.client.get_messages(
                peer, limit=100, min_id=row.trigger_id, reverse=True, **options,
            )
            trigger = await self.client.get_messages(peer, ids=row.trigger_id)
            fetched = [*before, *after, *([trigger] if trigger else [])]
        for message in fetched:
            if message and await self.belongs(message, row):
                by_id[message.id] = message
        # In General, pagination must advance past other topics too.
        cursor = max([m.id for m in fetched if m] + [snapshot.get("cursor", 0)
                     if snapshot else row.trigger_id])
        by_id = dict(sorted(by_id.items())[-500:])
        if by_id:
            latest = by_id[max(by_id)]
            preview = ("Новый код Telegram" if str(row.peer_id) == "777000" else
                       message_preview_text(latest, own=bool(getattr(latest, "out", False))))
            self.store.update_preview(key, latest.id, preview)
            row = self.require(key)
        payload = {"conversation": conversation_json(row), "messages": (
            await self.serialize_many(by_id.values(), row, by_id)
        )}
        self.require(key)  # Never return data after a concurrent close/expiry.
        self.snapshots[key] = {"fetched": self.clock(), "messages": by_id,
            "payload": payload, "trigger": row.trigger_id, "cursor": cursor}
        self.snapshots.move_to_end(key)
        while len(self.snapshots) > 20:
            self.snapshots.popitem(last=False)
        return payload

    async def close(self, key):
        async with self.action_lock:
            self.require(key)
            self.store.close(key)
            async with self.media_lock:
                await self.cleanup()

    async def validate_reply(self, peer, reply_to, row=None):
        if reply_to is None:
            return None
        if not isinstance(reply_to, int) or reply_to <= 0:
            raise InboxError("Некорректное сообщение для ответа.")
        message = await self.client.get_messages(peer, ids=reply_to)
        if not message or (row is not None and not await self.belongs(message, row)):
            raise InboxError("Сообщение для ответа не принадлежит этому разговору.", 422)
        return reply_to

    async def _claim_send(self, request_id, scope, *, insert=True):
        with self.store.factory() as session:
            previous = session.get(InboxSend, request_id)
            if previous:
                if previous.conversation_id != scope:
                    raise InboxError("Идентификатор отправки уже использован.", 409)
                if previous.status == "sent":
                    return {"message_id": previous.message_id}
                raise InboxError(
                    "Статус отправки неизвестен. Проверьте сообщения перед повтором.", 409,
                )
            if insert:
                session.add(InboxSend(request_id=request_id, conversation_id=scope,
                                      created_at=self.clock(), status="pending"))
                session.commit()
        return None

    def _finish_send(self, request_id, sent):
        with self.store.factory() as session:
            record = session.get(InboxSend, request_id)
            record.status = "sent"
            record.message_id = sent.id
            session.commit()

    async def send(self, key, request_id, text, image=None, *, file_path=None,
                   filename=None, mime_type=None, reply_to=None,
                   quote_text=None, quote_offset=None):
        async with self.action_lock:
            previous = await self._claim_send(request_id, key, insert=False)
            if previous:
                return previous
            row = self.require(key)
            if not self.client.is_connected():
                raise InboxError("Telegram не подключён. Черновик сохранён.", 503)
            source = self.store.library_source_for_peer(row.peer_id, enabled_only=False)
            manual_source = source if (
                source is not None
                and float(source.manual_access_until or 0) > self.clock()
                and row.thread_id == 0
            ) else None
            if (
                row.library_source_id
                or (source is not None and source.library_enabled)
            ) and manual_source is None:
                if source is None:
                    source = self.library_source(row.library_source_id)
                await self._require_library_write(source)
            self._check_telegram_cooldown()
            if not isinstance(text, str) or len(text.encode("utf-16-le")) // 2 > (
                1024 if image is not None or file_path is not None else 4096
            ):
                raise InboxError("Слишком длинное сообщение (4096 символов; с фото — 1024).")
            if image is None and file_path is None and not text.strip():
                raise InboxError("Введите сообщение или прикрепите файл.")
            photo = await asyncio.to_thread(normalize_image, image) if image is not None else None
            attachment, force_document = await self._attachment(file_path, mime_type)
            self.require(key)
            await self._claim_send(request_id, key)

            async def send_to_conversation(peer):
                target_reply = await self.quoted_reply(
                    peer, reply_to, quote_text, quote_offset, row)
                default_reply = row.thread_id or None
                async with asyncio.timeout(180):
                    if isinstance(target_reply, tl_types.InputReplyToMessage):
                        return await self.send_quote(peer, text, target_reply,
                            attachment=photo or attachment,
                            photo=photo is not None or not force_document,
                            mime_type=mime_type, filename=filename)
                    if photo is None and file_path is None:
                        return await self.client.send_message(
                            peer, text, reply_to=target_reply or default_reply,
                            parse_mode=None, link_preview=False,
                        )
                    outbound = photo or attachment
                    return await self.client.send_file(
                        peer, outbound, caption=text,
                        reply_to=target_reply or default_reply, parse_mode=None,
                        force_document=force_document if photo is None else False,
                        mime_type=mime_type,
                        attributes=(self._file_attributes(filename)
                                    if photo is None and force_document else None),
                    )

            try:
                sent = await self._peer_call(
                    row,
                    send_to_conversation,
                    quarantine_key=key,
                )
            except InboxError:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(
                        InboxSend.request_id == request_id
                    ))
                    session.commit()
                raise
            except FloodWaitError as exc:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(
                        InboxSend.request_id == request_id
                    ))
                    session.commit()
                raise self._flood_wait_error(exc) from None
            except RPCError:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(InboxSend.request_id == request_id))
                    session.commit()
                raise InboxError("Telegram отклонил отправку: проверьте права, лимиты или тему. "
                                 "Черновик сохранён.", 422) from None
            except (OSError, TimeoutError):
                raise InboxError("Связь прервалась. Статус отправки неизвестен; "
                                 "проверьте сообщения. Черновик сохранён.", 409) from None
            self._finish_send(request_id, sent)
            self.store.update_preview(key, sent.id, message_preview_text(SimpleNamespace(
                raw_text=text,
                photo=photo is not None or (file_path is not None and not force_document),
                file=SimpleNamespace(name=filename) if file_path is not None else None,
            ), own=True))
            if manual_source is not None:
                self.store.extend_manual_write(manual_source.id)
            else:
                self.store.extend(key)
            if key in self.snapshots:
                self.snapshots[key]["fetched"] = 0
            return {"message_id": sent.id}

    @staticmethod
    def _file_attributes(filename):
        if not filename:
            return None
        from telethon.tl.types import DocumentAttributeFilename

        return [DocumentAttributeFilename(Path(filename).name[:180])]

    async def _attachment(self, file_path, mime_type):
        if not file_path or not (mime_type or "").startswith("image/"):
            return file_path, True
        path = Path(file_path)
        if path.stat().st_size > MAX_IMAGE:
            raise InboxError("Изображение должно быть не больше 10 МБ.")
        raw = await asyncio.to_thread(path.read_bytes)
        return await asyncio.to_thread(normalize_image, raw), False

    async def send_saved(self, request_id, text, *, file_path=None, filename=None,
                         mime_type=None, reply_to=None, quote_text=None, quote_offset=None):
        scope = "library:saved"
        async with self.action_lock:
            previous = await self._claim_send(request_id, scope, insert=False)
            if previous:
                return previous
            if not self.client.is_connected():
                raise InboxError("Telegram не подключён. Черновик сохранён.", 503)
            self._check_telegram_cooldown()
            if not isinstance(text, str) or len(text.encode("utf-16-le")) // 2 > (
                    1024 if file_path else 4096):
                raise InboxError("Слишком длинное сообщение.")
            if not text.strip() and file_path is None:
                raise InboxError("Введите сообщение или прикрепите файл.")
            # Current AyuGram dev uses 12s for text and 12 + upload estimate + 1
            # for files. Scheduling is server-side and survives this request.
            size = Path(file_path).stat().st_size if file_path else 0
            delay = (12 if not file_path else 13 + math.ceil(max(
                6, math.ceil(size / (1024 * 1024) * 0.7),
            )))
            schedule = timedelta(seconds=delay)
            attachment, force_document = await self._attachment(file_path, mime_type)
            target_reply = await self.quoted_reply("me", reply_to, quote_text, quote_offset)
            await self._claim_send(request_id, scope)
            try:
                async with asyncio.timeout(180):
                    if isinstance(target_reply, tl_types.InputReplyToMessage):
                        sent = await self.send_quote("me", text, target_reply,
                            attachment=attachment, photo=not force_document,
                            mime_type=mime_type, filename=filename, schedule=schedule)
                    elif file_path is None:
                        sent = await self.client.send_message(
                            "me", text, parse_mode=None, link_preview=False, schedule=schedule,
                            reply_to=target_reply,
                        )
                    else:
                        sent = await self.client.send_file(
                            "me", attachment, caption=text, parse_mode=None, reply_to=target_reply,
                            force_document=force_document, mime_type=mime_type,
                            attributes=(self._file_attributes(filename)
                                        if force_document else None),
                            schedule=schedule,
                        )
            except FloodWaitError as exc:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(
                        InboxSend.request_id == request_id
                    ))
                    session.commit()
                raise self._flood_wait_error(exc) from None
            except RPCError:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(InboxSend.request_id == request_id))
                    session.commit()
                raise InboxError("Telegram отклонил запланированную отправку.", 422) from None
            except (OSError, TimeoutError):
                raise InboxError(
                    "Статус отправки неизвестен; проверьте Saved Messages.", 409,
                ) from None
            self._finish_send(request_id, sent)
            self.library_snapshots.clear()
            return {"message_id": sent.id, "scheduled_in": delay}

    async def send_library(
        self, source_id, request_id, text, image=None, *, file_path=None,
        filename=None, mime_type=None, reply_to=None, manual=False,
        quote_text=None, quote_offset=None,
    ):
        if source_id == SAVED_MESSAGES.id:
            if image is not None:
                raise InboxError("Для Избранного используйте загрузку файла.")
            return await self.send_saved(
                request_id, text, file_path=file_path, filename=filename,
                mime_type=mime_type, reply_to=reply_to,
                quote_text=quote_text, quote_offset=quote_offset,
            )
        async with self.action_lock:
            # Reload after acquiring the shared permission/send boundary. A
            # queued disable must take effect before any later queued send.
            source = (self.manual_write_source(source_id, require_access=True)
                      if manual else self.library_source(source_id))
            scope = f"{'quick-write' if manual else 'library'}:{source.id}"
            previous = await self._claim_send(request_id, scope, insert=False)
            if previous:
                return previous
            if not self.client.is_connected():
                raise InboxError("Telegram не подключён. Черновик сохранён.", 503)
            if not manual:
                await self._require_library_write(source)
            if not isinstance(text, str) or len(text.encode("utf-16-le")) // 2 > (
                1024 if image is not None or file_path is not None else 4096
            ):
                raise InboxError("Слишком длинное сообщение.")
            if image is None and file_path is None and not text.strip():
                raise InboxError("Введите сообщение или прикрепите файл.")
            photo = await asyncio.to_thread(normalize_image, image) if image is not None else None
            attachment, force_document = await self._attachment(file_path, mime_type)
            await self._claim_send(request_id, scope)

            async def send_to_source(peer):
                target_reply = await self.quoted_reply(peer, reply_to, quote_text, quote_offset)
                async with asyncio.timeout(180):
                    if isinstance(target_reply, tl_types.InputReplyToMessage):
                        return await self.send_quote(peer, text, target_reply,
                            attachment=photo or attachment,
                            photo=photo is not None or not force_document,
                            mime_type=mime_type, filename=filename)
                    if photo is None and file_path is None:
                        return await self.client.send_message(
                            peer, text, reply_to=target_reply, parse_mode=None,
                            link_preview=False,
                        )
                    return await self.client.send_file(
                        peer, photo or attachment, caption=text, reply_to=target_reply,
                        parse_mode=None,
                        force_document=force_document if photo is None else False,
                        mime_type=mime_type,
                        attributes=(self._file_attributes(filename)
                                    if photo is None and force_document else None),
                    )

            try:
                sent = await self._peer_call(source, send_to_source)
            except InboxError:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(
                        InboxSend.request_id == request_id
                    ))
                    session.commit()
                raise
            except RPCError:
                with self.store.factory() as session:
                    session.execute(delete(InboxSend).where(
                        InboxSend.request_id == request_id
                    ))
                    session.commit()
                raise InboxError(
                    "Telegram отклонил отправку в этот чат. Черновик сохранён.", 422
                ) from None
            except (OSError, TimeoutError):
                raise InboxError(
                    "Статус отправки неизвестен; проверьте сообщения в чате.", 409
                ) from None
            self._finish_send(request_id, sent)
            if manual:
                self.store.extend_manual_write(source.id)
            self.library_snapshots.clear()
            return {"message_id": sent.id}

    async def send_manual_write(self, source_id, request_id, text, image=None, **kwargs):
        return await self.send_library(
            source_id, request_id, text, image, manual=True, **kwargs,
        )

    async def media(self, key, message_id):
        async with self.media_lock:
            row = self.require(key)
            snapshot = self.snapshots.get(key)
            allowance = self.media_allowances.get((key, message_id), 0)
            if allowance <= self.clock():
                self.media_allowances.pop((key, message_id), None)
                allowance = 0
            if (
                (not snapshot or message_id not in snapshot["messages"])
                and not allowance
            ):
                raise InboxError("Откройте разговор, чтобы загрузить вложение.", 404)
            message = await self._peer_call(
                row,
                lambda peer: self.client.get_messages(peer, ids=message_id),
                quarantine_key=key,
            )
            if not message or not await self.belongs(message, row) or not message.file:
                raise InboxError("Вложение недоступно.", 404)
            size = message.file.size
            if not size or size > MAX_MEDIA:
                raise InboxError("Вложение превышает лимит 256 МБ.", 413)
            path = self.cache_dir / f"{row.id}_{message_id}.bin"
            if path.is_symlink():
                raise InboxError("Вложение недоступно.", 404)
            if not path.exists():
                await self.cleanup(reserve=size)
                temporary = path.with_suffix(".part")
                def progress(current, total):
                    if current > min(MAX_MEDIA, size) or total > min(MAX_MEDIA, size):
                        raise InboxError("Вложение превышает лимит 256 МБ.", 413)
                try:
                    with temporary.open("xb") as output:
                        temporary.chmod(0o600)
                        async with asyncio.timeout(300):
                            await self.client.download_media(message, file=output,
                                                             progress_callback=progress)
                    temporary.replace(path)
                except FloodWaitError as exc:
                    temporary.unlink(missing_ok=True)
                    raise self._flood_wait_error(exc) from None
                except BaseException:
                    temporary.unlink(missing_ok=True)
                    raise
            self.require(key)
            mime = message.file.mime_type or "application/octet-stream"
            inline = mime in INLINE_MEDIA_TYPES
            return path, mime if inline else "application/octet-stream", message.file.name, inline

    def _allow_conversation_media(self, key, messages):
        expires = self.clock() + MEDIA_ALLOW_SECONDS
        for message in messages:
            if not getattr(message, "file", None):
                continue
            token = (key, int(message.id))
            self.media_allowances[token] = expires
            self.media_allowances.move_to_end(token)
        while len(self.media_allowances) > 500:
            self.media_allowances.popitem(last=False)

    async def library_media(self, source_id, message_id):
        return await self._source_media(
            self.library_source(source_id), source_id, message_id, "library",
        )

    async def manual_write_media(self, source_id, message_id):
        return await self._source_media(
            self.manual_write_source(source_id, require_access=True),
            source_id, message_id, "quick_write",
        )

    async def _source_media(self, source, source_id, message_id, cache_scope):
        async with self.media_lock:
            message = await self._peer_call(
                source, lambda peer: self.client.get_messages(peer, ids=message_id)
            )
            if not message or not message.file:
                raise InboxError("Вложение недоступно.", 404)
            size = message.file.size
            if not size or size > MAX_MEDIA:
                raise InboxError("Вложение превышает лимит 256 МБ.", 413)
            path = self.cache_dir / f"{cache_scope}_{source_id}_{message_id}.bin"
            if path.is_symlink():
                raise InboxError("Вложение недоступно.", 404)
            if not path.exists():
                await self.cleanup(reserve=size)
                temporary = path.with_suffix(".part")

                def progress(current, total):
                    if current > min(MAX_MEDIA, size) or total > min(MAX_MEDIA, size):
                        raise InboxError("Вложение превышает лимит 256 МБ.", 413)

                try:
                    with temporary.open("xb") as output:
                        temporary.chmod(0o600)
                        async with asyncio.timeout(300):
                            await self.client.download_media(
                                message, file=output, progress_callback=progress,
                            )
                    temporary.replace(path)
                except FloodWaitError as exc:
                    temporary.unlink(missing_ok=True)
                    raise self._flood_wait_error(exc) from None
                except BaseException:
                    temporary.unlink(missing_ok=True)
                    raise
            self.library_source(source_id)  # Revalidate after a concurrent preference change.
            mime = message.file.mime_type or "application/octet-stream"
            inline = mime in INLINE_MEDIA_TYPES
            return (
                path,
                mime if inline else "application/octet-stream",
                message.file.name,
                inline,
            )

    async def custom_emoji_media(self, document_id):
        document = self.custom_emoji_documents.get(int(document_id))
        if document is None:
            raise InboxError("Emoji недоступен.", 404)
        mime = (getattr(document, "mime_type", "") or "").lower()
        suffix = {"image/png": ".png", "image/webp": ".webp", "image/jpeg": ".jpg",
                  "video/webm": ".webm", "application/x-tgsticker": ".tgs"}.get(mime)
        size = int(getattr(document, "size", 0) or 0)
        if suffix is None or not size or size > MAX_MEDIA:
            raise InboxError("Emoji недоступен.", 404)
        path = self.cache_dir / f"custom-emoji-{int(document_id)}{suffix}"
        async with self.media_lock:
            if not path.exists():
                await self.cleanup(reserve=size)
                temporary = path.with_suffix(path.suffix + ".part")
                try:
                    with temporary.open("xb") as output:
                        temporary.chmod(0o600)
                        async with asyncio.timeout(30):
                            await self.client.download_media(document, file=output)
                    temporary.replace(path)
                except BaseException:
                    temporary.unlink(missing_ok=True)
                    raise
        return path, mime, path.name, mime != "application/x-tgsticker"

    async def cleanup(self, reserve=0):
        self.store.cleanup()
        for partial in self.cache_dir.glob("*.part"):
            partial.unlink(missing_ok=True)
        for partial in self.upload_dir.glob("*.upload"):
            if partial.stat().st_mtime < self.clock() - self.upload_stale:
                partial.unlink(missing_ok=True)
        active = {row.id for row in self.store.active()}
        for key in list(self.snapshots):
            if key not in active:
                del self.snapshots[key]
        for token, expires in list(self.media_allowances.items()):
            if token[0] not in active or expires <= self.clock():
                del self.media_allowances[token]
        files = sorted(
            (path for path in self.cache_dir.iterdir()
             if path.is_file() and not path.name.endswith(".part")),
            key=lambda path: path.stat().st_mtime,
        )
        total = sum(p.stat().st_size for p in files)
        for path in files:
            scoped_inactive = (
                not path.stem.startswith(("library_", "custom-emoji-"))
                and path.stem.split("_")[0] not in active
            )
            if scoped_inactive or total + reserve > MAX_CACHE:
                total -= path.stat().st_size
                path.unlink(missing_ok=True)
        with self.store.factory() as session:
            session.execute(delete(InboxSend).where(InboxSend.created_at < self.clock() - 86400))
            session.commit()
