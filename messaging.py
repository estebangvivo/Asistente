"""Envío de mensajes HTML a Telegram, partidos si superan el límite."""

from __future__ import annotations

import html
import re

from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest

_LIMIT = 3800
_PREVIEW_OFF = LinkPreviewOptions(is_disabled=True)


def escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def strip_tags(value: str) -> str:
    return re.sub(r"<[^>]+>", "", value)


def chunk_text(text: str, limit: int = _LIMIT) -> list[str]:
    raw = text.strip() or "Listo."
    if len(raw) <= limit:
        return [raw]
    parts: list[str] = []
    current: list[str] = []
    size = 0
    for line in raw.split("\n"):
        while len(line) > limit:
            if current:
                parts.append("\n".join(current))
                current = []
                size = 0
            parts.append(line[:limit])
            line = line[limit:]
        extra = len(line) + 1
        if current and size + extra > limit:
            parts.append("\n".join(current))
            current = [line]
            size = extra
        else:
            current.append(line)
            size += extra
    if current:
        parts.append("\n".join(current))
    return parts


async def send_html(bot: object, chat_id: int, text: str, reply_markup: object | None = None) -> None:
    blocks = chunk_text(text)
    last = len(blocks) - 1
    for index, block in enumerate(blocks):
        markup = reply_markup if index == last else None
        try:
            await bot.send_message(  # type: ignore[attr-defined]
                chat_id=chat_id,
                text=block,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                link_preview_options=_PREVIEW_OFF,
            )
        except BadRequest:
            await bot.send_message(  # type: ignore[attr-defined]
                chat_id=chat_id,
                text=strip_tags(block),
                reply_markup=markup,
                link_preview_options=_PREVIEW_OFF,
            )
