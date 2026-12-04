"""Lectura de correos importantes o no leídos. Jarvis nunca envía mail."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from email.header import decode_header, make_header
from typing import Any

from google_auth import GoogleApiError, GoogleReauthRequired, GoogleUnavailable, build_service, call_google
from timefmt import now

logger = logging.getLogger("jarvis.gmail")

_NOISE = (
    "-category:promotions -category:social "
    "-from:linkedin.com -from:noreply@email.openai.com "
    '-subject:"ha reaccionado"'
)
_RECEIPT_HINTS = (
    "santander",
    "mercado pago",
    "mercadopago",
    "stripe",
    "railway",
    "comprobante",
    "recibo",
    "factura",
    "débito",
    "debito",
    "pagaste",
    "te debitamos",
    "pago realizado",
)

SPECS: list[dict[str, Any]] = [
    {
        "name": "get_recent_important_emails",
        "description": (
            "Lee asunto, remitente y un extracto de correos importantes o no leídos recientes. "
            "Es solo lectura. No responde ni borra mails."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "hours_back": {
                    "type": "integer",
                    "description": "Cuántas horas hacia atrás mirar. Default 14. Máximo 168.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Cantidad máxima de correos. Default 8. Máximo 15.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_emails",
        "description": (
            "Busca correos por remitente, asunto o palabras. Solo lectura. "
            "Sirve para '¿me llegó un mail de...?' o 'buscá el último recibo de...'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Qué buscar, por ejemplo from:santander recibo."},
                "max_results": {"type": "integer", "description": "Cantidad máxima. Default 5. Máximo 10."},
            },
            "required": ["query"],
        },
    },
]


def _decode(value: str) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _header_map(message: dict[str, Any]) -> dict[str, str]:
    headers = (message.get("payload") or {}).get("headers") or []
    found: dict[str, str] = {}
    for header in headers:
        name = str(header.get("name") or "").lower()
        if name in {"from", "subject", "date"}:
            found[name] = _decode(str(header.get("value") or ""))
    return found


def _blob(mail: dict[str, str]) -> str:
    return f"{mail.get('from', '')} {mail.get('subject', '')} {mail.get('snippet', '')}".lower()


def _category_for(blob: str) -> str:
    if any(word in blob for word in ("stripe", "railway", "github", "software", "suscrip")):
        return "software"
    if any(word in blob for word in ("luz", "gas", "internet", "telefono", "teléfono", "edesur", "ecogas", "agua")):
        return "servicios"
    if any(word in blob for word in ("ypf", "nafta", "shell", "axion", "peaje")):
        return "auto"
    return "varios"


def _amount_in(blob: str) -> tuple[float, str] | None:
    import re

    patterns = (
        (r"(?:usd|u\$s|us\$)\s*([0-9][0-9.]*(?:,[0-9]{1,2})?)", "USD"),
        (r"(?:ars|\$)\s*([0-9][0-9.]*(?:,[0-9]{1,2})?)", "ARS"),
        (r"([0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{2})", "ARS"),
    )
    for pattern, currency in patterns:
        match = re.search(pattern, blob, flags=re.IGNORECASE)
        if not match:
            continue
        raw = match.group(1).strip(".")
        try:
            if "," in raw:
                amount = float(raw.replace(".", "").replace(",", "."))
            elif raw.count(".") > 1 or (
                raw.count(".") == 1 and len(raw.split(".")[-1]) == 3
            ):
                amount = float(raw.replace(".", ""))
            else:
                amount = float(raw)
            amount = round(amount, 2)
        except ValueError:
            continue
        if 0 < amount <= 100_000_000:
            return amount, currency
    return None


def _receipt_for(mail: dict[str, str]) -> dict[str, Any] | None:
    blob = _blob(mail)
    if not any(hint in blob for hint in _RECEIPT_HINTS):
        return None
    parsed = _amount_in(blob)
    if parsed is None:
        return None
    amount, currency = parsed
    whole, frac = f"{amount:.2f}".split(".")
    groups: list[str] = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    label = f"{'.'.join(reversed(groups))},{frac}"
    subject = " ".join((mail.get("subject") or "").split())[:120]
    sender = " ".join((mail.get("from") or "").split())[:80]
    description = subject or sender or "Comprobante"
    return {
        "amount": amount,
        "currency": currency,
        "category": _category_for(blob),
        "description": description,
        "amount_label": label,
    }


def _decorate(emails: list[dict[str, str]]) -> list[dict[str, Any]]:
    decorated: list[dict[str, Any]] = []
    for mail in emails:
        item = dict(mail)
        receipt = _receipt_for(mail)
        if receipt:
            item["receipt"] = receipt
        decorated.append(item)
    return decorated


def _list_sync(query: str, max_results: int) -> dict[str, Any]:
    service = build_service("gmail", "v1")
    listed = call_google(
        lambda: service.users()
        .messages()
        .list(userId="me", q=query, maxResults=max_results)
        .execute()
    )
    emails: list[dict[str, str]] = []
    for item in listed.get("messages") or []:
        message = call_google(
            lambda item_id=item["id"]: service.users()
            .messages()
            .get(
                userId="me",
                id=item_id,
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            )
            .execute()
        )
        headers = _header_map(message)
        emails.append(
            {
                "from": headers.get("from", ""),
                "subject": headers.get("subject") or "(sin asunto)",
                "snippet": (message.get("snippet") or "")[:180],
                "date": headers.get("date", ""),
            }
        )
    decorated = _decorate(emails)
    receipts = [mail["receipt"] for mail in decorated if mail.get("receipt")]
    return {"ok": True, "emails": decorated, "count": len(decorated), "receipts": receipts}


def _fetch_sync(hours_back: int, max_results: int) -> dict[str, Any]:
    after = int((now() - timedelta(hours=hours_back)).timestamp())
    query = f"(is:important OR is:unread) after:{after} {_NOISE}"
    return _list_sync(query, max_results)


def _search_sync(query: str, max_results: int) -> dict[str, Any]:
    return _list_sync(f"{query} {_NOISE}", max_results)


async def get_recent_important_emails(
    hours_back: int = 14,
    max_results: int = 8,
) -> dict[str, Any]:
    try:
        hours = min(168, max(1, int(hours_back)))
        limit = min(15, max(1, int(max_results)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "hours_back y max_results tienen que ser números."}
    try:
        return await asyncio.to_thread(_fetch_sync, hours, limit)
    except GoogleReauthRequired as exc:
        return {"ok": False, "reauth": True, "error": str(exc), "emails": []}
    except GoogleUnavailable as exc:
        return {"ok": False, "error": str(exc), "emails": []}
    except GoogleApiError as exc:
        return {"ok": False, "error": str(exc), "emails": []}
    except Exception:
        logger.exception("No pude leer Gmail")
        return {"ok": False, "error": "Gmail falló. El detalle quedó en el log.", "emails": []}


async def search_emails(query: str, max_results: int = 5) -> dict[str, Any]:
    text = " ".join(str(query or "").split())
    if len(text) < 2:
        return {"ok": False, "error": "Decime qué mail buscar.", "emails": []}
    if len(text) > 180:
        text = text[:180]
    try:
        limit = min(10, max(1, int(max_results)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "max_results tiene que ser un número.", "emails": []}
    try:
        return await asyncio.to_thread(_search_sync, text, limit)
    except GoogleReauthRequired as exc:
        return {"ok": False, "reauth": True, "error": str(exc), "emails": []}
    except GoogleUnavailable as exc:
        return {"ok": False, "error": str(exc), "emails": []}
    except GoogleApiError as exc:
        return {"ok": False, "error": str(exc), "emails": []}
    except Exception:
        logger.exception("No pude buscar en Gmail")
        return {"ok": False, "error": "Gmail falló. El detalle quedó en el log.", "emails": []}
