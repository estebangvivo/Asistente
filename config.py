"""Carga estricta de entorno, rutas y constantes de Jarvis."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
BACKUP_DIR = ROOT_DIR / "backups"
LOG_DIR = ROOT_DIR / "logs"
DB_PATH = DATA_DIR / "jarvis.db"
CREDENTIALS_PATH = ROOT_DIR / "credentials.json"
TOKEN_PATH = ROOT_DIR / "token.json"
LOG_PATH = LOG_DIR / "jarvis.log"

MODEL_NAME = "gemini-3.5-flash-lite"
VERSION = "1.0.0"

CHAT_HISTORY_LIMIT = 20
MAX_TOOL_ROUNDS = 6
BACKUP_KEEP = 4
NOTIFICATION_RETENTION_DAYS = 30
WORK_START_HOUR = 8
WORK_END_HOUR = 21
HEARTBEAT_EVENT_MINUTES = 90
HEARTBEAT_TASK_HOURS = 2
HEARTBEAT_COOLDOWN_MINUTES = 50
HEARTBEAT_MAX_PER_RUN = 5
EVENING_HOUR = 21
EVENING_MINUTE = 0
PROPOSAL_SLOTS = ((13, 30), (17, 30))
BACKUP_HOUR = 3
BACKUP_MINUTE = 0
DEFAULT_BRIEFING_TIME = "07:30"
TOMORROW_MORNING_HOUR = 9
TOMORROW_MORNING_MINUTE = 0

CATEGORIES = ("personal", "trabajo", "desarrollo", "hogar")
PRIORITIES = ("alta", "media", "baja")
RECURRENCES = ("none", "daily", "weekly", "monthly")
TASK_STATUSES = ("pending", "completed", "cancelled")

CATEGORY_ALIASES = {
    "personal": "personal",
    "trabajo": "trabajo",
    "work": "trabajo",
    "laburo": "trabajo",
    "desarrollo": "desarrollo",
    "dev": "desarrollo",
    "hogar": "hogar",
    "casa": "hogar",
}
PRIORITY_ALIASES = {
    "alta": "alta",
    "high": "alta",
    "media": "media",
    "medium": "media",
    "normal": "media",
    "baja": "baja",
    "low": "baja",
}
RECURRENCE_ALIASES = {
    "none": "none",
    "ninguna": "none",
    "no": "none",
    "sin": "none",
    "daily": "daily",
    "diaria": "daily",
    "diario": "daily",
    "weekly": "weekly",
    "semanal": "weekly",
    "monthly": "monthly",
    "mensual": "monthly",
}
RECURRENCE_LABELS = {
    "none": "sin recurrencia",
    "daily": "diaria",
    "weekly": "semanal",
    "monthly": "mensual",
}

REQUIRED_ENV = (
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_TELEGRAM_USER_ID",
    "GEMINI_API_KEY",
    "TIMEZONE",
)


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_id: int
    gemini_api_key: str
    cursor_api_key: str
    github_token: str
    simpleobra_url: str
    simpleobra_token: str
    timezone_name: str
    timezone: ZoneInfo


def _load_settings() -> Settings:
    load_dotenv(ROOT_DIR / ".env")
    missing = [name for name in REQUIRED_ENV if not os.getenv(name, "").strip()]
    if missing:
        joined = ", ".join(missing)
        raise SystemExit(
            f"Faltan variables en .env: {joined}. "
            "Copiá .env.example a .env y completalas."
        )

    raw_user = os.environ["ALLOWED_TELEGRAM_USER_ID"].strip()
    try:
        allowed_user_id = int(raw_user)
    except ValueError as exc:
        raise SystemExit(
            "ALLOWED_TELEGRAM_USER_ID tiene que ser el ID numérico de Telegram, "
            f"sin comillas. Recibí: {raw_user!r}"
        ) from exc

    timezone_name = os.environ["TIMEZONE"].strip()
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise SystemExit(
            f"TIMEZONE inválida: {timezone_name}. Usá un nombre IANA, "
            "por ejemplo America/Argentina/Cordoba."
        ) from exc

    return Settings(
        telegram_bot_token=os.environ["TELEGRAM_BOT_TOKEN"].strip(),
        allowed_user_id=allowed_user_id,
        gemini_api_key=os.environ["GEMINI_API_KEY"].strip(),
        cursor_api_key=os.getenv("CURSOR_API_KEY", "").strip(),
        github_token=os.getenv("GITHUB_TOKEN", "").strip(),
        simpleobra_url=os.getenv("SIMPLEOBRA_URL", "").strip().rstrip("/"),
        simpleobra_token=os.getenv("SIMPLEOBRA_TOKEN", "").strip(),
        timezone_name=timezone_name,
        timezone=timezone,
    )


settings = _load_settings()


def setup_logging() -> None:
    """Logging a consola y a logs/jarvis.log con rotación."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%d-%m-%Y %H:%M:%S",
    )
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=2_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)
    logging.getLogger("telegram").setLevel(logging.INFO)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    logging.getLogger("googleapiclient.discovery").setLevel(logging.WARNING)


def ensure_runtime_dirs() -> None:
    for path in (DATA_DIR, BACKUP_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)
