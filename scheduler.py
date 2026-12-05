"""Briefing, radar, cierre del día y backup. Corre en el mismo event loop del bot."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import secrets
import shutil
import sqlite3
import sys
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import (
    BACKUP_DIR,
    BACKUP_HOUR,
    BACKUP_KEEP,
    BACKUP_MINUTE,
    DB_PATH,
    DEFAULT_BRIEFING_TIME,
    EVENING_HOUR,
    EVENING_MINUTE,
    PROPOSAL_SLOTS,
    HEARTBEAT_COOLDOWN_MINUTES,
    HEARTBEAT_EVENT_MINUTES,
    HEARTBEAT_MAX_PER_RUN,
    HEARTBEAT_TASK_HOURS,
    TOMORROW_MORNING_HOUR,
    TOMORROW_MORNING_MINUTE,
    WORK_START_HOUR,
    settings,
)
from database import db
from messaging import escape, send_html
from tenant import current_user_id, is_owner, reset_user, use_user
from timefmt import (
    end_of_day,
    format_datetime,
    format_range,
    human_delta,
    human_due,
    iso,
    now,
    parse_datetime,
    parse_hhmm,
    start_of_day,
    tomorrow_morning,
)
from tools import calendar_tool, gmail_tool, notes_tool, weather_tool
from tools.tasks_tool import public_task

logger = logging.getLogger("jarvis.scheduler")

_engine: "ProactiveEngine | None" = None


def get_engine() -> "ProactiveEngine | None":
    return _engine


def heartbeat_slots() -> list[tuple[int, int]]:
    slots: list[tuple[int, int]] = []
    cursor = WORK_START_HOUR * 60
    limit = 22 * 60
    while cursor < limit:
        slots.append((cursor // 60, cursor % 60))
        cursor += 45
    return slots


async def is_quiet() -> bool:
    return (await db.get_preference("dnd", "0")) == "1"


async def toggle_quiet() -> bool:
    enabled = not await is_quiet()
    await db.set_preference("dnd", "1" if enabled else "0")
    return enabled


@dataclass
class _Alert:
    when: datetime
    text: str
    markup: InlineKeyboardMarkup
    dedupe_key: str
    kind: str
    payload: str


class ProactiveEngine:
    def __init__(self, bot: object) -> None:
        self.bot = bot
        self.scheduler = AsyncIOScheduler(timezone=settings.timezone)

    async def start(self) -> None:
        global _engine
        _engine = self
        tz = settings.timezone
        self.scheduler.add_job(
            self.briefing,
            CronTrigger(hour="5-11", minute="0,15,30,45", timezone=tz),
            id="briefing",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=20 * 60,
        )
        slots = heartbeat_slots()
        self.scheduler.add_job(
            self.heartbeat,
            OrTrigger([CronTrigger(hour=h, minute=m, timezone=tz) for h, m in slots]),
            id="heartbeat",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=10 * 60,
        )
        self.scheduler.add_job(
            self.proposal,
            OrTrigger(
                [CronTrigger(hour=hour, minute=minute, timezone=tz) for hour, minute in PROPOSAL_SLOTS]
            ),
            id="proposal",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=45 * 60,
        )
        self.scheduler.add_job(
            self.evening,
            CronTrigger(hour=EVENING_HOUR, minute=EVENING_MINUTE, timezone=tz),
            id="evening",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=2 * 3600,
        )
        self.scheduler.add_job(
            self.backup,
            CronTrigger(day_of_week="sun", hour=BACKUP_HOUR, minute=BACKUP_MINUTE, timezone=tz),
            id="backup",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=6 * 3600,
        )
        self.scheduler.start()
        for job in self.scheduler.get_jobs():
            logger.info("Programada %s → %s", job.id, job.next_run_time)

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("Scheduler detenido")

    def reschedule_briefing(self, hour: int, minute: int) -> None:
        logger.info("El briefing de esta persona queda a las %02d:%02d", hour, minute)

    async def _for_each_user(self, func: object) -> None:
        for user in await db.list_active_users():
            tokens = use_user(int(user["telegram_id"]), user)
            try:
                await func()  # type: ignore[operator]
            except Exception:
                logger.exception("Falló una tarea para %s", user["telegram_id"])
            finally:
                reset_user(tokens)

    async def briefing(self) -> None:
        await self._guard("briefing", self._briefing_due)

    async def heartbeat(self) -> None:
        await self._guard("heartbeat", self._heartbeat)

    async def proposal(self) -> None:
        await self._guard("proposal", lambda: self._for_each_user(self._proposal))

    async def evening(self) -> None:
        await self._guard("evening", lambda: self._for_each_user(self._evening))

    async def backup(self) -> None:
        await self._guard("backup", self._backup)

    async def _guard(self, name: str, func: object) -> None:
        try:
            await func()  # type: ignore[operator]
        except Exception:
            logger.exception("Falló la tarea programada %s", name)

    async def _poll_cursor_agents(self) -> None:
        from tools import cursor_tool

        try:
            updates = await cursor_tool.poll_open_agents()
        except Exception:
            logger.exception("No pude revisar los agentes de Cursor")
            return
        for item in updates:
            key = f"cursor:{item['agent_id']}:{item['status']}"
            if not await db.claim_notification(key, "cursor", str(item["agent_id"])):
                await db.update_cursor_task(str(item["agent_id"]), item["status"], item.get("pr_url") or item.get("link") or "")
                continue
            if item["status"] == "FINISHED":
                lines = [f"<b>Cursor terminó</b> el trabajo en {escape(item['project_alias'])}."]
            else:
                lines = [f"<b>Cursor falló</b> en {escape(item['project_alias'])}."]
            if item.get("pr_url"):
                lines.append(f"Pull Request: {escape(item['pr_url'])}")
            if item.get("branch"):
                lines.append(f"Rama: {escape(item['branch'])}")
            if item.get("url"):
                lines.append(f"Seguimiento: {escape(item['url'])}")
            if item.get("summary"):
                lines.append(escape(item["summary"]))
            try:
                await send_html(self.bot, current_user_id(), "\n".join(lines))
            except Exception:
                await db.release_notification(key)
                logger.exception("No pude avisar el agente %s", item["agent_id"])
                continue
            await db.update_cursor_task(
                str(item["agent_id"]),
                item["status"],
                item.get("pr_url") or item.get("link") or "",
            )
            logger.info("Avisé el agente Cursor %s (%s)", item["agent_id"], item["status"])

    async def _warn_server(self) -> None:
        message = await asyncio.to_thread(_check_server_message)
        if not message:
            return
        key = f"health:{now().strftime('%Y-%m-%d')}"
        if not await db.claim_notification(key, "health", message[:120]):
            return
        try:
            await send_html(self.bot, settings.allowed_user_id, escape(message))
        except Exception:
            await db.release_notification(key)
            logger.exception("No pude avisar el estado del servidor")

    async def _warn_reauth(self) -> None:
        key = f"reauth:{now().strftime('%Y-%m-%d')}"
        if not await db.claim_notification(key, "reauth", "google"):
            return
        try:
            await send_html(
                self.bot,
                settings.allowed_user_id,
                "<b>Google hay que renovarlo.</b>\n"
                "Sigo con tareas, notas, contactos y gastos en la base.\n"
                "En el servidor:\n"
                "<code>cd /opt/jarvis && .venv/bin/python google_auth.py</code>\n"
                "En esta PC:\n"
                "<code>.venv\\Scripts\\python google_auth.py --local-server</code>",
            )
        except Exception:
            await db.release_notification(key)
            logger.exception("No pude avisar que Google necesita reautorización")

    async def run_briefing_now(self) -> None:
        await self._briefing(respect_quiet=False)

    async def _briefing_due(self) -> None:
        current = now()
        for user in await db.list_active_users():
            tokens = use_user(int(user["telegram_id"]), user)
            try:
                if await is_quiet():
                    continue
                raw = await db.get_preference("briefing_time", DEFAULT_BRIEFING_TIME)
                hour, minute = parse_hhmm(raw or DEFAULT_BRIEFING_TIME)
                target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if current < target or current - target > timedelta(hours=3):
                    continue
                key = f"briefing:{current.strftime('%Y-%m-%d')}"
                if not await db.claim_notification(key, "briefing", str(user["telegram_id"])):
                    continue
                await self._briefing(respect_quiet=False)
            finally:
                reset_user(tokens)

    async def _briefing(self, respect_quiet: bool = True) -> None:
        if respect_quiet and await is_quiet():
            logger.info("Briefing omitido: modo silencio")
            return
        payload = await self._collect_day()
        if payload.get("reauth"):
            await self._warn_reauth()
        text = ""
        try:
            from agent import summarize_briefing

            text = await summarize_briefing(payload)
        except Exception:
            logger.exception("Gemini no armó el briefing. Uso el resumen directo.")
        if text.strip():
            body = f"<b>Briefing</b>\n\n{escape(text)}"
        else:
            body = _fallback_briefing(payload)
        plan = await self._remember_plan(payload)
        if plan:
            lines = ["", "<b>Plan de hoy</b>"]
            for index, item in enumerate(plan, start=1):
                lines.append(f"{index}. {escape(item['title'])}")
            body += "\n" + "\n".join(lines)
        offer = await self._next_offer(payload)
        offer_markup = None
        if offer is not None:
            offer_markup = await self._prepare_offer(offer)
            if offer_markup is not None:
                body += f"\n\n<b>Propuesta</b>\n{escape(offer['text'])}"
                await db.add_chat("model", offer["text"])
        receipts = [
            mail["receipt"]
            for mail in (payload.get("emails") or [])
            if isinstance(mail, dict) and mail.get("receipt")
        ]
        markup = _merge_keyboards(await expense_keyboard(receipts), offer_markup)
        try:
            await send_html(self.bot, current_user_id(), body, reply_markup=markup)
        except Exception:
            if offer is not None and offer_markup is not None:
                await db.release_notification(f"watch:{offer['fingerprint']}")
            raise
        logger.info("Briefing enviado a %s", current_user_id())

    async def _collect_day(self) -> dict:
        current = now()
        start = start_of_day(current)
        end = end_of_day(current)
        if is_owner():
            events_result = await calendar_tool.list_events(iso(start), iso(end))
            emails_result = await gmail_tool.get_recent_important_emails(hours_back=14, max_results=8)
        else:
            events_result = {"ok": True, "events": []}
            emails_result = {"ok": True, "emails": []}
        weather = await weather_tool.today_forecast()
        open_tasks = await db.tasks_open_until(iso(end))
        overdue: list[dict] = []
        today_tasks: list[dict] = []
        for task in open_tasks:
            try:
                due = parse_datetime(task["due_datetime"])
            except ValueError:
                continue
            item = public_task(task)
            if due.date() < current.date():
                overdue.append(item)
            else:
                today_tasks.append(item)
        events = []
        if events_result.get("ok"):
            events = [event for event in events_result.get("events", []) if not event.get("declined")]
        slots = calendar_tool.compute_free_slots(events, current, 30) if events_result.get("ok") else []
        reauth = bool(events_result.get("reauth") or emails_result.get("reauth"))
        return {
            "stamp": format_datetime(current),
            "events": events[:20],
            "calendar_error": None if events_result.get("ok") else events_result.get("error"),
            "tasks_today": today_tasks[:20],
            "tasks_overdue": overdue[:20],
            "pending_total": await db.count_pending(),
            "free_slots": slots[:8],
            "emails": (emails_result.get("emails") or [])[:8],
            "email_error": None if emails_result.get("ok") else emails_result.get("error"),
            "weather": weather,
            "reauth": reauth,
        }

    async def _heartbeat(self) -> None:
        owner = await db.get_user(settings.allowed_user_id)
        tokens = use_user(settings.allowed_user_id, owner)
        try:
            await self._warn_server()
            await self._poll_cursor_agents()
        finally:
            reset_user(tokens)
        await self._for_each_user(self._radar)

    async def _radar(self) -> None:
        if await is_quiet():
            logger.info("Radar omitido: modo silencio")
            return
        current = now()
        if current.hour < WORK_START_HOUR or current.hour >= 22:
            return
        alerts = await self._collect_alerts(current)
        if not alerts:
            logger.info("Radar en silencio: no hay nada en la ventana")
            return
        sent = 0
        for alert in alerts:
            if sent >= HEARTBEAT_MAX_PER_RUN:
                break
            if not await self._cooled_down(alert.kind, alert.payload):
                continue
            if not await db.claim_notification(alert.dedupe_key, alert.kind, alert.payload):
                continue
            try:
                await send_html(
                    self.bot,
                    current_user_id(),
                    alert.text,
                    reply_markup=alert.markup,
                )
            except Exception:
                await db.release_notification(alert.dedupe_key)
                logger.exception("No pude enviar una alerta del radar")
                continue
            sent += 1
        if sent:
            logger.info("Radar envió %s alerta(s)", sent)

    async def _proposal(self) -> None:
        if await is_quiet():
            logger.info("Propuesta omitida: modo silencio")
            return
        current = now()
        if current.hour >= 17 and await self._report_plan(current):
            return
        payload = await self._collect_day()
        if payload.get("reauth"):
            await self._warn_reauth()
        offer = await self._next_offer(payload)
        if offer is None:
            logger.info("Propuesta omitida: no hay un siguiente paso concreto")
            return
        key = f"proposal:{current.strftime('%Y-%m-%d')}-{current.hour:02d}"
        if not await db.claim_notification(key, "proposal", offer["text"][:120]):
            logger.info("Propuesta ya enviada en esta hora")
            return
        try:
            sent = await self._send_offer(offer)
        except Exception:
            await db.release_notification(key)
            logger.exception("No pude enviar la propuesta")
            return
        if not sent:
            await db.release_notification(key)
            logger.info("Propuesta omitida: ese paso ya se había ofrecido")
            return
        logger.info("Propuesta enviada")

    async def _remember_plan(self, payload: dict) -> list[dict]:
        rows = await db.list_tasks(status="pending", limit=12)
        items = plan_items(
            overdue=payload.get("tasks_overdue") or [],
            today=payload.get("tasks_today") or [],
            pending=[public_task(row) for row in rows],
        )
        await db.set_preference(
            f"plan:{now().strftime('%Y-%m-%d')}",
            _json({"items": items}),
        )
        return items

    async def _report_plan(self, current: datetime) -> bool:
        raw = await db.get_preference(f"plan:{current.strftime('%Y-%m-%d')}")
        if not raw:
            return False
        key = f"plan-check:{current.strftime('%Y-%m-%d')}"
        if await _already_sent(key):
            return True
        try:
            stored = json.loads(raw)
            items = stored.get("items") if isinstance(stored, dict) else stored
        except json.JSONDecodeError:
            return False
        if not isinstance(items, list) or not items:
            return False
        still: list[dict] = []
        for item in items:
            try:
                task = await db.get_task(int(item["id"]))
            except (KeyError, TypeError, ValueError):
                continue
            if task and task.get("status") == "pending":
                still.append(task)
        if not await db.claim_notification(key, "plan", "check"):
            return True
        if not still:
            text = "<b>Plan de hoy</b>\n\nYa está cerrado."
            markup = None
        else:
            lines = ["<b>Del plan de hoy siguen estas</b>", ""]
            for task in still:
                lines.append(f"• {escape(task['title'])}")
            text = "\n".join(lines)
            payload = await self._collect_day()
            open_ids = {int(task["id"]) for task in still}
            markup = None
            for offer in await self._offers_for(payload):
                task_id = (offer.get("action") or {}).get("task_id")
                if task_id in open_ids:
                    markup = await self._prepare_offer(offer)
                    if markup is not None:
                        text += f"\n\n{escape(offer['text'])}"
                        await db.add_chat("model", offer["text"])
                    break
        try:
            await send_html(self.bot, current_user_id(), text, reply_markup=markup)
        except Exception:
            await db.release_notification(key)
            logger.exception("No pude contar el plan de la tarde")
            return True
        logger.info("Conté el plan del día")
        return True

    async def _offers_for(self, payload: dict) -> list[dict]:
        rows = await db.list_tasks(status="pending", limit=8)
        notes = await notes_tool.recent_notes(3)
        skipped = await _skipped_today()
        fresh: list[dict] = []
        for offer in ranked_offers(
            current=now(),
            overdue=payload.get("tasks_overdue") or [],
            today=payload.get("tasks_today") or [],
            pending=[public_task(row) for row in rows],
            slots=payload.get("free_slots") or [],
            emails=payload.get("emails") or [],
            notes=notes,
        ):
            if offer["fingerprint"] in skipped:
                continue
            if await _already_sent(f"watch:{offer['fingerprint']}"):
                continue
            fresh.append(offer)
        return fresh

    async def _next_offer(self, payload: dict) -> dict | None:
        offers = await self._offers_for(payload)
        return offers[0] if offers else None

    async def _send_offer(self, offer: dict) -> bool:
        markup = await self._prepare_offer(offer)
        if markup is None:
            return False
        try:
            await send_html(
                self.bot,
                current_user_id(),
                f"<b>Una cosa</b>\n\n{escape(offer['text'])}",
                reply_markup=markup,
            )
            await db.add_chat("model", offer["text"])
        except Exception:
            await db.release_notification(f"watch:{offer['fingerprint']}")
            raise
        return True

    async def _prepare_offer(self, offer: dict) -> InlineKeyboardMarkup | None:
        if await _already_sent(f"watch:{offer['fingerprint']}"):
            return None
        token = secrets.token_hex(4)
        await db.set_preference(
            f"watch:{token}",
            _json({"fingerprint": offer["fingerprint"], "action": offer["action"]}),
        )
        if not await db.claim_notification(f"watch:{offer['fingerprint']}", "watch", offer["text"][:120]):
            await db.delete_preference(f"watch:{token}")
            return None
        return InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Hacerlo", callback_data=f"wh:{token}"),
                InlineKeyboardButton("Ahora no", callback_data=f"wn:{token}"),
            ]]
        )

    async def _suggestion_for(self, payload: dict) -> str:
        rows = await db.list_tasks(status="pending", limit=8)
        notes = await notes_tool.recent_notes(3)
        return suggestion_text(
            current=now(),
            overdue=payload.get("tasks_overdue") or [],
            today=payload.get("tasks_today") or [],
            pending=[public_task(row) for row in rows],
            slots=payload.get("free_slots") or [],
            emails=payload.get("emails") or [],
            notes=notes,
        )

    async def _cooled_down(self, kind: str, payload: str) -> bool:
        sent = await db.last_notification_at(kind, payload)
        if not sent:
            return True
        try:
            stamp = parse_datetime(sent)
        except ValueError:
            return True
        return now() - stamp >= timedelta(minutes=HEARTBEAT_COOLDOWN_MINUTES)

    async def _collect_alerts(self, current: datetime) -> list[_Alert]:
        alerts: list[_Alert] = []
        window_start = current - timedelta(minutes=15)
        window_end = current + timedelta(minutes=HEARTBEAT_EVENT_MINUTES)
        if is_owner():
            events_result = await calendar_tool.list_events(iso(window_start), iso(window_end))
        else:
            events_result = {"ok": True, "events": []}
        if events_result.get("reauth"):
            await self._warn_reauth()
        for event in events_result.get("events") or []:
            if event.get("all_day") or event.get("declined") or not event.get("blocks_time"):
                continue
            try:
                start = parse_datetime(event["start"])
            except ValueError:
                continue
            if start < window_start or start > window_end:
                continue
            token = secrets.token_hex(4)
            await db.set_preference(
                f"cb:{token}",
                _json(
                    {
                        "event_id": event["id"],
                        "summary": event["summary"],
                        "start": event["start"],
                        "end": event["end"],
                        "all_day": False,
                    }
                ),
            )
            where = f"\n{escape(event['location'])}" if event.get("location") else ""
            text = (
                f"<b>{escape(event['summary'])}</b>\n"
                f"{escape(human_delta(start, current))}\n"
                f"{escape(event['display'])}{where}"
            )
            alerts.append(
                _Alert(
                    when=start,
                    text=text,
                    markup=_event_keyboard(token),
                    dedupe_key=f"event:{event['id']}:{event['start']}",
                    kind="event",
                    payload=str(event["id"]),
                )
            )

        task_start = current - timedelta(minutes=30)
        task_end = current + timedelta(hours=HEARTBEAT_TASK_HOURS)
        tasks = await db.tasks_in_window(iso(task_start), iso(task_end))
        for task in tasks:
            try:
                due = parse_datetime(task["due_datetime"])
            except ValueError:
                continue
            text = (
                f"<b>{escape(task['title'])}</b>\n"
                f"{escape(human_delta(due, current))} · {escape(task['priority'])} · "
                f"{escape(task['category'])}\n"
                f"{escape(human_due(task.get('due_datetime')))}"
            )
            alerts.append(
                _Alert(
                    when=due,
                    text=text,
                    markup=_task_keyboard(int(task["id"])),
                    dedupe_key=f"task:{task['id']}:{task['due_datetime']}",
                    kind="task",
                    payload=str(task["id"]),
                )
            )
        alerts.sort(key=lambda alert: alert.when)
        return alerts

    async def _evening(self) -> None:
        if await is_quiet():
            logger.info("Cierre omitido: modo silencio")
            return
        tasks = await db.open_tasks_for_close()
        if not tasks:
            await send_html(
                self.bot,
                current_user_id(),
                f"<b>Cierre del día</b>\n{escape(format_datetime(now()))}\n\nNo quedaron tareas pendientes para hoy.",
            )
            logger.info("Cierre enviado (sin pendientes)")
            return
        lines = [f"<b>Cierre del día</b>\n{escape(format_datetime(now()))}", "", "Quedaron estas tareas:"]
        for task in tasks[:20]:
            lines.append(
                f"• #{task['id']} [{escape(task['priority'])}] {escape(task['title'])} "
                f"({escape(task['category'])}) — {escape(human_due(task.get('due_datetime')))}"
            )
        if len(tasks) > 20:
            lines.append(f"…y {len(tasks) - 20} más.")
        top = min(tasks, key=_task_rank)
        lines.append("")
        lines.append(
            f"La que conviene cerrar primero es «{escape(top['title'])}» "
            f"({escape(top['priority'])})."
        )
        lines.append("Si querés, las paso todas a mañana a las 09:00.")
        token = secrets.token_hex(4)
        await db.set_preference(
            f"cb:{token}",
            _json({"ids": [int(task["id"]) for task in tasks]}),
        )
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📅 Reprogramar todo para mañana 09:00", callback_data=f"ra:{token}")]]
        )
        await send_html(self.bot, current_user_id(), "\n".join(lines), reply_markup=markup)
        logger.info("Cierre enviado con %s tareas", len(tasks))

    async def _backup(self) -> None:
        try:
            await db.checkpoint()
            filename = await asyncio.to_thread(_backup_sync)
            removed = await db.purge_notifications()
            await db.purge_ephemeral_preferences()
            logger.info("Backup %s listo. Notificaciones viejas borradas: %s", filename, removed)
        except Exception:
            logger.exception("Falló el backup")
            try:
                await send_html(
                    self.bot,
                    settings.allowed_user_id,
                    "No pude hacer el backup de la base. Mirá <code>logs/jarvis.log</code>.",
                )
            except Exception:
                logger.exception("Tampoco pude avisar el fallo del backup")


async def expense_keyboard(receipts: list[dict]) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    seen: set[tuple[str, str, str]] = set()
    for receipt in receipts:
        try:
            amount = float(receipt["amount"])
        except (KeyError, TypeError, ValueError):
            continue
        currency = str(receipt.get("currency") or "ARS")
        description = " ".join(str(receipt.get("description") or "Comprobante").split())[:120]
        category = str(receipt.get("category") or "varios")
        identity = (currency, f"{amount:.2f}", description.lower())
        if identity in seen or amount <= 0:
            continue
        seen.add(identity)
        token = secrets.token_hex(4)
        await db.set_preference(
            f"cb:{token}",
            _json(
                {
                    "kind": "expense",
                    "amount": round(amount, 2),
                    "currency": currency,
                    "category": category,
                    "description": description,
                }
            ),
        )
        label = receipt.get("amount_label") or f"{amount:.2f}"
        rows.append([
            InlineKeyboardButton(
                f"💸 Registrar {currency} {label}",
                callback_data=f"gx:{token}",
            )
        ])
        if len(rows) == 4:
            break
    if not rows:
        return None
    return InlineKeyboardMarkup(rows)


def _check_server_message() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    temps: list[float] = []
    thermal = Path("/sys/class/thermal")
    if thermal.exists():
        for probe in thermal.glob("thermal_zone*/temp"):
            try:
                raw = int(probe.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            temps.append(raw / 1000 if raw > 200 else float(raw))
    problems: list[str] = []
    if temps and max(temps) >= 80:
        problems.append(f"CPU a {max(temps):.0f}°C")
    try:
        disk = shutil.disk_usage("/")
    except OSError:
        disk = None
    if disk and disk.total and (disk.used / disk.total) >= 0.85:
        problems.append(f"disco / al {disk.used / disk.total * 100:.0f}%")
    if not problems:
        return None
    return "Alerta del servidor: " + " y ".join(problems) + ". Conviene mirarlo antes de que se corte."


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


async def _already_sent(key: str) -> bool:
    row = await db.fetchone(
        "SELECT 1 AS present FROM notification_log WHERE dedupe_key = ?",
        (db._notice_key(key),),
    )
    return row is not None


async def _skipped_today() -> set[str]:
    raw = await db.get_preference(f"skip:{now().strftime('%Y-%m-%d')}", "[]")
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return set()
    if not isinstance(items, list):
        return set()
    return {str(item) for item in items}


async def _remember_skip(fingerprint: str) -> None:
    if not fingerprint:
        return
    current = await _skipped_today()
    current.add(fingerprint)
    await db.set_preference(
        f"skip:{now().strftime('%Y-%m-%d')}",
        json.dumps(sorted(current), ensure_ascii=False),
    )


async def run_watch_action(token: str) -> str:
    raw = await db.pop_preference(f"watch:{token}")
    if not raw:
        return "Ese aviso ya no está pendiente."
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "No pude leer ese aviso."
    await _remember_skip(str(payload.get("fingerprint") or ""))
    action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
    kind = str(action.get("type") or "")
    if kind == "reschedule":
        from tools.tasks_tool import reschedule_task

        try:
            result = await reschedule_task(int(action["task_id"]), str(action["due"]))
        except (KeyError, TypeError, ValueError):
            return "No pude leer la tarea de ese aviso."
        if not result.get("ok"):
            return escape(result.get("error") or "No pude mover la tarea.")
        task = result.get("task") or {}
        return (
            f"Listo. <b>{escape(task.get('title', ''))}</b> "
            f"quedó para {escape(task.get('display') or '')}."
        )
    if kind == "add_task":
        from tools.tasks_tool import add_task

        result = await add_task(str(action.get("title") or "Tarea"), sync_google_tasks=is_owner())
        if not result.get("ok"):
            return escape(result.get("error") or "No pude crear la tarea.")
        task = result.get("task") or {}
        return f"La anoté como tarea: <b>{escape(task.get('title', ''))}</b>."
    if kind == "save_note":
        from tools.notes_tool import save_note

        result = await save_note(str(action.get("content") or ""), action.get("tags") or "correo")
        if not result.get("ok"):
            return escape(result.get("error") or "No pude anotar eso.")
        return "Quedó anotado."
    return "Ese aviso no tiene una acción para ejecutar."


async def dismiss_watch_action(token: str) -> str:
    raw = await db.pop_preference(f"watch:{token}")
    if not raw:
        return "Ese aviso ya estaba cerrado."
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = {}
    await _remember_skip(str(payload.get("fingerprint") or ""))
    return "Hoy no vuelvo con eso."


def _event_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Listo", callback_data=f"ea:{token}"),
            InlineKeyboardButton("⏰ Posponer 1h", callback_data=f"es:{token}"),
            InlineKeyboardButton("📅 Pasar a mañana", callback_data=f"em:{token}"),
        ]]
    )


def _task_keyboard(task_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Listo", callback_data=f"tc:{task_id}"),
            InlineKeyboardButton("⏰ Posponer 1h", callback_data=f"ts:{task_id}"),
            InlineKeyboardButton("📅 Pasar a mañana", callback_data=f"tm:{task_id}"),
        ]]
    )


def _task_rank(task: dict) -> tuple:
    priority = {"alta": 0, "media": 1, "baja": 2}.get(str(task.get("priority")), 3)
    due = task.get("due") or task.get("due_datetime") or "9999"
    return (priority, str(due), int(task.get("id") or 0))


def _best_task(tasks: list[dict]) -> dict | None:
    if not tasks:
        return None
    return min(tasks, key=_task_rank)


def _next_gap(slots: list[dict], current: datetime, minimum: int = 45) -> tuple[datetime, datetime] | None:
    chosen: tuple[datetime, datetime] | None = None
    for slot in slots:
        try:
            start = parse_datetime(slot["start"])
            end = parse_datetime(slot["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end <= current:
            continue
        begin = current if start < current else start
        minutes = int((end - begin).total_seconds() // 60)
        if minutes < minimum:
            continue
        if chosen is None or begin < chosen[0]:
            chosen = (begin, end)
    return chosen


def _clean(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _merge_keyboards(*markups: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    for markup in markups:
        if markup is None:
            continue
        rows.extend(list(row) for row in markup.inline_keyboard)
    if not rows:
        return None
    return InlineKeyboardMarkup(rows)


def plan_items(*, overdue: list[dict], today: list[dict], pending: list[dict]) -> list[dict]:
    chosen: list[dict] = []
    seen: set[int] = set()
    buckets = (overdue, today, pending)
    for index, bucket in enumerate(buckets):
        for task in sorted(bucket, key=_task_rank):
            try:
                task_id = int(task["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if task_id in seen:
                continue
            if index == 2 and task.get("priority") not in {"alta", "media"}:
                continue
            seen.add(task_id)
            chosen.append({"id": task_id, "title": _clean(task.get("title"), 80)})
            if len(chosen) == 3:
                return chosen
    return chosen


def ranked_offers(
    *,
    current: datetime,
    overdue: list[dict],
    today: list[dict],
    pending: list[dict],
    slots: list[dict],
    emails: list[dict],
    notes: list[dict],
) -> list[dict]:
    """Pasos concretos, del más útil al menos. Cada uno se puede ejecutar con un botón."""
    offers: list[dict] = []
    seen: set[str] = set()

    def add(fingerprint: str, text: str, action: dict, urgent: bool = False) -> None:
        if fingerprint in seen:
            return
        seen.add(fingerprint)
        offers.append(
            {
                "fingerprint": fingerprint,
                "text": text,
                "urgent": urgent,
                "action": action,
            }
        )

    gap = _next_gap(slots, current)
    task = _best_task(overdue)
    if task and task.get("id") is not None:
        title = _clean(task.get("title"), 80)
        when = _clean(task.get("display"), 40) or "sin fecha"
        task_id = int(task["id"])
        if gap:
            begin = gap[0].replace(second=0, microsecond=0)
            due = iso(begin)
            add(
                f"task:{task_id}:move:{due}",
                f"«{title}» está vencida ({when}). El primer hueco libre es {format_range(gap[0], gap[1])}. ¿La muevo ahí?",
                {"type": "reschedule", "task_id": task_id, "due": due},
                urgent=_due_within(task, current, 30),
            )
        else:
            due = iso(tomorrow_morning(TOMORROW_MORNING_HOUR, TOMORROW_MORNING_MINUTE))
            add(
                f"task:{task_id}:tomorrow:{due[:10]}",
                f"«{title}» está vencida ({when}) y hoy no queda un hueco de 45 minutos. ¿La paso a mañana a las 09:00?",
                {"type": "reschedule", "task_id": task_id, "due": due},
            )

    task = _best_task(today)
    if task and task.get("id") is not None and (gap or _due_soon(task, current)):
        title = _clean(task.get("title"), 80)
        when = _clean(task.get("display"), 40) or "hoy"
        task_id = int(task["id"])
        if gap:
            begin = gap[0].replace(second=0, microsecond=0)
            due = iso(begin)
            add(
                f"task:{task_id}:move:{due}",
                f"Te queda «{title}» ({when}). Hay un hueco {format_range(gap[0], gap[1])}. ¿La dejo en ese hueco?",
                {"type": "reschedule", "task_id": task_id, "due": due},
                urgent=_due_within(task, current, 30),
            )
        else:
            due = iso(tomorrow_morning(TOMORROW_MORNING_HOUR, TOMORROW_MORNING_MINUTE))
            add(
                f"task:{task_id}:tomorrow:{due[:10]}",
                f"«{title}» vence pronto ({when}). ¿La paso a mañana a las 09:00 si no llegás?",
                {"type": "reschedule", "task_id": task_id, "due": due},
                urgent=_due_within(task, current, 30),
            )

    used = {int(item["id"]) for item in overdue + today if item.get("id") is not None}
    others = [
        item
        for item in pending
        if item.get("id") not in used and item.get("priority") in {"alta", "media"}
    ]
    task = _best_task(others)
    long_gap = _next_gap(slots, current, minimum=60)
    if task and task.get("id") is not None and long_gap:
        title = _clean(task.get("title"), 80)
        when = _clean(task.get("display"), 40) or "sin fecha"
        task_id = int(task["id"])
        begin = long_gap[0].replace(second=0, microsecond=0)
        due = iso(begin)
        add(
            f"task:{task_id}:move:{due}",
            f"Tenés libre {format_range(long_gap[0], long_gap[1])} y «{title}» figura como {when}. ¿La adelanto a ese hueco?",
            {"type": "reschedule", "task_id": task_id, "due": due},
        )

    for mail in emails:
        if mail.get("receipt"):
            continue
        sender = _clean(mail.get("from"), 60) or "alguien"
        subject = _clean(mail.get("subject"), 80)
        digest = hashlib.sha1(f"{sender}|{subject}".encode("utf-8")).hexdigest()[:12]
        add(
            f"mail:{digest}",
            f"Llegó un correo de {sender}: «{subject}». ¿Lo anoto?",
            {"type": "save_note", "content": f"Correo de {sender}: {subject}", "tags": "correo"},
        )
        break

    for note in notes:
        created = note.get("created_at")
        try:
            stamp = parse_datetime(created) if created else None
        except ValueError:
            stamp = None
        if stamp is None or current - stamp > timedelta(hours=48):
            continue
        snippet = _clean(note.get("content"), 140)
        if len(snippet) < 8 or note.get("id") is None:
            continue
        add(
            f"note:{int(note['id'])}:task",
            f"Anotaste: «{snippet}». ¿Lo convierto en una tarea?",
            {"type": "add_task", "title": snippet[:300]},
        )
        break
    return offers


def suggestion_text(
    *,
    current: datetime,
    overdue: list[dict],
    today: list[dict],
    pending: list[dict],
    slots: list[dict],
    emails: list[dict],
    notes: list[dict],
) -> str:
    """Una propuesta concreta, o vacío si no hay un paso real."""
    offers = ranked_offers(
        current=current,
        overdue=overdue,
        today=today,
        pending=pending,
        slots=slots,
        emails=emails,
        notes=notes,
    )
    return offers[0]["text"] if offers else ""


def _due_within(task: dict, current: datetime, minutes: int) -> bool:
    raw = task.get("due") or task.get("due_datetime")
    if not raw:
        return False
    try:
        due = parse_datetime(str(raw))
    except ValueError:
        return False
    return timedelta(0) <= due - current <= timedelta(minutes=minutes)


def _due_soon(task: dict, current: datetime) -> bool:
    raw = task.get("due") or task.get("due_datetime")
    if not raw:
        return False
    try:
        due = parse_datetime(str(raw))
    except ValueError:
        return False
    return timedelta(0) <= due - current <= timedelta(hours=3)


def _fallback_briefing(payload: dict) -> str:
    lines = [f"<b>Briefing — {escape(payload.get('stamp', ''))}</b>", ""]
    lines.append("<b>Clima</b>")
    weather = payload.get("weather") or {}
    if weather.get("ok") and weather.get("line"):
        lines.append(escape(weather["line"]))
    else:
        lines.append(escape(weather.get("error") or "Sin dato de clima."))
    lines.append("")
    lines.append("<b>Agenda</b>")
    if payload.get("calendar_error"):
        lines.append(escape(payload["calendar_error"]))
    elif not payload.get("events"):
        lines.append("Sin eventos.")
    else:
        for event in payload["events"]:
            where = f" · {escape(event['location'])}" if event.get("location") else ""
            lines.append(f"• {escape(event['display'])} — {escape(event['summary'])}{where}")
    lines.append("")
    lines.append("<b>Tareas</b>")
    overdue = payload.get("tasks_overdue") or []
    today = payload.get("tasks_today") or []
    if not overdue and not today:
        lines.append("Nada vencido ni para hoy.")
    for task in overdue:
        lines.append(f"• vencida #{task['id']} [{escape(task['priority'])}] {escape(task['title'])} — {escape(task['display'])}")
    for task in today:
        lines.append(f"• #{task['id']} [{escape(task['priority'])}] {escape(task['title'])} — {escape(task['display'])}")
    total = payload.get("pending_total")
    if isinstance(total, int):
        lines.append(f"Pendientes en total: {total}.")
    lines.append("")
    lines.append("<b>Correo</b>")
    if payload.get("email_error"):
        lines.append(escape(payload["email_error"]))
    elif not payload.get("emails"):
        lines.append("Sin correos importantes o no leídos en la ventana.")
    else:
        for mail in payload["emails"]:
            lines.append(
                f"• {escape(mail.get('from', ''))}: {escape(mail.get('subject', ''))}"
            )
    lines.append("")
    lines.append("<b>Huecos libres desde ahora hasta las 21:00</b>")
    slots = payload.get("free_slots") or []
    if not slots:
        lines.append("No hay huecos de 30 minutos.")
    else:
        for slot in slots:
            lines.append(f"• {escape(slot.get('display', ''))}")
    return "\n".join(lines)


def _backup_sync() -> str:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = now().strftime("%Y%m%d-%H%M%S")
    raw_path = BACKUP_DIR / f"jarvis-{stamp}.db"
    gz_path = BACKUP_DIR / f"jarvis-{stamp}.db.gz"
    source = sqlite3.connect(DB_PATH)
    target = sqlite3.connect(raw_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    with raw_path.open("rb") as src, gzip.open(gz_path, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    raw_path.unlink(missing_ok=True)
    files = sorted(BACKUP_DIR.glob("jarvis-*.db.gz"))
    for old in files[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return gz_path.name
