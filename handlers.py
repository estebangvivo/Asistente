"""Comandos, mensajes y botones de Telegram. Lo que no necesita el modelo no lo llama."""

from __future__ import annotations

import asyncio
import csv
import ctypes
import json
import logging
import os
import zipfile
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agent import JarvisAgent, execute_confirmed_action
from config import BACKUP_DIR, RECURRENCE_LABELS, VERSION, settings
from database import db
from google_auth import ping, token_status
from messaging import escape, send_html
from scheduler import (
    dismiss_watch_action,
    expense_keyboard,
    get_engine,
    is_quiet,
    run_watch_action,
    toggle_quiet,
)
from tenant import current_profile, current_user_id, is_owner, use_user
from timefmt import (
    end_of_day,
    start_of_day,
    format_date,
    format_datetime,
    human_due,
    iso,
    now,
    parse_datetime,
    tomorrow_morning,
    uptime_text,
)
from tools import calendar_tool
from tools.cash_tool import accept_pasted_token, find_token, resolve_project, strip_token
from tools.expenses_tool import add_expense, get_expenses_summary
from tools.notes_tool import recent_notes
from tools.tasks_tool import complete_task, reschedule_task

logger = logging.getLogger("jarvis.telegram")

_agent = JarvisAgent()
_MAX_MEDIA = 15 * 1024 * 1024
_PRIVATE = filters.ChatType.PRIVATE
_CONFIRM_WORDS = {"confirmar", "confirmo", "confirma", "confirmá", "confirme", "ok", "dale", "sí", "si"}
_CANCEL_WORDS = {"cancelar", "cancela", "cancelá"}


def _guarded(callback):
    async def inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await _bind(update):
            return None
        return await callback(update, context)

    return inner


async def _bind(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None or chat.type != "private":
        return False
    row = await db.get_user(user.id)
    if row is None:
        if update.callback_query:
            await update.callback_query.answer("No autorizado", show_alert=True)
        elif update.message:
            await update.message.reply_text("Este asistente es privado.")
        return False
    use_user(int(row["telegram_id"]), row)
    return True

_VOICE_HINT = (
    "El usuario mandó una nota de voz en audio/ogg. "
    "Entendé lo que dice y ejecutá el pedido con las herramientas. "
    "Si es solo algo para recordar, guardalo con save_note. "
    "Si falta un dato imprescindible, preguntá una sola cosa."
)
_FILE_HINT = (
    "El usuario mandó una imagen o un PDF. El archivo va adjunto junto con el texto.\n"
    "Leé solo lo que está escrito.\n"
    "Si es un ticket, factura, transferencia o comprobante de todos los días, registralo con add_expense: "
    "monto, moneda ARS o USD, categoría (comida, servicios, auto, hogar, software o varios), "
    "descripción corta y la fecha visible en date_iso con offset -03:00. "
    "Si la categoría no es obvia, usá varios. Si no hay fecha, no inventes una.\n"
    "Si el comprobante es un gasto o un cobro de una obra, usá add_cash_movement con project "
    "(código o nombre). No uses add_expense ni la palabra varios.\n"
    "Si es una factura de compra de una obra, usá upload_purchase_invoice. "
    "Si es un cheque, usá upload_check_receipt con los datos que se lean. "
    "No inventes número de cheque, banco, monto ni vencimiento. "
    "No digas que quedó cargado hasta que la herramienta devuelva saved true y el id.\n"
    "Si es un flyer o una invitación con fecha y hora, agendalo con create_event "
    "después de revisar disponibilidad. Si falta la hora, preguntá una sola cosa.\n"
    "Si hay un teléfono o un mail de una persona, usá save_contact.\n"
    "Si es un dato suelto, usá save_note.\n"
    "No inventes montos, horarios ni teléfonos."
)


def register(application: Application) -> None:
    application.add_handler(CommandHandler("start", _guarded(cmd_start), filters=_PRIVATE))
    application.add_handler(CommandHandler("hoy", _guarded(cmd_hoy), filters=_PRIVATE))
    application.add_handler(CommandHandler("tareas", _guarded(cmd_tareas), filters=_PRIVATE))
    application.add_handler(CommandHandler("notas", _guarded(cmd_notas), filters=_PRIVATE))
    application.add_handler(CommandHandler("gastos", _guarded(cmd_gastos), filters=_PRIVATE))
    application.add_handler(CommandHandler("semana", _guarded(cmd_semana), filters=_PRIVATE))
    application.add_handler(CommandHandler("exportar", _guarded(cmd_exportar), filters=_PRIVATE))
    application.add_handler(CommandHandler("silencio", _guarded(cmd_silencio), filters=_PRIVATE))
    application.add_handler(CommandHandler("estado", _guarded(cmd_estado), filters=_PRIVATE))
    application.add_handler(CommandHandler("test_briefing", _guarded(cmd_test_briefing), filters=_PRIVATE))
    application.add_handler(MessageHandler(_PRIVATE & filters.VOICE, _guarded(on_voice)))
    application.add_handler(MessageHandler(_PRIVATE & filters.AUDIO, _guarded(on_audio)))
    application.add_handler(MessageHandler(_PRIVATE & filters.PHOTO, _guarded(on_photo)))
    application.add_handler(MessageHandler(_PRIVATE & filters.Document.ALL, _guarded(on_document)))
    application.add_handler(MessageHandler(_PRIVATE & filters.TEXT & ~filters.COMMAND, _guarded(on_text)))
    application.add_handler(MessageHandler(_PRIVATE & filters.COMMAND, _guarded(on_unknown)))
    application.add_handler(CallbackQueryHandler(_guarded(on_callback), pattern=r"^(tc|ts|tm|ea|es|em|ok|no|ra|gx|wh|wn):"))
    application.add_error_handler(on_error)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error procesando un update", exc_info=context.error)
    chat = update.effective_chat if isinstance(update, Update) else None
    if chat is None:
        return
    try:
        await context.bot.send_message(chat.id, "Se me trabó algo de este lado. Probá de nuevo.")
    except Exception:
        logger.exception("No pude avisar el error al chat")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    profile = current_profile() or {}
    bot_name = str(profile.get("assistant_name") or "Jarvis").strip() or "Jarvis"
    hello = f"{bot_name} en línea."
    if profile.get("name") and not is_owner():
        hello = f"Hola {profile['name']}. Soy {bot_name}."
    text = (
        f"<b>{escape(hello)}</b>\n\n"
        "Escribime como a una persona: agendá, anotá, recordame, mové, buscá.\n"
        "También leo notas de voz, fotos y PDF.\n\n"
        "/hoy — agenda de hoy y tareas que vencen\n"
        "/tareas — pendientes, con botón para completar\n"
        "/notas — últimas notas\n"
        "/gastos — resumen del mes, sin usar el modelo\n"
        "/semana — agenda y tareas de los próximos 7 días\n"
        "/exportar — copia CSV de tareas, notas, contactos y gastos\n"
        "/silencio — pausa o reactiva briefing, propuestas, radar y cierre\n"
        "/estado — uptime, memoria, Google, token y backup\n"
        "/test_briefing — arma el briefing ahora\n\n"
        "Borrar un evento o cancelar tareas pide confirmación con botones."
    )
    await send_html(context.bot, update.effective_chat.id, text)


async def cmd_hoy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    current = now()
    start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    if is_owner():
        events_result = await calendar_tool.list_events(iso(start), iso(end_of_day(current)))
    else:
        events_result = None
    tasks = await db.tasks_open_until(iso(end_of_day(current)))
    lines = [f"<b>Hoy — {escape(format_date(current))}</b>", "", "<b>Agenda</b>"]
    if events_result is None:
        lines.append("Tu calendario todavía no está conectado.")
    elif not events_result.get("ok"):
        lines.append(escape(events_result.get("error") or "No pude leer el calendario."))
    else:
        visible = [event for event in events_result.get("events", []) if not event.get("declined")]
        if not visible:
            lines.append("Sin eventos.")
        for event in visible:
            where = f" · {escape(event['location'])}" if event.get("location") else ""
            lines.append(f"• {escape(event['display'])} — {escape(event['summary'])}{where}")
    lines.append("")
    lines.append("<b>Tareas de hoy y vencidas</b>")
    if not tasks:
        lines.append("Nada pendiente para hoy.")
    for task in tasks[:20]:
        lines.append(_task_line(task))
    if len(tasks) > 20:
        lines.append(f"…y {len(tasks) - 20} más. Miralas con /tareas.")
    pending = await db.count_pending()
    lines.append(f"\nPendientes en total: {pending}.")
    await send_html(context.bot, update.effective_chat.id, "\n".join(lines))


async def cmd_tareas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tasks = await db.list_tasks(status="pending", limit=16)
    if not tasks:
        await send_html(context.bot, update.effective_chat.id, "No tenés tareas pendientes.")
        return
    shown = tasks[:15]
    lines = ["<b>Tareas pendientes</b>", ""]
    for task in shown:
        lines.append(_task_line(task))
    if len(tasks) > 15:
        lines.append("\nHay más. Pedime filtrar por categoría.")
    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    for task in shown:
        current_row.append(InlineKeyboardButton(f"✅ {task['id']}", callback_data=f"tc:{task['id']}"))
        if len(current_row) == 3:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    await send_html(
        context.bot,
        update.effective_chat.id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def cmd_notas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    notes = await recent_notes(10)
    if not notes:
        await send_html(context.bot, update.effective_chat.id, "Todavía no guardaste notas.")
        return
    lines = ["<b>Notas recientes</b>", ""]
    for note in notes:
        tags = " ".join(f"#{escape(tag)}" for tag in note["tags"])
        body = note["content"].replace("\n", " ")
        if len(body) > 180:
            body = body[:180] + "…"
        suffix = f" {tags}" if tags else ""
        lines.append(f"• #{note['id']} {escape(note['display'])}{suffix}\n{escape(body)}")
    await send_html(context.bot, update.effective_chat.id, "\n\n".join(lines))


async def cmd_silencio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    enabled = await toggle_quiet()
    if enabled:
        text = (
            "Modo silencio activado. No voy a mandar briefing, propuestas, radar ni cierre "
            "hasta que lo desactives con /silencio."
        )
    else:
        text = "Modo silencio desactivado. Vuelven las notificaciones proactivas."
    logger.info("Modo silencio: %s", "on" if enabled else "off")
    await send_html(context.bot, update.effective_chat.id, text)


async def cmd_gastos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    summary = await get_expenses_summary()
    if not summary.get("ok"):
        await send_html(
            context.bot,
            update.effective_chat.id,
            escape(summary.get("error") or "No pude armar el resumen."),
        )
        return
    lines = [f"<b>{escape(line)}</b>" if index == 0 else escape(line) for index, line in enumerate(summary["lines"])]
    await send_html(context.bot, update.effective_chat.id, "\n".join(lines))


async def cmd_semana(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    current = now()
    start = start_of_day(current)
    end = end_of_day(start + timedelta(days=6))
    if is_owner():
        events_result = await calendar_tool.list_events(iso(start), iso(end))
    else:
        events_result = {"ok": True, "events": []}
    tasks = await db.tasks_in_window(iso(start), iso(end))
    lines = [f"<b>Semana — {escape(format_date(start))} al {escape(format_date(end))}</b>"]
    if not events_result.get("ok"):
        lines.append(escape(events_result.get("error") or "No pude leer el calendario."))
    events = [event for event in events_result.get("events", []) if not event.get("declined")] if events_result.get("ok") else []
    for offset in range(7):
        day = start + timedelta(days=offset)
        key = day.date()
        lines.append("")
        lines.append(f"<b>{escape(format_date(day))}</b>")
        day_events = []
        for event in events:
            try:
                event_day = parse_datetime(event["start"]).astimezone(settings.timezone).date()
            except (KeyError, ValueError):
                continue
            if event_day == key:
                day_events.append(event)
        day_tasks = []
        for task in tasks:
            try:
                task_day = parse_datetime(task["due_datetime"]).astimezone(settings.timezone).date()
            except (TypeError, ValueError):
                continue
            if task_day == key:
                day_tasks.append(task)
        if not day_events and not day_tasks:
            lines.append("Sin tareas." if not is_owner() else "Libre.")
            continue
        for event in day_events:
            where = f" · {escape(event['location'])}" if event.get("location") else ""
            lines.append(f"• {escape(event['display'])} — {escape(event['summary'])}{where}")
        for task in day_tasks:
            lines.append(
                f"• tarea [{escape(task['priority'])}] {escape(task['title'])} — "
                f"{escape(human_due(task.get('due_datetime')))}"
            )
    await send_html(context.bot, update.effective_chat.id, "\n".join(lines))


async def cmd_exportar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tables = {
        "tasks": await db.fetchall("SELECT * FROM tasks WHERE user_id = ? ORDER BY id", (update.effective_user.id,)),
        "notes": await db.fetchall("SELECT * FROM notes WHERE user_id = ? ORDER BY id", (update.effective_user.id,)),
        "contacts": await db.fetchall("SELECT * FROM contacts WHERE user_id = ? ORDER BY id", (update.effective_user.id,)),
        "expenses": await db.fetchall("SELECT * FROM expenses WHERE user_id = ? ORDER BY id", (update.effective_user.id,)),
    }
    blob = BytesIO()
    with zipfile.ZipFile(blob, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, rows in tables.items():
            buffer = StringIO()
            fieldnames = list(rows[0].keys()) if rows else _EXPORT_COLUMNS[name]
            writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"{name}.csv", buffer.getvalue().encode("utf-8-sig"))
    blob.seek(0)
    filename = f"jarvis-{now().strftime('%d-%m-%Y')}.zip"
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=InputFile(blob, filename=filename),
        caption="Tareas, notas, contactos y gastos en CSV.",
    )


async def cmd_test_briefing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine = context.application.bot_data.get("engine") or get_engine()
    if engine is None:
        await send_html(context.bot, update.effective_chat.id, "El scheduler todavía no arrancó.")
        return
    await send_html(
        context.bot,
        update.effective_chat.id,
        "Armo el briefing ahora." if not is_owner() else "Armo el briefing ahora, con Calendar, Tasks, Gmail y el resumen.",
    )
    try:
        await engine.run_briefing_now()
    except Exception:
        logger.exception("Falló el briefing de prueba")
        await send_html(
            context.bot,
            update.effective_chat.id,
            "El briefing de prueba falló. El detalle quedó en el log y el bot sigue en línea.",
        )


async def cmd_estado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    started = context.application.bot_data.get("started_at")
    uptime = uptime_text(started) if started else "recién arrancado"
    if is_owner():
        try:
            google = await asyncio.wait_for(asyncio.to_thread(ping), timeout=25)
        except TimeoutError:
            google = {"calendar": "sin respuesta", "tasks": "sin respuesta", "gmail": "sin respuesta"}
        token = token_status()
    else:
        google = {}
        token = {"state": "sin conectar", "detail": "Esta cuenta todavía no tiene Google."}
    pending = await db.count_pending()
    notes = await db.count_notes()
    contacts = await db.count_contacts()
    expenses = await get_expenses_summary()
    expense_count = expenses.get("count", 0) if expenses.get("ok") else "?"
    quiet = "sí" if await is_quiet() else "no"
    backups = sorted(BACKUP_DIR.glob("jarvis-*.db.gz"))
    if backups:
        latest = backups[-1]
        modified = datetime_from_timestamp(latest.stat().st_mtime)
        backup_line = (
            f"{escape(latest.name)} · {escape(format_datetime(modified))} · "
            f"{escape(_format_size(latest.stat().st_size))}"
        )
    else:
        backup_line = "todavía no hay"
    engine = context.application.bot_data.get("engine") or get_engine()
    lines = [
        f"<b>Jarvis {escape(VERSION)}</b>",
        f"Activo hace: {escape(uptime)}",
        f"Memoria del proceso: {escape(_memory_mb())}",
        f"Zona horaria: {escape(settings.timezone_name)}",
        f"Modo silencio: {quiet}",
        f"Próximo briefing: {escape(_job_when(engine, 'briefing'))}",
        f"Próxima propuesta: {escape(_job_when(engine, 'proposal'))}",
        f"Próximo radar: {escape(_job_when(engine, 'heartbeat'))}",
        f"Próximo cierre: {escape(_job_when(engine, 'evening'))}",
        "",
        "<b>Google</b>",
        f"token.json: {escape(token['state'])} — {escape(token['detail'])}",
        f"Calendar: {escape(google.get('calendar', '?'))}",
        f"Tasks: {escape(google.get('tasks', '?'))}",
        f"Gmail: {escape(google.get('gmail', '?'))}",
        "",
        f"Tareas pendientes: {pending}",
        f"Notas: {notes}",
        f"Contactos: {contacts}",
        f"Gastos del mes: {expense_count}",
        f"Último backup: {backup_line}",
    ]
    await send_html(context.bot, update.effective_chat.id, "\n".join(lines))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if not text:
        return
    if find_token(text):
        result = await accept_pasted_token(text)
        cleaned = strip_token(text)
        chat_id = update.effective_chat.id
        if not result.get("ok"):
            await send_html(context.bot, chat_id, escape(result.get("error") or "No pude guardar el token."))
            return
        summary = str(result.get("summary") or "").strip()
        notice = "Guardé el token de SimpleObra en tu cuenta. Ya podés consultar la caja y anotar movimientos."
        if summary:
            notice = notice + "\n" + summary
        await send_html(context.bot, chat_id, escape(notice))
        try:
            await update.message.delete()
        except Exception:
            logger.info("No pude borrar el mensaje que traía el token")
        if not cleaned:
            return
        text = cleaned
    word = text.lower().strip().rstrip(".!")
    pending = await _latest_pending()
    if pending and word in _CONFIRM_WORDS:
        token, _raw = pending
        reply = await _confirm(token)
        await send_html(context.bot, update.effective_chat.id, reply)
        return
    if pending and word in _CANCEL_WORDS:
        token, _raw = pending
        await db.delete_preference(f"pending:{token}")
        await send_html(context.bot, update.effective_chat.id, "Cancelado. No anoté el movimiento.")
        return
    if pending and await _hold_cash_confirmation(update, context, pending, text):
        return
    await _ask(update, context, text, history_text=text)


async def _hold_cash_confirmation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    pending: tuple[str, str],
    text: str,
) -> bool:
    token, raw = pending
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False
    actions = payload.get("actions") or []
    if len(actions) != 1 or not isinstance(actions[0], dict):
        return False
    action = actions[0]
    if action.get("type") != "cash_movement":
        return False
    chat_id = update.effective_chat.id
    found = await resolve_project(text)
    if found.get("ambiguous"):
        await send_html(context.bot, chat_id, escape(found.get("summary") or found.get("error") or "Hay más de una obra."))
        return True
    name = str(found.get("name") or "").strip()
    current = str(action.get("project") or "").strip()
    if found.get("matched") and name and name.casefold() != current.casefold():
        action["project"] = name
        payload["actions"] = [action]
        await db.set_preference(f"pending:{token}", json.dumps(payload, ensure_ascii=False))
        kind = "gasto" if action.get("direction") == "egreso" else "cobro"
        body = (
            f"<b>Caja</b>\n"
            f"Vas a anotar un <b>{kind}</b> de {escape(action.get('amount'))} "
            f"en {escape(name)}: {escape(action.get('description'))}.\n"
            "Apretá Confirmar."
        )
        markup = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Confirmar", callback_data=f"ok:{token}"),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"no:{token}"),
            ]]
        )
        await send_html(context.bot, chat_id, body, reply_markup=markup)
        return True
    await send_html(context.bot, chat_id, "El gasto ya está listo. Apretá Confirmar o escribí confirmar.")
    return True


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    voice = update.message.voice
    data = await _download(context, voice.file_id, voice.file_size)
    if data is None:
        await update.message.reply_text("Esa nota de voz es demasiado pesada (máximo 15 MB).")
        return
    caption = (update.message.caption or "").strip()
    prompt = _VOICE_HINT
    if caption:
        prompt += f"\nTexto que acompañó el audio: {caption}"
    history = "[nota de voz]" + (f" {caption}" if caption else "")
    await _ask(
        update,
        context,
        prompt,
        history_text=history,
        media=[(data, voice.mime_type or "audio/ogg")],
    )


async def on_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    audio = update.message.audio
    data = await _download(context, audio.file_id, audio.file_size)
    if data is None:
        await update.message.reply_text("Ese audio es demasiado pesado (máximo 15 MB).")
        return
    caption = (update.message.caption or "").strip()
    prompt = _VOICE_HINT
    if caption:
        prompt += f"\nTexto que acompañó el audio: {caption}"
    await _ask(
        update,
        context,
        prompt,
        history_text="[audio]" + (f" {caption}" if caption else ""),
        media=[(data, audio.mime_type or "audio/mpeg")],
    )


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    photo = update.message.photo[-1]
    data = await _download(context, photo.file_id, photo.file_size)
    if data is None:
        await update.message.reply_text("Esa foto es demasiado pesada (máximo 15 MB).")
        return
    caption = (update.message.caption or "").strip()
    prompt = _FILE_HINT
    if caption:
        prompt += f"\nTexto del usuario: {caption}"
    await _ask(
        update,
        context,
        prompt,
        history_text="[imagen]" + (f" {caption}" if caption else ""),
        media=[(data, "image/jpeg")],
    )


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    document = update.message.document
    mime = document.mime_type or _mime_from_name(document.file_name or "")
    data = await _download(context, document.file_id, document.file_size)
    if data is None:
        await update.message.reply_text("Ese archivo es demasiado pesado (máximo 15 MB).")
        return
    caption = (update.message.caption or "").strip()
    history = f"[archivo] {document.file_name or mime}"
    if caption:
        history += f" {caption}"
    if mime.startswith("text/") or mime in {"application/json"}:
        body = data.decode("utf-8", errors="replace")[:8000]
        prompt = f"El usuario mandó un archivo de texto ({document.file_name or mime}):\n{body}"
        if caption:
            prompt += f"\nAclaración: {caption}"
        await _ask(update, context, prompt, history_text=history)
        return
    if not _supported_mime(mime):
        await update.message.reply_text("Ese tipo de archivo no lo leo. Mandame foto, PDF, audio o texto.")
        return
    prompt = _FILE_HINT + f"\nArchivo: {document.file_name or mime}."
    if caption:
        prompt += f"\nTexto del usuario: {caption}"
    await _ask(update, context, prompt, history_text=history, media=[(data, mime)])


async def on_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Ese comando no existe. Usá /start para ver la lista.")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except BadRequest:
        pass
    action, _, arg = (query.data or "").partition(":")
    try:
        text = await _dispatch_callback(action, arg)
    except Exception:
        logger.exception("Falló el botón %s", action)
        text = "No pude completar esa acción. El detalle quedó en el log."
    if text and query.message:
        await send_html(context.bot, query.message.chat_id, text)


async def _dispatch_callback(action: str, arg: str) -> str:
    if action == "tc":
        return await _complete_from_button(arg)
    if action == "ts":
        return await _move_task(arg, now() + timedelta(hours=1), "Pospuse la tarea para")
    if action == "tm":
        target = tomorrow_morning(9, 0)
        return await _move_task(arg, target, "La pasé a mañana")
    if action == "ea":
        await db.delete_preference(f"cb:{arg}")
        return "Quedó visto."
    if action in {"es", "em"}:
        return await _move_event_from_button(action, arg)
    if action == "ra":
        return await _reschedule_saved(arg)
    if action == "gx":
        return await _register_receipt(arg)
    if action == "ok":
        return await _confirm(arg)
    if action == "wh":
        return await run_watch_action(arg)
    if action == "wn":
        return await dismiss_watch_action(arg)
    if action == "no":
        await db.delete_preference(f"pending:{arg}")
        return "Cancelado. No borré nada."
    return "Ese botón no corresponde a una acción conocida."


async def _complete_from_button(raw_id: str) -> str:
    try:
        task_id = int(raw_id)
    except ValueError:
        return "No reconocí esa tarea."
    result = await complete_task(task_id)
    if not result.get("ok"):
        return escape(result.get("error") or "No pude completar la tarea.")
    text = f"Listo: <b>{escape(result.get('title', ''))}</b>."
    nxt = result.get("next_task")
    if nxt:
        text += f"\nLa próxima queda para {escape(nxt.get('display') or 'más adelante')}."
    return text


async def _move_task(raw_id: str, target: object, prefix: str) -> str:
    try:
        task_id = int(raw_id)
    except ValueError:
        return "No reconocí esa tarea."
    result = await reschedule_task(task_id, iso(target))  # type: ignore[arg-type]
    if not result.get("ok"):
        return escape(result.get("error") or "No pude reprogramar la tarea.")
    task = result.get("task") or {}
    return f"{prefix} {escape(task.get('display') or human_due(iso(target)))}: <b>{escape(task.get('title', ''))}</b>."  # type: ignore[arg-type]


async def _move_event_from_button(action: str, token: str) -> str:
    raw = await db.pop_preference(f"cb:{token}")
    if not raw:
        return "Ese botón ya venció."
    try:
        payload = json.loads(raw)
        start = parse_datetime(payload["start"])
        end = parse_datetime(payload["end"])
    except (KeyError, ValueError, json.JSONDecodeError):
        return "No pude leer ese evento."
    all_day = bool(payload.get("all_day"))
    if action == "es":
        if all_day:
            return "Ese evento dura todo el día. Pasalo a mañana si querés moverlo."
        start += timedelta(hours=1)
        end += timedelta(hours=1)
    else:
        start += timedelta(days=1)
        end += timedelta(days=1)
    result = await calendar_tool.move_event(
        str(payload["event_id"]),
        iso(start),
        iso(end),
        all_day=all_day,
    )
    if result.get("conflict"):
        names = ", ".join(item.get("summary", "") for item in result.get("conflicts") or [])
        return f"No lo moví porque se superpone con: {escape(names)}."
    if not result.get("ok"):
        return escape(result.get("error") or "No pude mover el evento.")
    event = result.get("event") or {}
    summary = event.get("summary") or payload.get("summary") or "el evento"
    display = event.get("display") or ""
    return f"Moví <b>{escape(summary)}</b> a {escape(display)}."


async def _reschedule_saved(token: str) -> str:
    raw = await db.pop_preference(f"cb:{token}")
    if not raw:
        return "Ese cierre ya no está pendiente."
    try:
        payload = json.loads(raw)
        ids = [int(task_id) for task_id in payload.get("ids") or []]
    except (TypeError, ValueError, json.JSONDecodeError):
        return "No pude leer las tareas de ese cierre."
    target = tomorrow_morning(9, 0)
    moved = 0
    for task_id in ids:
        result = await reschedule_task(task_id, iso(target))
        if result.get("ok"):
            moved += 1
    if moved == 0:
        return "Esas tareas ya no estaban pendientes."
    return f"Reprogramé {moved} tareas para mañana a las 09:00."


async def _register_receipt(token: str) -> str:
    raw = await db.pop_preference(f"cb:{token}")
    if not raw:
        return "Ese gasto ya se registró o el botón venció."
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "No pude leer ese comprobante."
    result = await add_expense(
        amount=payload.get("amount"),
        currency=payload.get("currency") or "ARS",
        category=payload.get("category") or "varios",
        description=payload.get("description") or "Comprobante",
    )
    if not result.get("ok"):
        return escape(result.get("error") or "No pude registrar el gasto.")
    expense = result["expense"]
    return (
        f"Registré {escape(expense['money'])} en {escape(expense['category'])}: "
        f"{escape(expense['description'])} ({escape(expense['display'])})."
    )


async def _latest_pending() -> tuple[str, str] | None:
    row = await db.fetchone(
        """
        SELECT key, value FROM user_preferences
        WHERE user_id = ? AND key LIKE 'pending:%'
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (current_user_id(),),
    )
    if row is None:
        return None
    key = str(row["key"])
    if not key.startswith("pending:"):
        return None
    return key.removeprefix("pending:"), str(row["value"])


async def _confirm(token: str) -> str:
    raw = await db.pop_preference(f"pending:{token}")
    if not raw:
        return "Esa confirmación ya no está pendiente."
    try:
        payload = json.loads(raw)
        created = parse_datetime(payload["created_at"])
    except (KeyError, ValueError, json.JSONDecodeError):
        return "No pude leer esa confirmación."
    if now() - created > timedelta(hours=12):
        return "Esa confirmación venció. Pedímelo de nuevo."
    lines = []
    retry = False
    for action in payload.get("actions") or []:
        text = await execute_confirmed_action(action)
        lines.append(text)
        if action.get("type") == "cash_movement" and "Anoté el" not in text:
            retry = True
    if retry:
        await db.set_preference(f"pending:{token}", raw)
    return "\n".join(lines) or "No había nada para ejecutar."


async def _ask(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
    *,
    history_text: str,
    media: list[tuple[bytes, str]] | None = None,
) -> None:
    chat_id = update.effective_chat.id
    stop = asyncio.Event()
    typer = asyncio.create_task(_keep_typing(context.bot, chat_id, stop))
    try:
        reply = await _agent.reply(prompt, history_text=history_text, media=media)
    finally:
        stop.set()
        await typer
    if reply.confirm_token:
        body = reply.confirm_preview or escape(reply.text) or "Confirmá la acción con los botones."
    else:
        body = escape(reply.text) or "Listo."
    markup = None
    if reply.confirm_token:
        if reply.confirm_style == "cursor":
            pair = [
                InlineKeyboardButton("🚀 Lanzar en Cursor", callback_data=f"ok:{reply.confirm_token}"),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"no:{reply.confirm_token}"),
            ]
        else:
            pair = [
                InlineKeyboardButton("✅ Confirmar", callback_data=f"ok:{reply.confirm_token}"),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"no:{reply.confirm_token}"),
            ]
        markup = InlineKeyboardMarkup([pair])
    elif reply.receipts:
        markup = await expense_keyboard(reply.receipts)
    await send_html(context.bot, chat_id, body, reply_markup=markup)


async def _keep_typing(bot: object, chat_id: int, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)  # type: ignore[attr-defined]
        except Exception:
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except TimeoutError:
            continue


async def _download(context: ContextTypes.DEFAULT_TYPE, file_id: str, file_size: int | None) -> bytes | None:
    if file_size and file_size > _MAX_MEDIA:
        return None
    tg_file = await context.bot.get_file(file_id)
    buffer = BytesIO()
    await tg_file.download_to_memory(buffer)
    data = buffer.getvalue()
    if len(data) > _MAX_MEDIA:
        return None
    return data


def _task_line(task: dict) -> str:
    recurrence = task.get("recurrence") or "none"
    suffix = ""
    if recurrence != "none":
        suffix = f", {escape(RECURRENCE_LABELS.get(recurrence, recurrence))}"
    return (
        f"• #{task['id']} [{escape(task['priority'])}] {escape(task['title'])} "
        f"({escape(task['category'])}) — {escape(human_due(task.get('due_datetime')))}{suffix}"
    )


def _job_when(engine: object, job_id: str) -> str:
    if engine is None:
        return "sin programar"
    job = engine.scheduler.get_job(job_id)  # type: ignore[attr-defined]
    if job is None or job.next_run_time is None:
        return "sin programar"
    return format_datetime(job.next_run_time)


_EXPORT_COLUMNS = {
    "tasks": ["id", "title", "category", "due_datetime", "recurrence", "priority", "status", "created_at"],
    "notes": ["id", "content", "tags", "created_at"],
    "contacts": ["id", "name", "relation_or_company", "phone", "email", "notes", "created_at"],
    "expenses": ["id", "amount", "currency", "category", "description", "spent_on", "created_at"],
}


def _memory_mb() -> str:
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                return f"{int(line.split()[1]) / 1024:.0f} MB"
    if os.name != "nt":
        return "no disponible"

    class _Counters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = _Counters()
    counters.cb = ctypes.sizeof(counters)
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_Counters),
            ctypes.c_ulong,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = ctypes.c_int
        handle = kernel32.GetCurrentProcess()
        ok = kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
    except Exception:
        return "no disponible"
    if not ok:
        return "no disponible"
    return f"{counters.WorkingSetSize / (1024 * 1024):.0f} MB"


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def datetime_from_timestamp(stamp: float):
    from datetime import datetime

    return datetime.fromtimestamp(stamp, tz=settings.timezone)


def _mime_from_name(name: str) -> str:
    lowered = name.lower()
    if lowered.endswith(".pdf"):
        return "application/pdf"
    if lowered.endswith(".png"):
        return "image/png"
    if lowered.endswith(".webp"):
        return "image/webp"
    if lowered.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lowered.endswith(".txt"):
        return "text/plain"
    if lowered.endswith(".ogg"):
        return "audio/ogg"
    return "application/octet-stream"


def _supported_mime(mime: str) -> bool:
    return mime == "application/pdf" or mime.startswith("image/") or mime.startswith("audio/")
