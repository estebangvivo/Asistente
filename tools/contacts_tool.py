"""Directorio local de personas: clientes, colegas y proveedores."""

from __future__ import annotations

import logging
import re
from typing import Any

from database import db

logger = logging.getLogger("jarvis.contacts")

SPECS: list[dict[str, Any]] = [
    {
        "name": "save_contact",
        "description": (
            "Guarda o actualiza un contacto: nombre, relación o empresa, teléfono, mail y notas. "
            "Si el nombre ya existe, completa solo los datos nuevos y no borra los que faltan."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nombre de la persona o empresa."},
                "relation_or_company": {
                    "type": "string",
                    "description": "Relación o empresa. Ejemplo: cliente, colega, proveedor.",
                },
                "phone": {"type": "string", "description": "Teléfono, si el usuario lo dijo."},
                "email": {"type": "string", "description": "Correo, si el usuario lo dijo."},
                "notes": {"type": "string", "description": "Dato extra para recordar."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "search_contacts",
        "description": "Busca un contacto por nombre, empresa, teléfono, mail o nota.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Nombre o dato a buscar."},
            },
            "required": ["query"],
        },
    },
]

def _clean(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "relation_or_company": row.get("relation_or_company") or "",
        "phone": row.get("phone") or "",
        "email": row.get("email") or "",
        "notes": row.get("notes") or "",
    }


async def save_contact(
    name: str,
    relation_or_company: str = "",
    phone: str = "",
    email: str = "",
    notes: str = "",
) -> dict[str, Any]:
    clean_name = _clean(name, 120)
    if len(clean_name) < 2:
        return {"ok": False, "error": "El contacto necesita un nombre."}
    incoming = {
        "relation_or_company": _clean(relation_or_company, 160),
        "phone": _clean(phone, 40),
        "email": _clean(email, 160),
        "notes": _clean(notes, 500),
    }
    if incoming["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", incoming["email"]):
        return {"ok": False, "error": "Ese mail no tiene forma de correo."}
    existing = await db.find_contact_by_name(clean_name)
    if existing:
        changes = {key: value for key, value in incoming.items() if value}
        if changes:
            await db.update_contact(int(existing["id"]), changes)
        from tenant import current_user_id

        stored = await db.fetchone(
            "SELECT * FROM contacts WHERE id = ? AND user_id = ?",
            (existing["id"], current_user_id()),
        )
        logger.info("Contacto %s actualizado", existing["id"])
        return {"ok": True, "updated": True, "contact": _public(stored or existing)}
    if not any(incoming.values()):
        return {"ok": False, "error": "Pasame al menos un teléfono, mail, empresa o nota."}
    contact_id = await db.insert_contact(name=clean_name, **incoming)
    from tenant import current_user_id

    stored = await db.fetchone(
        "SELECT * FROM contacts WHERE id = ? AND user_id = ?",
        (contact_id, current_user_id()),
    )
    logger.info("Contacto %s guardado", contact_id)
    return {"ok": True, "updated": False, "contact": _public(stored or {"id": contact_id, "name": clean_name, **incoming})}


async def search_contacts(query: str) -> dict[str, Any]:
    text = _clean(query, 120)
    if len(text) < 2:
        return {"ok": False, "error": "Decime a quién buscar."}
    rows = await db.search_contacts(text, limit=10)
    return {"ok": True, "contacts": [_public(row) for row in rows], "count": len(rows)}
