"""Google Calendar: listar, detectar huecos, crear, mover y borrar."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, time, timedelta
from typing import Any

from config import WORK_END_HOUR, WORK_START_HOUR, settings
from google_auth import GoogleApiError, GoogleReauthRequired, GoogleUnavailable, build_service, call_google
from timefmt import (
    as_bool,
    format_range,
    iso,
    now,
    parse_datetime,
    parse_range_end,
)

logger = logging.getLogger("jarvis.calendar")

SPECS: list[dict[str, Any]] = [
    {
        "name": "list_events",
        "description": (
            "Lista eventos del calendario principal de Google entre dos instantes. "
            "Usala para la agenda, para resolver 'el martes' y antes de proponer un horario."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start_date_iso": {
                    "type": "string",
                    "description": "Inicio inclusive. ISO 8601 con offset, o DD-MM-AAAA.",
                },
                "end_date_iso": {
                    "type": "string",
                    "description": "Fin del rango. ISO 8601. Una fecha sola se toma hasta las 23:59.",
                },
            },
            "required": ["start_date_iso", "end_date_iso"],
        },
    },
    {
        "name": "check_availability",
        "description": (
            "Dice si un intervalo se superpone con un evento que ocupa tiempo. "
            "Los eventos de todo el día opacos también cuentan como conflicto."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start_iso": {"type": "string", "description": "Inicio propuesto, ISO 8601."},
                "end_iso": {"type": "string", "description": "Fin propuesto, ISO 8601."},
            },
            "required": ["start_iso", "end_iso"],
        },
    },
    {
        "name": "find_free_slots",
        "description": (
            "Busca huecos libres entre las 08:00 y las 21:00 del día indicado. "
            "Usala cuando el usuario pide un horario sin precisar la hora."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "day_iso": {
                    "type": "string",
                    "description": "Día a revisar, ISO 8601 o DD-MM-AAAA.",
                },
                "duration_minutes": {
                    "type": "integer",
                    "description": "Duración mínima del hueco. Default 30. Entre 15 y 240.",
                },
            },
            "required": ["day_iso"],
        },
    },
    {
        "name": "create_event",
        "description": (
            "Crea un evento en el calendario principal. Si hay conflicto y force no es true, "
            "no crea nada y devuelve la advertencia para consultarle al usuario. "
            "Solo usá force=true si el usuario dijo explícitamente que lo agendes igual."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Título del evento."},
                "start_iso": {"type": "string", "description": "Inicio ISO 8601 con hora."},
                "end_iso": {"type": "string", "description": "Fin ISO 8601 con hora."},
                "description": {"type": "string", "description": "Detalle opcional."},
                "location": {"type": "string", "description": "Lugar opcional."},
                "force": {
                    "type": "boolean",
                    "description": "True solo si el usuario aceptó superponer el horario.",
                },
            },
            "required": ["summary", "start_iso", "end_iso"],
        },
    },
    {
        "name": "delete_or_move_event",
        "description": (
            "Mueve un evento existente o pide confirmación para eliminarlo. "
            "Si delete es true, NO lo borra: el sistema le muestra botones al usuario. "
            "No digas que ya fue eliminado. Para mover, pasá las nuevas horas y delete=false."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "description": "ID devuelto por list_events."},
                "new_start_iso": {"type": "string", "description": "Nuevo inicio, si se mueve."},
                "new_end_iso": {"type": "string", "description": "Nuevo fin, si se mueve."},
                "delete": {"type": "boolean", "description": "True para eliminar, false para mover."},
                "force": {
                    "type": "boolean",
                    "description": "True para mover aunque el nuevo horario se superponga.",
                },
            },
            "required": ["event_id", "delete"],
        },
    },
]


def _guard(func: Any) -> dict[str, Any]:
    try:
        return func()
    except GoogleReauthRequired as exc:
        return {"ok": False, "reauth": True, "error": str(exc)}
    except GoogleUnavailable as exc:
        return {"ok": False, "error": str(exc)}
    except GoogleApiError as exc:
        return {"ok": False, "error": str(exc), "status": exc.status}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.exception("Fallo inesperado en Calendar")
        return {"ok": False, "error": "Calendar falló. El detalle quedó en el log."}


def _user_declined(event: dict[str, Any]) -> bool:
    for attendee in event.get("attendees") or []:
        if attendee.get("self") and attendee.get("responseStatus") == "declined":
            return True
    return False


def _bounds(event: dict[str, Any]) -> tuple[datetime, datetime, bool]:
    start = event.get("start") or {}
    end = event.get("end") or {}
    if "dateTime" in start:
        return parse_datetime(start["dateTime"]), parse_datetime(end["dateTime"]), False
    start_dt = parse_datetime(start["date"])
    end_raw = end.get("date") or start["date"]
    end_dt = parse_datetime(end_raw)
    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(days=1)
    return start_dt, end_dt, True


def _normalize(event: dict[str, Any]) -> dict[str, Any] | None:
    if event.get("status") == "cancelled":
        return None
    try:
        start, end, all_day = _bounds(event)
    except (KeyError, ValueError):
        logger.warning("Evento con fechas ilegibles: %s", event.get("id"))
        return None
    declined = _user_declined(event)
    transparent = event.get("transparency") == "transparent"
    summary = event.get("summary") or "(sin título)"
    return {
        "id": event.get("id"),
        "summary": summary,
        "description": (event.get("description") or "")[:500],
        "location": event.get("location") or "",
        "start": iso(start),
        "end": iso(end),
        "all_day": all_day,
        "blocks_time": (not declined) and (not transparent),
        "declined": declined,
        "display": format_range(start, end, all_day),
        "html_link": event.get("htmlLink") or "",
    }


def _overlaps(start: datetime, end: datetime, event: dict[str, Any]) -> bool:
    event_start = parse_datetime(event["start"])
    event_end = parse_datetime(event["end"])
    return start < event_end and end > event_start


def _list_sync(start: datetime, end: datetime) -> dict[str, Any]:
    if end <= start:
        return {"ok": False, "error": "El fin del rango tiene que ser posterior al inicio."}
    if end - start > timedelta(days=62):
        return {"ok": False, "error": "El rango máximo para listar es de 62 días."}

    def _run() -> dict[str, Any]:
        service = build_service("calendar", "v3")
        items: list[dict[str, Any]] = []
        page_token = None
        while len(items) < 100:
            token = page_token

            def _page(page: str | None = token) -> dict[str, Any]:
                return (
                    service.events()
                    .list(
                        calendarId="primary",
                        timeMin=iso(start),
                        timeMax=iso(end),
                        singleEvents=True,
                        orderBy="startTime",
                        maxResults=50,
                        pageToken=page,
                    )
                    .execute()
                )

            response = call_google(_page)
            for raw in response.get("items", []):
                normalized = _normalize(raw)
                if normalized:
                    items.append(normalized)
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return {
            "ok": True,
            "events": items,
            "count": len(items),
            "truncated": bool(page_token),
        }

    return _guard(_run)


def _conflicts(start: datetime, end: datetime, ignore_event_id: str | None = None) -> dict[str, Any]:
    listed = _list_sync(start, end)
    if not listed.get("ok"):
        return listed
    blocking = []
    for event in listed["events"]:
        if ignore_event_id and event["id"] == ignore_event_id:
            continue
        if not event["blocks_time"]:
            continue
        if _overlaps(start, end, event):
            blocking.append(
                {
                    "id": event["id"],
                    "summary": event["summary"],
                    "display": event["display"],
                    "all_day": event["all_day"],
                }
            )
    return {"ok": True, "free": not blocking, "conflicts": blocking}


def compute_free_slots(
    events: list[dict[str, Any]],
    day: datetime,
    duration_minutes: int = 30,
) -> list[dict[str, str]]:
    local_day = day.astimezone(settings.timezone)
    window_start = datetime.combine(
        local_day.date(), time(WORK_START_HOUR, 0), tzinfo=settings.timezone
    )
    window_end = datetime.combine(
        local_day.date(), time(WORK_END_HOUR, 0), tzinfo=settings.timezone
    )
    current = now().astimezone(settings.timezone).replace(second=0, microsecond=0)
    if local_day.date() == current.date():
        window_start = max(window_start, current)
    if window_start >= window_end:
        return []
    busy: list[tuple[datetime, datetime]] = []
    for event in events:
        if not event.get("blocks_time"):
            continue
        start = parse_datetime(event["start"])
        end = parse_datetime(event["end"])
        if end <= window_start or start >= window_end:
            continue
        busy.append((max(start, window_start), min(end, window_end)))
    busy.sort()
    merged: list[list[datetime]] = []
    for start, end in busy:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)

    slots: list[dict[str, str]] = []
    cursor = window_start
    minimum = timedelta(minutes=duration_minutes)
    for start, end in merged:
        if start - cursor >= minimum:
            slots.append({"start": iso(cursor), "end": iso(start), "display": format_range(cursor, start)})
        cursor = max(cursor, end)
    if window_end - cursor >= minimum:
        slots.append(
            {"start": iso(cursor), "end": iso(window_end), "display": format_range(cursor, window_end)}
        )
    return slots


def _get_event_sync(event_id: str) -> dict[str, Any]:
    service = build_service("calendar", "v3")
    raw = call_google(
        lambda: service.events().get(calendarId="primary", eventId=event_id).execute()
    )
    normalized = _normalize(raw)
    if not normalized:
        raise GoogleApiError(404, "No encontré ese evento.")
    return normalized


def _confirmation(event: dict[str, Any]) -> dict[str, Any]:
    summary = html.escape(event["summary"])
    return {
        "ok": True,
        "confirmation_required": True,
        "executed": False,
        "action": {"type": "delete_event", "event_id": event["id"]},
        "preview_html": (
            f"Vas a eliminar <b>{summary}</b> ({html.escape(event['display'])}). "
            "Todavía no lo borré."
        ),
        "message": (
            "La eliminación NO se ejecutó. El sistema muestra botones Confirmar y Cancelar. "
            "Pedile al usuario que use esos botones. No digas que el evento ya se borró."
        ),
    }


def _create_sync(
    summary: str,
    start: datetime,
    end: datetime,
    description: str,
    location: str,
    force: bool,
) -> dict[str, Any]:
    summary = summary.strip()
    if not summary:
        return {"ok": False, "error": "Falta el título del evento."}
    if end <= start:
        return {"ok": False, "error": "La hora de fin tiene que ser posterior a la de inicio."}
    if end - start > timedelta(days=14):
        return {"ok": False, "error": "El evento no puede durar más de 14 días."}

    availability = _conflicts(start, end)
    if not availability.get("ok"):
        return availability
    if availability["conflicts"] and not force:
        return {
            "ok": False,
            "created": False,
            "conflict": True,
            "conflicts": availability["conflicts"],
            "message": (
                "No creé el evento porque se superpone con otro. "
                "Preguntale al usuario si quiere forzarlo. Solo si lo confirma, "
                "volvé a llamar create_event con force=true."
            ),
        }

    body: dict[str, Any] = {
        "summary": summary[:200],
        "start": {"dateTime": iso(start), "timeZone": settings.timezone_name},
        "end": {"dateTime": iso(end), "timeZone": settings.timezone_name},
    }
    if description.strip():
        body["description"] = description.strip()[:2000]
    if location.strip():
        body["location"] = location.strip()[:300]

    def _run() -> dict[str, Any]:
        service = build_service("calendar", "v3")
        created = call_google(
            lambda: service.events().insert(calendarId="primary", body=body).execute()
        )
        normalized = _normalize(created) or {}
        return {
            "ok": True,
            "created": True,
            "forced": bool(force and availability["conflicts"]),
            "conflicts": availability["conflicts"],
            "event": normalized,
        }

    return _guard(_run)


def _move_sync(
    event_id: str,
    start: datetime,
    end: datetime,
    *,
    all_day: bool,
    force: bool,
) -> dict[str, Any]:
    if end <= start:
        return {"ok": False, "error": "La hora de fin tiene que ser posterior a la de inicio."}
    availability = _conflicts(start, end, ignore_event_id=event_id)
    if not availability.get("ok"):
        return availability
    if availability["conflicts"] and not force:
        return {
            "ok": False,
            "moved": False,
            "conflict": True,
            "conflicts": availability["conflicts"],
            "message": "No moví el evento: el nuevo horario se superpone con otro.",
        }

    if all_day:
        body = {
            "start": {"date": start.date().isoformat()},
            "end": {"date": end.date().isoformat()},
        }
    else:
        body = {
            "start": {"dateTime": iso(start), "timeZone": settings.timezone_name},
            "end": {"dateTime": iso(end), "timeZone": settings.timezone_name},
        }

    def _run() -> dict[str, Any]:
        service = build_service("calendar", "v3")
        updated = call_google(
            lambda: service.events()
            .patch(calendarId="primary", eventId=event_id, body=body)
            .execute()
        )
        normalized = _normalize(updated) or {}
        return {"ok": True, "moved": True, "event": normalized, "conflicts": availability["conflicts"]}

    return _guard(_run)


def _delete_sync(event_id: str) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        service = build_service("calendar", "v3")
        try:
            call_google(
                lambda: service.events().delete(calendarId="primary", eventId=event_id).execute()
            )
        except GoogleApiError as exc:
            if exc.status in {404, 410}:
                return {"ok": True, "deleted": True, "already_gone": True}
            raise
        return {"ok": True, "deleted": True}

    return _guard(_run)


async def list_events(start_date_iso: str, end_date_iso: str) -> dict[str, Any]:
    try:
        start = parse_datetime(start_date_iso)
        end = parse_range_end(end_date_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(_list_sync, start, end)


async def check_availability(start_iso: str, end_iso: str) -> dict[str, Any]:
    try:
        start = parse_datetime(start_iso)
        end = parse_datetime(end_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(_conflicts, start, end, None)


async def find_free_slots(day_iso: str, duration_minutes: int = 30) -> dict[str, Any]:
    try:
        day = parse_datetime(day_iso)
        duration = int(duration_minutes)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"No pude leer el día o la duración: {exc}"}
    duration = min(240, max(15, duration))
    start = datetime.combine(day.date(), time.min, tzinfo=settings.timezone)
    listed = await list_events(iso(start), iso(start + timedelta(days=1)))
    if not listed.get("ok"):
        return listed
    slots = compute_free_slots(listed["events"], day, duration)
    return {
        "ok": True,
        "date": day.astimezone(settings.timezone).strftime("%d-%m-%Y"),
        "duration_minutes": duration,
        "slots": slots,
    }


async def create_event(
    summary: str,
    start_iso: str,
    end_iso: str,
    description: str = "",
    location: str = "",
    force: bool = False,
) -> dict[str, Any]:
    try:
        start = parse_datetime(start_iso)
        end = parse_datetime(end_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        _create_sync,
        summary,
        start,
        end,
        description or "",
        location or "",
        as_bool(force),
    )


async def delete_or_move_event(
    event_id: str,
    new_start_iso: str | None = None,
    new_end_iso: str | None = None,
    delete: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    event_id = str(event_id or "").strip()
    if not event_id:
        return {"ok": False, "error": "Falta el event_id."}
    if as_bool(delete):
        def _prepare() -> dict[str, Any]:
            event = _get_event_sync(event_id)
            return _confirmation(event)

        return await asyncio.to_thread(_guard, _prepare)

    if not new_start_iso or not new_end_iso:
        return {"ok": False, "error": "Para mover el evento pasá new_start_iso y new_end_iso."}
    try:
        start = parse_datetime(new_start_iso)
        end = parse_datetime(new_end_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await move_event(event_id, iso(start), iso(end), all_day=False, force=as_bool(force))


async def move_event(
    event_id: str,
    new_start_iso: str,
    new_end_iso: str,
    *,
    all_day: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    try:
        start = parse_datetime(new_start_iso)
        end = parse_datetime(new_end_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(_move_sync, event_id, start, end, all_day=all_day, force=force)


async def perform_delete_event(event_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_delete_sync, event_id)


async def get_event(event_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_guard, lambda: _get_event_sync(event_id))
