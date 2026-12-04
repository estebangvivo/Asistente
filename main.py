"""Arranque de Jarvis: carpetas, base, scheduler, Telegram y cierre limpio."""

from __future__ import annotations

import asyncio
import logging

from telegram import BotCommand, Update
from telegram.ext import Application

from agent import close_client
from config import VERSION, ensure_runtime_dirs, settings, setup_logging
from database import db
from handlers import register
from scheduler import ProactiveEngine
from timefmt import now

logger = logging.getLogger("jarvis")


async def post_init(application: Application) -> None:
    await db.connect()
    application.bot_data["started_at"] = now()
    engine = ProactiveEngine(application.bot)
    application.bot_data["engine"] = engine
    await engine.start()
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Ayuda y comandos"),
            BotCommand("hoy", "Agenda de hoy y tareas que vencen"),
            BotCommand("tareas", "Tareas pendientes"),
            BotCommand("notas", "Últimas notas"),
            BotCommand("gastos", "Resumen de gastos del mes"),
            BotCommand("semana", "Agenda y tareas de 7 días"),
            BotCommand("exportar", "CSV de tareas, notas, contactos y gastos"),
            BotCommand("silencio", "Pausar o reactivar notificaciones"),
            BotCommand("estado", "Uptime, memoria, Google y backup"),
            BotCommand("test_briefing", "Armar el briefing ahora"),
        ]
    )
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_loop_error)
    logger.info(
        "Jarvis %s en línea. Usuario autorizado: %s. Zona: %s",
        VERSION,
        settings.allowed_user_id,
        settings.timezone_name,
    )


async def post_shutdown(application: Application) -> None:
    engine = application.bot_data.get("engine")
    if engine is not None:
        engine.shutdown()
    await close_client()
    await db.close()
    logger.info("Jarvis detenido")


def _loop_error(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    logger.error(
        "Excepción de asyncio: %s",
        context.get("message"),
        exc_info=context.get("exception"),
    )


def main() -> None:
    ensure_runtime_dirs()
    setup_logging()
    logger.info("Arrancando Jarvis %s", VERSION)
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(False)
        .build()
    )
    register(application)
    # run_polling instala los handlers de SIGINT y SIGTERM y corta el scheduler
    # en post_shutdown. En systemd alcanza con Restart=always.
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
