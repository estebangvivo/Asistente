"""Notas rápidas, el segundo cerebro local de Jarvis."""

from __future__ import annotations

import logging
from typing import Any

from database import db
from timefmt import format_datetime, normalize_tags, parse_datetime

logger = logging.getLogger("jarvis.notes")

SPECS: list[dict[str, Any]] = [
    {
        "name": "save_note",
        "description": (
            "Guarda una nota corta: idea, dato, lista o algo que el usuario quiere recordar. "
            "Las etiquetas son palabras cortas en minúscula."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Texto de la nota."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Etiquetas opcionales, por ejemplo ideas, compras, libro.",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "search_notes",
        "description": "Busca notas por texto o etiqueta.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Palabras o etiqueta a buscar."},
            },
            "required": ["query"],
        },
    },
]


def _public(note: dict[str, Any]) -> dict[str, Any]:
    created = note.get("created_at")
    try:
        display = format_datetime(parse_datetime(created)) if created else ""
    except ValueError:
        display = created or ""
    return {
        "id": note["id"],
        "content": note["content"],
        "tags": [tag for tag in str(note.get("tags") or "").split(",") if tag],
        "created_at": created,
        "display": display,
    }


async def save_note(content: str, tags: list[str] | str | None = None) -> dict[str, Any]:
    text = str(content or "").strip()
    if not text:
        return {"ok": False, "error": "La nota está vacía."}
    if len(text) > 8000:
        text = text[:8000]
    normalized = normalize_tags(tags)
    note_id = await db.add_note(text, normalized)
    logger.info("Nota %s guardada", note_id)
    note = {
        "id": note_id,
        "content": text,
        "tags": normalized,
        "created_at": None,
    }
    from tenant import current_user_id

    stored = await db.fetchone(
        "SELECT * FROM notes WHERE id = ? AND user_id = ?",
        (note_id, current_user_id()),
    )
    return {"ok": True, "note": _public(stored or note)}


async def search_notes(query: str) -> dict[str, Any]:
    text = str(query or "").strip()
    if not text:
        return {"ok": False, "error": "Falta el texto a buscar."}
    if len(text) > 200:
        text = text[:200]
    rows = await db.search_notes(text, limit=15)
    return {
        "ok": True,
        "notes": [_public(row) for row in rows],
        "count": len(rows),
    }


async def recent_notes(limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.list_recent_notes(limit)
    return [_public(row) for row in rows]
