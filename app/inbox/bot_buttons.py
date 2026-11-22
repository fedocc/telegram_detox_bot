"""Telegram inline keyboards without exposing callback payloads to the browser."""
from __future__ import annotations

import hashlib
from urllib.parse import urlsplit

from telethon.tl import types


def button_id(button) -> str:
    return hashlib.sha256(bytes(button)).hexdigest()


def web_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    return value if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else None


def inline_keyboard(message, *, enabled=False) -> list:
    markup = getattr(message, "reply_markup", None)
    if not isinstance(markup, types.ReplyInlineMarkup):
        return []
    rows = []
    for row_index, row in enumerate(markup.rows):
        buttons = []
        for column, button in enumerate(row.buttons):
            item = {"text": button.text, "row": row_index, "column": column,
                    "id": button_id(button), "kind": "unsupported"}
            if isinstance(button, types.KeyboardButtonCallback) and not button.requires_password:
                item.update(kind="callback", enabled=enabled)
            elif isinstance(button, types.KeyboardButtonUrl) and web_url(button.url):
                item.update(kind="url", url=button.url)
            buttons.append(item)
        if buttons:
            rows.append(buttons)
    return rows
