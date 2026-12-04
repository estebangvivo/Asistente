"""Fechas en America/Argentina/Cordoba, formato DD-MM-AAAA y reloj de 24 h."""

from __future__ import annotations

import calendar
import re
from datetime import datetime, time, timedelta

from config import (
    CATEGORY_ALIASES,
    PRIORITY_ALIASES,
    RECURRENCE_ALIASES,
    settings,
)

WEEKDAYS = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)

_NAIVE_FORMATS = (
    "%d-%m-%Y %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)


def now() -> datetime:
    return datetime.now(settings.timezone)


def iso(dt: datetime) -> str:
    return dt.astimezone(settings.timezone).isoformat(timespec="seconds")


def format_datetime(dt: datetime) -> str:
    local = dt.astimezone(settings.timezone)
    weekday = WEEKDAYS[local.weekday()]
    return f"{weekday}, {local.strftime('%d-%m-%Y %H:%M')}"


def format_date(dt: datetime) -> str:
    local = dt.astimezone(settings.timezone)
    return f"{WEEKDAYS[local.weekday()]}, {local.strftime('%d-%m-%Y')}"


def format_clock(dt: datetime) -> str:
    return dt.astimezone(settings.timezone).strftime("%H:%M")


def format_range(start: datetime, end: datetime, all_day: bool = False) -> str:
    start = start.astimezone(settings.timezone)
    end = end.astimezone(settings.timezone)
    if all_day:
        last = end - timedelta(days=1)
        if start.date() == last.date():
            return f"{format_date(start)} (todo el día)"
        return f"{format_date(start)} al {format_date(last)} (todo el día)"
    if start.date() == end.date():
        return (
            f"{WEEKDAYS[start.weekday()]}, {start.strftime('%d-%m-%Y')} "
            f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')}"
        )
    return f"{format_datetime(start)} a {format_datetime(end)}"


def human_due(value: str | None) -> str:
    if not value:
        return "sin fecha"
    try:
        return format_datetime(parse_datetime(value))
    except ValueError:
        return value


def human_delta(target: datetime, reference: datetime | None = None) -> str:
    reference = reference or now()
    minutes = int((target - reference).total_seconds() // 60)
    if minutes < 0:
        minutes = abs(minutes)
        if minutes < 60:
            return f"venció hace {minutes} min"
        hours, mins = divmod(minutes, 60)
        return f"venció hace {hours} h {mins} min"
    if minutes < 60:
        return f"en {minutes} min"
    hours, mins = divmod(minutes, 60)
    return f"en {hours} h {mins} min"


def upcoming_days(days: int = 8) -> str:
    """Ancla explícita para que el modelo no erre 'mañana' o 'el martes'."""
    base = now()
    lines = []
    for offset in range(days):
        current = base + timedelta(days=offset)
        if offset == 0:
            label = "hoy"
        elif offset == 1:
            label = "mañana"
        elif offset == 2:
            label = "pasado mañana"
        else:
            label = ""
        suffix = f" ({label})" if label else ""
        lines.append(f"- {format_date(current)}{suffix}")
    return "\n".join(lines)


def parse_datetime(value: str) -> datetime:
    if value is None:
        raise ValueError("Fecha vacía")
    raw = str(value).strip()
    if not raw:
        raise ValueError("Fecha vacía")
    normalized = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = None
        for fmt in _NAIVE_FORMATS:
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            raise ValueError(
                "No pude interpretar la fecha. Usá ISO 8601 "
                "(2026-12-03T15:30:00-03:00) o DD-MM-AAAA HH:MM."
            )
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=settings.timezone)
    return parsed.astimezone(settings.timezone)


def parse_range_end(value: str) -> datetime:
    raw = str(value).strip()
    parsed = parse_datetime(raw)
    date_only = "T" not in raw and ":" not in raw
    if date_only:
        return parsed.replace(hour=23, minute=59, second=59, microsecond=0)
    return parsed


def parse_hhmm(value: str, fallback: str = "07:30") -> tuple[int, int]:
    try:
        parsed = datetime.strptime(str(value).strip(), "%H:%M")
    except ValueError:
        parsed = datetime.strptime(fallback, "%H:%M")
    return parsed.hour, parsed.minute


def start_of_day(day: datetime | None = None) -> datetime:
    current = day.astimezone(settings.timezone) if day else now()
    return datetime.combine(current.date(), time.min, tzinfo=settings.timezone)


def end_of_day(day: datetime | None = None) -> datetime:
    current = day.astimezone(settings.timezone) if day else now()
    return datetime.combine(current.date(), time(23, 59, 59), tzinfo=settings.timezone)


def tomorrow_morning(hour: int = 9, minute: int = 0) -> datetime:
    target_day = (now() + timedelta(days=1)).date()
    return datetime.combine(target_day, time(hour, minute), tzinfo=settings.timezone)


def add_months(dt: datetime, months: int) -> datetime:
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def next_occurrence(due_value: str | None, recurrence: str) -> datetime:
    base = parse_datetime(due_value) if due_value else now()
    if recurrence == "daily":
        nxt = base + timedelta(days=1)
    elif recurrence == "weekly":
        nxt = base + timedelta(days=7)
    elif recurrence == "monthly":
        nxt = add_months(base, 1)
    else:
        raise ValueError(f"Recurrencia desconocida: {recurrence}")

    current = now()
    guard = 0
    while nxt <= current and guard < 48:
        if recurrence == "daily":
            nxt += timedelta(days=1)
        elif recurrence == "weekly":
            nxt += timedelta(days=7)
        else:
            nxt = add_months(nxt, 1)
        guard += 1
    return nxt


def uptime_text(started_at: datetime) -> str:
    delta = now() - started_at
    total = max(0, int(delta.total_seconds()))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days} d {hours} h {minutes} min"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min"


def as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {
        "1",
        "true",
        "si",
        "sí",
        "yes",
        "y",
        "on",
        "activo",
        "activar",
        "activado",
    }


def as_int(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("No es un entero")
    return int(value)


def as_int_list(value: object) -> list[int]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace(";", ",").split(",")]
        return [int(part) for part in parts if part]
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]
    return [int(item) for item in value]  # type: ignore[union-attr]


def normalize_choice(value: object, aliases: dict[str, str], label: str) -> str:
    key = str(value or "").strip().lower()
    if key not in aliases:
        options = ", ".join(sorted(set(aliases.values())))
        raise ValueError(f"{label} inválida: {value!r}. Opciones: {options}.")
    return aliases[key]


def normalize_category(value: object) -> str:
    return normalize_choice(value, CATEGORY_ALIASES, "Categoría")


def normalize_priority(value: object) -> str:
    return normalize_choice(value, PRIORITY_ALIASES, "Prioridad")


def normalize_recurrence(value: object) -> str:
    return normalize_choice(value, RECURRENCE_ALIASES, "Recurrencia")


def normalize_tags(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        parts = re.split(r"[,;#]", value)
    else:
        try:
            parts = list(value)  # type: ignore[arg-type]
        except TypeError:
            parts = [str(value)]
    clean: list[str] = []
    for part in parts:
        token = str(part).strip().lower().replace(" ", "-")
        token = re.sub(r"[^0-9a-záéíóúñü\-]", "", token)
        if token and token not in clean:
            clean.append(token)
    return ",".join(clean[:8])


def fts_query(text: str) -> str:
    tokens = re.findall(r"\w+", text, flags=re.UNICODE)
    usable = [token for token in tokens if len(token) >= 2][:8]
    if not usable:
        return ""
    return " AND ".join('"' + token.replace('"', "") + '"' for token in usable)


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
