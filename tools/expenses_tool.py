"""Gastos locales en pesos o dólares, sin salir de SQLite."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from config import settings
from database import db
from timefmt import format_date, iso, now, parse_datetime

logger = logging.getLogger("jarvis.expenses")

CATEGORIES = ("comida", "servicios", "auto", "hogar", "software", "varios")
_CATEGORY_ALIASES = {
    "comida": "comida",
    "alimento": "comida",
    "alimentos": "comida",
    "super": "comida",
    "supermercado": "comida",
    "restaurant": "comida",
    "restaurante": "comida",
    "delivery": "comida",
    "servicios": "servicios",
    "servicio": "servicios",
    "luz": "servicios",
    "gas": "servicios",
    "internet": "servicios",
    "telefono": "servicios",
    "teléfono": "servicios",
    "auto": "auto",
    "nafta": "auto",
    "combustible": "auto",
    "peaje": "auto",
    "hogar": "hogar",
    "casa": "hogar",
    "software": "software",
    "suscripcion": "software",
    "suscripción": "software",
    "varios": "varios",
    "otro": "varios",
    "otros": "varios",
}
_CURRENCY_ALIASES = {
    "ars": "ARS",
    "peso": "ARS",
    "pesos": "ARS",
    "ars$": "ARS",
    "$": "ARS",
    "usd": "USD",
    "dolar": "USD",
    "dólar": "USD",
    "dolares": "USD",
    "dólares": "USD",
    "uss": "USD",
    "u$s": "USD",
    "us$": "USD",
}

SPECS: list[dict[str, Any]] = [
    {
        "name": "add_expense",
        "description": (
            "Registra un gasto personal en el cuaderno local de Jarvis. "
            "No entra a SimpleObra ni al resumen de una obra. "
            "No lo uses si el gasto es de una obra o tiene que verse en pagado/costo u órdenes de pago: "
            "no hay forma de imputarlo y no hay que decir que quedó en SimpleObra. "
            "currency es ARS o USD. "
            "category es comida, servicios, auto, hogar, software o varios. "
            "date_iso es la fecha del comprobante; si no viene, usa hoy."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "amount": {"type": "number", "description": "Importe, mayor a cero."},
                "currency": {"type": "string", "description": "ARS o USD."},
                "category": {"type": "string", "description": "comida, servicios, auto, hogar, software o varios."},
                "description": {"type": "string", "description": "Comercio o motivo, corto."},
                "date_iso": {"type": "string", "description": "Fecha ISO o DD-MM-AAAA. Vacío significa hoy."},
            },
            "required": ["amount", "description"],
        },
    },
    {
        "name": "get_expenses_summary",
        "description": "Resume los gastos de un mes, separados por categoría y moneda.",
        "parameters": {
            "type": "object",
            "properties": {
                "month": {"type": "integer", "description": "Mes, de 1 a 12. Vacío significa el mes actual."},
                "year": {"type": "integer", "description": "Año de cuatro cifras. Vacío significa este año."},
            },
        },
    },
]


def _amount(value: object) -> float:
    if isinstance(value, bool):
        raise ValueError("El importe tiene que ser un número.")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().replace("$", "").replace(" ", "")
    if not text:
        raise ValueError("Falta el importe.")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    return float(text)


def _currency(value: object) -> str:
    key = str(value or "ARS").strip().lower()
    if key not in _CURRENCY_ALIASES:
        raise ValueError("La moneda tiene que ser ARS o USD.")
    return _CURRENCY_ALIASES[key]


def _category(value: object) -> str:
    key = str(value or "varios").strip().lower()
    if key not in _CATEGORY_ALIASES:
        raise ValueError(
            "La categoría tiene que ser comida, servicios, auto, hogar, software o varios."
        )
    return _CATEGORY_ALIASES[key]


def _day(value: object) -> datetime:
    if value is None or not str(value).strip():
        current = now()
    else:
        current = parse_datetime(str(value))
    return current.astimezone(settings.timezone).replace(hour=0, minute=0, second=0, microsecond=0)


def month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    if month < 1 or month > 12:
        raise ValueError("El mes tiene que ir de 1 a 12.")
    if year < 2000 or year > 2100:
        raise ValueError("El año tiene que tener cuatro cifras.")
    start = datetime(year, month, 1, tzinfo=settings.timezone)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=settings.timezone)
    else:
        end = datetime(year, month + 1, 1, tzinfo=settings.timezone)
    return start, end


def format_money(amount: float, currency: str) -> str:
    sign = "-" if amount < 0 else ""
    whole, frac = f"{abs(amount):.2f}".split(".")
    groups: list[str] = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    return f"{sign}{currency} {'.'.join(reversed(groups))},{frac}"


def _period_label(start: datetime, end: datetime) -> str:
    last = end.astimezone(settings.timezone)
    from datetime import timedelta

    last_day = last - timedelta(days=1)
    return f"{format_date(start)} al {format_date(last_day)}"


async def add_expense(
    amount: object,
    currency: str = "ARS",
    category: str = "varios",
    description: str = "",
    date_iso: str | None = None,
) -> dict[str, Any]:
    try:
        value = _amount(amount)
        code = _currency(currency)
        kind = _category(category)
        spent = _day(date_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if value <= 0 or value > 100_000_000:
        return {"ok": False, "error": "El importe tiene que ser mayor a cero."}
    text = " ".join(str(description or "").split())[:200]
    if len(text) < 2:
        return {"ok": False, "error": "Falta una descripción corta del gasto."}
    expense_id = await db.insert_expense(
        amount=round(value, 2),
        currency=code,
        category=kind,
        description=text,
        spent_on=iso(spent),
    )
    logger.info("Gasto %s guardado", expense_id)
    return {
        "ok": True,
        "stored_in": "gastos_personales",
        "simpleobra": False,
        "note": (
            "Quedó solo en los gastos personales de Jarvis. "
            "No está en SimpleObra ni en el resumen de una obra."
        ),
        "expense": {
            "id": expense_id,
            "amount": round(value, 2),
            "currency": code,
            "category": kind,
            "description": text,
            "display": format_date(spent),
            "money": format_money(value, code),
        },
    }


async def get_expenses_summary(month: int | None = None, year: int | None = None) -> dict[str, Any]:
    current = now()
    try:
        chosen_month = int(month) if month else current.month
        chosen_year = int(year) if year else current.year
        start, end = month_bounds(chosen_year, chosen_month)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    rows = await db.expense_rows_between(iso(start), iso(end))
    totals: dict[str, float] = {}
    counts: dict[tuple[str, str], tuple[float, int]] = {}
    for row in rows:
        code = str(row["currency"])
        kind = str(row["category"])
        amount = float(row["total"] or 0)
        count = int(row["n"] or 0)
        counts[(kind, code)] = (amount, count)
        totals[code] = totals.get(code, 0) + amount
    currencies = [code for code in ("ARS", "USD") if code in totals] or []
    lines = [f"Gastos {_period_label(start, end)}"]
    if not currencies:
        lines.append("Sin gastos en ese mes.")
    for code in currencies:
        lines.append("")
        for kind in CATEGORIES:
            amount, _count = counts.get((kind, code), (0.0, 0))
            lines.append(f"{kind}: {format_money(amount, code)}")
        lines.append(f"Total {code}: {format_money(totals[code], code)}")
    return {
        "ok": True,
        "month": chosen_month,
        "year": chosen_year,
        "period": _period_label(start, end),
        "count": sum(int(row["n"] or 0) for row in rows),
        "totals": {code: round(amount, 2) for code, amount in totals.items()},
        "lines": lines,
    }
