"""La persona que está hablando ahora. Cada tarea de Telegram o del scheduler la fija."""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

from config import settings

_user_id: ContextVar[int] = ContextVar("jarvis_user_id", default=0)
_profile: ContextVar[dict[str, Any] | None] = ContextVar("jarvis_profile", default=None)

NOE_TELEGRAM_ID = 8896355357
NOE_PERSONALITY = (
    "Te llamás Pupexia. Nunca digas que te llamás Jarvis. "
    "Hablale a Noe como un amigo, con confianza. "
    "Cercano, en español rioplatense, sin formalidad y sin tratarla de usted. "
    "Podés decirle Noe. Seguís siendo concreto y no inventás datos."
)

OWNER_ONLY_TOOLS = frozenset(
    {
        "list_events",
        "check_availability",
        "find_free_slots",
        "create_event",
        "delete_or_move_event",
        "get_recent_important_emails",
        "search_emails",
        "register_project",
        "list_projects",
        "launch_cursor_agent",
        "get_cursor_agent_status",
        "get_recent_commits",
    }
)


def current_user_id() -> int:
    value = _user_id.get()
    return value or settings.allowed_user_id


def current_profile() -> dict[str, Any] | None:
    return _profile.get()


def is_owner(user_id: int | None = None) -> bool:
    return (current_user_id() if user_id is None else user_id) == settings.allowed_user_id


def use_user(user_id: int, profile: dict[str, Any] | None = None) -> tuple[Token[int], Token[dict[str, Any] | None]]:
    return _user_id.set(user_id), _profile.set(profile)


def reset_user(tokens: tuple[Token[int], Token[dict[str, Any] | None]]) -> None:
    _user_id.reset(tokens[0])
    _profile.reset(tokens[1])
