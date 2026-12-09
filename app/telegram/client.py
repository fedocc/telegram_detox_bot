from __future__ import annotations

import asyncio
import getpass
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from telethon import TelegramClient, events, types
from telethon.errors import SessionPasswordNeededError

from app.config import Settings
from app.db import repository
from app.email.sender import EmailSender
from app.ignored_chats import load_ignored_chats_from_settings
from app.inbox.library import load_library_chats
from app.models.schemas import ChatType
from app.services.attention import classify_incoming
from app.services.p0 import handle_p0_candidate
from app.telegram.backfill import run_startup_backfill
from app.telegram.mapper import event_to_stored_message

if TYPE_CHECKING:
    from app.llm.client import HaikuClient

logger = logging.getLogger(__name__)


def make_client(settings: Settings) -> TelegramClient:
    settings.require_telegram_credentials()
    Path(settings.tg_session_path).parent.mkdir(mode=0o700, exist_ok=True)
    return TelegramClient(
        str(settings.tg_session_path),
        settings.tg_api_id,
        settings.tg_api_hash,
        use_ipv6=settings.telegram_use_ipv6,
    )


async def interactive_login(settings: Settings) -> None:
    client = make_client(settings)
    await client.connect()
    if not await client.is_user_authorized():
        await client.send_code_request(settings.tg_phone)
        code = input("Telegram code: ")
        try:
            await client.sign_in(settings.tg_phone, code)
        except SessionPasswordNeededError:
            password = getpass.getpass("Telegram 2FA password: ")
            await client.sign_in(password=password)
    await client.disconnect()
    path = Path(settings.tg_session_path)
    if path.exists():
        os.chmod(path, 0o600)
    print("Telegram session created.")


async def ingest_event(
    event,
    *,
    settings: Settings,
    session_factory,
    llm: HaikuClient | None,
    email: EmailSender,
    ignored_chat_ids: frozenset[str] | set[str],
    inbox=None,
    self_id=None,
    alert_lock=None,
) -> bool:
    if str(event.chat_id) in ignored_chat_ids:
        return False
    telegram_code = str(getattr(event, "sender_id", "")) == "777000"
    if telegram_code:
        if inbox is not None:
            try:
                await inbox.observe(event, trigger="telegram_code", sender_is_bot=True)
            except Exception as exc:
                logger.warning("Inbox activation failed (%s)", type(exc).__name__)
        # Authentication codes stay in Telegram and the live Inbox projection.
        # Do not even map them into the durable message/email/LLM pipeline.
        return True
    if settings.mention_only_mode:
        stored = await event_to_stored_message(event, resolve_reply=False)
    else:
        stored = await event_to_stored_message(event)
    trigger = None
    sender_is_bot = False
    if settings.mention_only_mode:
        get_sender = getattr(event, "get_sender", None)
        sender = await get_sender() if get_sender else None
        sender_is_bot = bool(sender is not None and getattr(sender, "bot", False))
        sender_id = getattr(sender, "id", None)
        excluded_sender = sender is not None and (
            sender_id == 42777 or getattr(event.message, "action", None) is not None
        )
        if excluded_sender:
            return False
        private_human = (
            stored.chat_type == ChatType.private
            and sender is not None
            and not getattr(sender, "bot", False)
            and getattr(sender, "id", None) != self_id
        )
        if not sender_is_bot:
            trigger = await classify_incoming(
                getattr(event, "message", None), self_id=self_id,
                text=stored.text or stored.caption, outgoing=stored.is_outgoing,
                sender_id=getattr(event, "sender_id", None),
                private_human=private_human,
            )
        if trigger == "direct_reply":
            stored = stored.model_copy(update={"reply_to_is_mine": True})
    if inbox is not None:
        try:
            await inbox.observe(event, trigger=trigger, sender_is_bot=sender_is_bot)
        except Exception as exc:
            logger.warning("Inbox activation failed (%s)", type(exc).__name__)
    if settings.mention_only_mode and trigger is None:
        # Selected Library sources still project into Inbox via inbox.observe,
        # but ordinary non-attention updates never enter the legacy message/email path.
        return False

    def persist_and_alert():
        with session_factory() as session:
            repository.save_message(session, stored)
            if not stored.is_outgoing and trigger != "private_message":
                handle_p0_candidate(
                    session, stored, llm, email, settings=settings,
                    ignored_chat_ids=ignored_chat_ids,
                )

    if alert_lock is None:
        await asyncio.to_thread(persist_and_alert)
    else:
        async with alert_lock:
            await asyncio.to_thread(persist_and_alert)
    return True


async def run_listener(
    settings: Settings,
    session_factory,
    on_connected=None,
    on_inbox_ready=None,
    *,
    ignored_chat_ids: frozenset[str] | set[str] | None = None,
    enable_inbox: bool = False,
) -> None:
    if ignored_chat_ids is None:
        ignored_chat_ids = load_ignored_chats_from_settings(settings).chat_ids
    started_at = datetime.now(UTC)
    client = make_client(settings)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram session is unauthorized. Run telegram_login.")

    me = await client.get_me() if settings.mention_only_mode else None
    logger.info("Telegram connection established; mention_only=%s", settings.mention_only_mode)
    llm = None
    if not settings.mention_only_mode:
        from app.llm.client import HaikuClient

        llm = HaikuClient(settings)
    else:
        logger.info("Mention-only runtime: LLM disabled; startup backfill disabled")
    email = EmailSender(settings)
    if on_connected is not None:
        on_connected(client)

    inbox = None
    if enable_inbox:
        from app.inbox.service import InboxService

        inbox = InboxService(
            client, session_factory,
            lambda: load_ignored_chats_from_settings(settings).chat_ids,
            Path("data/media_cache"), me.id, time.time,
            load_library_chats(settings.library_chats_path),
            settings.inbox_upload_max_mb, settings.inbox_upload_concurrency,
            settings.inbox_upload_stale_hours,
            settings.web_push_vapid_private_key, settings.web_push_vapid_subject,
            settings.timezone,
        )
        if on_inbox_ready is not None:
            on_inbox_ready(inbox)

    ingestion_lock = asyncio.Lock()

    @client.on(events.MessageEdited)
    async def message_edited(event) -> None:
        if inbox is not None:
            try:
                await inbox.cache_message_edit(event.chat_id, event.message)
            except Exception as exc:
                logger.warning("Inbox edit update failed (%s)", type(exc).__name__)

    @client.on(events.Raw(types=types.UpdateMessagePoll))
    async def poll_update(update) -> None:
        if inbox is not None:
            inbox.invalidate_poll(update.poll_id, update=update)

    @client.on(events.NewMessage(incoming=None, outgoing=None))
    async def handler(event) -> None:
        if settings.mention_only_mode:
            if event.date < started_at:
                return
            if event.out or event.sender_id == me.id:
                if inbox is not None:
                    try:
                        await inbox.observe(event)
                    except Exception as exc:
                        logger.warning("Inbox preview update failed (%s)", type(exc).__name__)
                return
        await ingest_event(
            event, settings=settings, session_factory=session_factory, llm=llm, email=email,
            ignored_chat_ids=(load_ignored_chats_from_settings(settings).chat_ids
                              if inbox else ignored_chat_ids),
            inbox=inbox, self_id=me.id if me else None, alert_lock=ingestion_lock,
        )

    if not settings.mention_only_mode:
        await run_startup_backfill(
            client=client,
            settings=settings,
            session_factory=session_factory,
            llm=llm,
            email_sender=email,
            ignored_chat_ids=ignored_chat_ids,
        )
    if inbox is None:
        await client.run_until_disconnected()
    else:
        from app.inbox.web import serve_inbox

        device_auth = None
        if settings.inbox_public_origin:
            from app.inbox.device_auth import DeviceAuth
            device_auth = DeviceAuth(session_factory, settings.inbox_public_origin,
                                     proxy_ip=settings.inbox_public_proxy_ip)
        try:
            async with serve_inbox(
                inbox,
                allowed_origins=settings.allowed_inbox_origins,
                library_management_enabled=settings.inbox_library_management_enabled,
                device_auth=device_auth, public_host=settings.inbox_public_bind_host,
                public_port=settings.inbox_public_port,
            ):
                await client.run_until_disconnected()
        finally:
            await client.disconnect()
