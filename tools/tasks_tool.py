"""Tareas locales en SQLite, con sincronización opcional a Google Tasks."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime
from typing import Any

from config import RECURRENCE_LABELS
from database import db
from google_auth import GoogleApiError, GoogleReauthRequired, build_service, call_google
from timefmt import (
    as_bool,
    as_int,
    as_int_list,
    human_due,
    iso,
    next_occurrence,
    normalize_category,
    normalize_priority,
    normalize_recurrence,
    parse_datetime,
)

logger = logging.getLogger("jarvis.tasks")

SPECS: list[dict[str, Any]] = [
    {
        "name": "add_task",
        "description": (
            "Crea una tarea local. Categorías: personal, trabajo, desarrollo, hogar. "
            "Prioridad: alta, media, baja. Recurrencia: none, daily, weekly, monthly. "
            "Por defecto también la crea en la lista principal de Google Tasks."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Qué hay que hacer."},
                "due_datetime": {
                    "type": "string",
                    "description": "Vencimiento ISO 8601 o DD-MM-AAAA HH:MM. Vacío si no tiene fecha.",
                },
                "category": {"type": "string", "description": "personal, trabajo, desarrollo u hogar."},
                "priority": {"type": "string", "description": "alta, media o baja."},
                "recurrence": {"type": "string", "description": "none, daily, weekly o monthly."},
                "sync_google_tasks": {
                    "type": "boolean",
                    "description": "False solo si el usuario pide que no se sincronice con Google Tasks.",
                },
            },
            "required": ["title"],
        },
    },
    {
        "name": "list_tasks",
        "description": "Lista tareas locales. status puede ser pending, completed, cancelled, overdue o all.",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Default pending."},
                "category": {"type": "string", "description": "Filtro opcional de categoría."},
            },
            "required": [],
        },
    },
    {
        "name": "complete_task",
        "description": (
            "Marca una tarea como hecha. No pide confirmación. "
            "Si tiene recurrencia, crea sola la próxima instancia."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "ID local de la tarea."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "reschedule_task",
        "description": "Cambia el vencimiento de una tarea pendiente.",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "new_due_datetime": {"type": "string", "description": "Nuevo vencimiento ISO 8601."},
            },
            "required": ["task_id", "new_due_datetime"],
        },
    },
    {
        "name": "delete_tasks",
        "description": (
            "Pide confirmación para cancelar una o varias tareas. NO las borra todavía: "
            "el sistema muestra botones. Usala una sola vez con todos los ids. "
            "Para dar una tarea por hecha usá complete_task, no esta herramienta."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "IDs locales a cancelar.",
                },
            },
            "required": ["task_ids"],
        },
    },
]


def public_task(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": task["id"],
        "title": task["title"],
        "category": task["category"],
        "priority": task["priority"],
        "recurrence": task["recurrence"],
        "status": task["status"],
        "due": task.get("due_datetime"),
        "display": human_due(task.get("due_datetime")),
        "google_synced": bool(task.get("google_task_id")),
    }


def _google_due(due: datetime) -> str:
    # Google Tasks guarda solo la fecha. Se manda la fecha local como medianoche UTC
    # para que el día no se corra al convertir la hora.
    from config import settings

    local = due.astimezone(settings.timezone)
    return local.strftime("%Y-%m-%dT00:00:00.000Z")


def _google_error(exc: Exception) -> str | None:
    if isinstance(exc, GoogleApiError) and exc.status in {404, 410}:
        return None
    if isinstance(exc, GoogleReauthRequired):
        return str(exc)
    return str(exc)[:300]


def _insert_google(title: str, notes: str, due: datetime | None) -> str:
    service = build_service("tasks", "v1")
    body: dict[str, Any] = {"title": title, "notes": notes}
    if due is not None:
        body["due"] = _google_due(due)
    created = call_google(
        lambda: service.tasks().insert(tasklist="@default", body=body).execute()
    )
    return str(created["id"])


def _patch_google(google_task_id: str, body: dict[str, Any]) -> None:
    service = build_service("tasks", "v1")
    call_google(
        lambda: service.tasks()
        .patch(tasklist="@default", task=google_task_id, body=body)
        .execute()
    )


def _delete_google(google_task_id: str) -> None:
    service = build_service("tasks", "v1")
    call_google(
        lambda: service.tasks().delete(tasklist="@default", task=google_task_id).execute()
    )


async def _sync_insert(task_id: int, title: str, notes: str, due: datetime | None) -> str | None:
    try:
        google_id = await asyncio.to_thread(_insert_google, title, notes, due)
    except Exception as exc:
        logger.warning("No sincronizó la tarea %s con Google Tasks: %s", task_id, exc)
        return _google_error(exc) or str(exc)[:300]
    await db.set_google_task_id(task_id, google_id)
    return None


async def add_task(
    title: str,
    due_datetime: str | None = None,
    category: str = "personal",
    priority: str = "media",
    recurrence: str = "none",
    sync_google_tasks: bool = True,
) -> dict[str, Any]:
    title = str(title or "").strip()
    if not title:
        return {"ok": False, "error": "La tarea necesita un título."}
    title = title[:300]
    try:
        category = normalize_category(category or "personal")
        priority = normalize_priority(priority or "media")
        recurrence = normalize_recurrence(recurrence or "none")
        due = parse_datetime(due_datetime) if due_datetime else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    task_id = await db.insert_task(
        title=title,
        category=category,
        due_datetime=iso(due) if due else None,
        recurrence=recurrence,
        priority=priority,
    )
    warning = None
    from tenant import is_owner

    if as_bool(sync_google_tasks, True) and is_owner():
        notes = (
            f"Categoría: {category}\n"
            f"Prioridad: {priority}\n"
            f"Recurrencia: {RECURRENCE_LABELS[recurrence]}"
        )
        warning = await _sync_insert(task_id, title, notes, due)
    task = await db.get_task(task_id) or {
        "id": task_id,
        "title": title,
        "category": category,
        "priority": priority,
        "recurrence": recurrence,
        "status": "pending",
        "due_datetime": iso(due) if due else None,
        "google_task_id": None,
    }
    logger.info("Tarea %s creada", task_id)
    payload: dict[str, Any] = {"ok": True, "task": public_task(task)}
    if warning and "python google_auth.py" in warning:
        payload["reauth"] = True
    if warning:
        payload["google_warning"] = warning
        payload["google_synced"] = False
    else:
        payload["google_synced"] = bool(task and task.get("google_task_id"))
    return payload


async def list_tasks(status: str = "pending", category: str | None = None) -> dict[str, Any]:
    status = (status or "pending").strip().lower()
    if status not in {"pending", "completed", "cancelled", "overdue", "all"}:
        return {
            "ok": False,
            "error": "status tiene que ser pending, completed, cancelled, overdue o all.",
        }
    normalized_category = None
    if category:
        try:
            normalized_category = normalize_category(category)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    rows = await db.list_tasks(status=status, category=normalized_category, limit=31)
    truncated = len(rows) > 30
    return {
        "ok": True,
        "tasks": [public_task(task) for task in rows[:30]],
        "count": min(len(rows), 30),
        "truncated": truncated,
    }


async def complete_task(task_id: int) -> dict[str, Any]:
    try:
        task_id = as_int(task_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "task_id tiene que ser un número."}
    task = await db.get_task(task_id)
    if task is None:
        return {"ok": False, "error": f"No existe la tarea {task_id}."}
    if task["status"] == "completed":
        return {"ok": False, "error": "Esa tarea ya estaba completada."}
    if task["status"] != "pending":
        return {"ok": False, "error": "Esa tarea no está pendiente."}

    await db.mark_task_completed(task_id)
    warning = None
    reauth = False
    if task.get("google_task_id"):
        try:
            await asyncio.to_thread(_patch_google, task["google_task_id"], {"status": "completed"})
        except Exception as exc:
            warning = _google_error(exc)
            reauth = isinstance(exc, GoogleReauthRequired)
            if warning:
                logger.warning("No pude completar la tarea de Google %s: %s", task_id, warning)

    next_payload = None
    if task["recurrence"] != "none":
        nxt = next_occurrence(task.get("due_datetime"), task["recurrence"])
        next_payload = await add_task(
            title=task["title"],
            due_datetime=iso(nxt),
            category=task["category"],
            priority=task["priority"],
            recurrence=task["recurrence"],
            sync_google_tasks=bool(task.get("google_task_id")),
        )
        reauth = reauth or bool(next_payload.get("reauth"))

    result: dict[str, Any] = {
        "ok": True,
        "completed_id": task_id,
        "title": task["title"],
        "next_task": (next_payload or {}).get("task"),
    }
    if warning:
        result["google_warning"] = warning
    if reauth:
        result["reauth"] = True
    return result


async def reschedule_task(task_id: int, new_due_datetime: str) -> dict[str, Any]:
    try:
        task_id = as_int(task_id)
        due = parse_datetime(new_due_datetime)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    task = await db.get_task(task_id)
    if task is None:
        return {"ok": False, "error": f"No existe la tarea {task_id}."}
    if task["status"] != "pending":
        return {"ok": False, "error": "Solo puedo reprogramar tareas pendientes."}
    due_iso = iso(due)
    await db.reschedule_task(task_id, due_iso)
    warning = None
    reauth = False
    if task.get("google_task_id"):
        try:
            await asyncio.to_thread(
                _patch_google, task["google_task_id"], {"due": _google_due(due)}
            )
        except Exception as exc:
            warning = _google_error(exc)
            reauth = isinstance(exc, GoogleReauthRequired)
    updated = await db.get_task(task_id)
    result: dict[str, Any] = {"ok": True, "task": public_task(updated or task)}
    if warning:
        result["google_warning"] = warning
    if reauth:
        result["reauth"] = True
    return result


async def delete_tasks(task_ids: list[int] | str | int) -> dict[str, Any]:
    try:
        ids = list(dict.fromkeys(as_int_list(task_ids)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "task_ids tiene que ser una lista de números."}
    if not ids:
        return {"ok": False, "error": "No pasaste tareas para cancelar."}
    found = await db.get_tasks_by_ids(ids)
    found_ids = {task["id"] for task in found}
    pending = [task for task in found if task["status"] == "pending"]
    missing = [task_id for task_id in ids if task_id not in found_ids]
    if not pending:
        return {
            "ok": False,
            "error": "No hay tareas pendientes con esos ids.",
            "missing": missing,
        }
    lines = ["Vas a cancelar estas tareas:"]
    for task in pending:
        lines.append(f"• #{task['id']} {html.escape(task['title'])} ({html.escape(human_due(task.get('due_datetime')))})")
    if missing:
        lines.append("No encontré: " + ", ".join(f"#{task_id}" for task_id in missing))
    lines.append("Todavía no las cancelé.")
    return {
        "ok": True,
        "confirmation_required": True,
        "executed": False,
        "action": {"type": "delete_tasks", "task_ids": [task["id"] for task in pending]},
        "preview_html": "\n".join(lines),
        "message": (
            "La cancelación NO se ejecutó. El sistema muestra botones Confirmar y Cancelar. "
            "No digas que las tareas ya se borraron."
        ),
    }


async def perform_delete_tasks(task_ids: list[int]) -> dict[str, Any]:
    try:
        ids = list(dict.fromkeys(as_int_list(task_ids)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Ids inválidos."}
    pending = await db.cancel_tasks(ids)
    warnings: list[str] = []
    reauth = False
    for task in pending:
        google_id = task.get("google_task_id")
        if not google_id:
            continue
        try:
            await asyncio.to_thread(_delete_google, google_id)
        except Exception as exc:
            message = _google_error(exc)
            if isinstance(exc, GoogleReauthRequired):
                reauth = True
            if message:
                warnings.append(message)
    result: dict[str, Any] = {
        "ok": True,
        "cancelled": [public_task({**task, "status": "cancelled"}) for task in pending],
        "count": len(pending),
    }
    if warnings:
        result["google_warning"] = warnings[0]
    if reauth:
        result["reauth"] = True
    return result
