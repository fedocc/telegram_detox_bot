from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon import functions, types
from telethon.errors import BotResponseTimeoutError

from app.inbox.bot_buttons import button_id, inline_keyboard
from app.inbox.service import MAX_MEDIA, InboxError
from app.inbox.web import create_app
from tests.test_inbox import Message, activate
from tests.test_inbox_interactions import feature_service, headers  # noqa: F401


@pytest.fixture()
def bot_service(feature_service):  # noqa: F811
    service = feature_service
    service.client.user.bot = True
    source = service.store.upsert_library_source(
        peer_type="user", peer_id="42", access_hash=987654321,
        display_title="Тестовый бот", is_bot=True, allow_bot_write=True)
    button = types.KeyboardButtonCallback("Название книги", b"private-callback")
    service.client.messages = [Message(100, "Выберите книгу:", sender_id=42,
        reply_markup=types.ReplyInlineMarkup([types.KeyboardButtonRow([button])]))]
    original = service.client.__class__.__call__

    class BotTelegram(service.client.__class__):
        async def __call__(self, request):
            if isinstance(request, functions.messages.GetBotCallbackAnswerRequest):
                self.requests.append(request)
                if getattr(self, "failure", None):
                    raise self.failure
                self.messages[0].reply_markup = types.ReplyInlineMarkup([
                    types.KeyboardButtonRow([types.KeyboardButtonCallback(ext, ext.encode())
                                             for ext in (".fb2", ".epub", ".mobi")])])
                return SimpleNamespace(message="", url=None)
            return await original(self, request)

    service.client.__class__ = BotTelegram
    service.bot_source = source
    service.bot_button = button
    return service


def test_inline_grid_keeps_labels_and_never_exposes_callback_bytes():
    markup = types.ReplyInlineMarkup([types.KeyboardButtonRow([
        types.KeyboardButtonCallback("<Название>", b"private-data"),
        types.KeyboardButtonCallback("Пароль", b"secret", requires_password=True),
        types.KeyboardButtonUrl("Ссылка", "https://example.org/book"),
        types.KeyboardButtonUrl("Плохая ссылка", "javascript:alert(1)"),
    ])])
    rows = inline_keyboard(SimpleNamespace(reply_markup=markup), enabled=True)
    assert rows[0][0]["enabled"] and rows[0][0]["text"] == "<Название>"
    assert rows[0][1]["kind"] == rows[0][3]["kind"] == "unsupported"
    assert rows[0][2]["url"] == "https://example.org/book"
    assert "private-data" not in str(rows) and "secret" not in str(rows)


async def test_bot_callback_route_refreshes_menu_and_retry_is_idempotent(bot_service):
    service = bot_service
    source = service.bot_source
    data = {"request_id": str(uuid4()), "row": 0, "column": 0,
            "button_id": button_id(service.bot_button)}
    async with TestClient(TestServer(create_app(service)),
                          headers={"Host": "127.0.0.1:8787"}) as client:
        route = f"/api/library/{source.id}/messages/100/button"
        response = await client.get(f"/api/library/{source.id}/messages")
        assert (await response.json())["messages"][0]["keyboard"][0][0]["enabled"]
        assert (await client.post(route, json=data)).status == 403
        auth = await headers(client)
        response = await client.post(route, json=data, headers=auth)
        assert response.status == 200, await response.text()
        assert (await client.post(route, json=data, headers=auth)).status == 200
        response = await client.get(f"/api/library/{source.id}/messages")
        keyboard = (await response.json())["messages"][0]["keyboard"]
        assert [item["text"] for item in keyboard[0]] == [".fb2", ".epub", ".mobi"]
    callbacks = service.client.requests
    assert len(callbacks) == 1 and callbacks[0].data == b"private-callback"
    assert service.store.active() == []


@pytest.mark.parametrize("change", ["disabled", "human", "sender", "stale", "expired"])
async def test_bot_buttons_fail_closed_without_granting_access(bot_service, change):
    service = bot_service
    source = service.bot_source
    scope, key = "library", source.id
    if change == "disabled":
        service.store.update_library_source(source.id, allow_bot_write=False)
    elif change == "human":
        service.client.user.bot = False
    elif change == "sender":
        service.client.messages[0].sender_id = 43
    elif change == "stale":
        service.client.messages[0].reply_markup.rows[0].buttons[0] = (
            types.KeyboardButtonCallback("Другая книга", b"changed"))
    elif change == "expired":
        conversation = activate(service, peer="42")
        scope, key = "conversations", conversation.id
        service.store.close(key)
    with pytest.raises(InboxError):
        await service.press_bot_button(scope, key, 100, str(uuid4()), 0, 0,
                                       button_id(service.bot_button))
    assert not service.client.requests


async def test_bot_callback_timeout_does_not_repeat_a_possible_file_request(bot_service):
    service = bot_service
    service.client.failure = BotResponseTimeoutError(request=None)
    args = ("library", service.bot_source.id, 100, str(uuid4()), 0, 0,
            button_id(service.bot_button))
    assert (await service.press_bot_button(*args))["ok"]
    assert (await service.press_bot_button(*args))["ok"]
    assert len(service.client.requests) == 1


async def test_edited_bot_message_preserves_loaded_history_and_access(bot_service):
    service = bot_service
    row = activate(service, peer="42")
    original = service.client.messages[0]
    service.snapshots[row.id] = {"messages": {90: Message(90), 100: original}, "fetched": 99}
    await service.library_history(service.bot_source.id)
    edited = Message(100, "Выберите формат:", sender_id=42, reply_markup=original.reply_markup)
    await service.cache_message_edit(42, edited)
    assert service.snapshots[row.id]["messages"][100] is edited
    assert 90 in service.snapshots[row.id]["messages"]
    assert service.snapshots[row.id]["fetched"] == 0
    assert service.library_snapshots[(service.bot_source.id, 0)]["fetched"] == 0
    assert service.store.get(row.id).expires_at == row.expires_at


async def test_books_over_64_mb_can_stream_and_256_mb_remains_a_hard_limit(bot_service):
    service = bot_service
    message = service.client.messages[0]
    size = 100 * 1024 * 1024
    message.file = SimpleNamespace(size=size, mime_type="application/epub+zip", name="Книга.epub")
    message.media = SimpleNamespace()
    async with TestClient(TestServer(create_app(service)),
                          headers={"Host": "127.0.0.1:8787"}) as client:
        route = f"/api/library/{service.bot_source.id}/media/100?stream=1"
        response = await client.head(route)
        assert response.status == 200 and response.headers["Content-Length"] == str(size)
        assert not service.client.streams
        response = await client.get(route, headers={"Range": "bytes=0-3"})
        assert response.status == 206 and await response.read() == bytes(range(4))
        assert response.headers["Content-Range"] == f"bytes 0-3/{size}"
        assert response.headers["Content-Disposition"].startswith("attachment;")
        message.file.size = MAX_MEDIA + 1
        response = await client.head(route)
        assert response.status == 413
    assert MAX_MEDIA == 256 * 1024 * 1024
