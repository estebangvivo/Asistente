"""Cursor Cloud Agents: registra repos y lanza trabajo solo después de confirmar."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from config import settings
from database import db

logger = logging.getLogger("jarvis.cursor")

_API = "https://api.cursor.com/v0/agents"
_GITHUB_REPO = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:/.*)?$",
    re.IGNORECASE,
)
_ALIAS = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_TERMINAL = {"FINISHED", "ERROR", "FAILED", "CANCELLED", "CANCELED", "EXPIRED"}

SPECS: list[dict[str, Any]] = [
    {
        "name": "register_project",
        "description": (
            "Registra un repositorio de GitHub para lanzar agentes de Cursor. "
            "alias es un nombre corto. base_branch por defecto es main."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "alias": {"type": "string", "description": "Nombre corto, por ejemplo jarvis."},
                "repo_url": {"type": "string", "description": "URL https del repositorio."},
                "base_branch": {"type": "string", "description": "Rama base. Default main."},
            },
            "required": ["alias", "repo_url"],
        },
    },
    {
        "name": "list_projects",
        "description": "Lista los repositorios registrados para Cursor.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_recent_commits",
        "description": (
            "Solo lectura y gratuita. Trae fecha, autor y mensaje de los últimos commits "
            "de un proyecto registrado en GitHub. Usala cuando pregunten por últimos cambios, "
            "commits o el estado de un proyecto. No lanza agentes ni modifica código."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "project_alias": {"type": "string", "description": "Alias registrado con register_project."},
                "limit": {"type": "integer", "description": "Cantidad de commits. Default 5."},
            },
            "required": ["project_alias"],
        },
    },
    {
        "name": "launch_cursor_agent",
        "description": (
            "Úsala solo cuando el usuario pida modificar código o crear una funcionalidad "
            "en un proyecto registrado. No la uses para últimos cambios, commits ni el estado "
            "del proyecto: eso es get_recent_commits. Pide confirmación y NO lanza el agente: "
            "el usuario tiene que apretar Lanzar en Cursor. No digas que ya está corriendo."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "project_alias": {"type": "string", "description": "Alias registrado con register_project."},
                "prompt": {"type": "string", "description": "Instrucción concreta para el agente."},
            },
            "required": ["project_alias", "prompt"],
        },
    },
    {
        "name": "get_cursor_agent_status",
        "description": "Consulta el estado de un agente de Cursor y, si existe, el link de la rama o del PR.",
        "parameters": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "ID devuelto al lanzar el agente."},
            },
            "required": ["agent_id"],
        },
    },
]


def _alias(value: object) -> str:
    text = str(value or "").strip().lower()
    if not _ALIAS.fullmatch(text):
        raise ValueError("El alias tiene que ser corto: letras, números, guion o guion bajo.")
    return text


def _repo(value: object) -> str:
    text = str(value or "").strip()
    if not text.startswith("https://") or " " in text:
        raise ValueError("El repositorio tiene que ser una URL https.")
    return text[:300]


def _branch(value: object) -> str:
    text = str(value or "main").strip() or "main"
    if len(text) > 120 or any(character.isspace() for character in text):
        raise ValueError("La rama base no es válida.")
    return text


def _auth_header() -> str:
    if not settings.cursor_api_key:
        raise RuntimeError("Falta CURSOR_API_KEY en el .env.")
    token = base64.b64encode(f"{settings.cursor_api_key}:".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _request(method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": _auth_header(),
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "jarvis-personal",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Cursor respondió {exc.code}. {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("No pude llegar a Cursor. La red falló y no lancé nada nuevo.") from exc
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Cursor devolvió una respuesta inesperada.")
    return parsed


def _view(payload: dict[str, Any]) -> dict[str, Any]:
    agent = payload.get("agent") if isinstance(payload.get("agent"), dict) else payload
    target = agent.get("target") if isinstance(agent.get("target"), dict) else {}
    status = str(agent.get("status") or "RUNNING").upper()
    pr_url = str(target.get("prUrl") or target.get("pr_url") or agent.get("prUrl") or "")
    branch = str(target.get("branchName") or target.get("branch_name") or "")
    follow = str(target.get("url") or agent.get("url") or "")
    agent_id = str(agent.get("id") or payload.get("id") or "")
    summary = str(agent.get("summary") or payload.get("summary") or "")[:400]
    return {
        "agent_id": agent_id,
        "status": status,
        "pr_url": pr_url,
        "branch": branch,
        "url": follow,
        "summary": summary,
        "terminal": status in _TERMINAL,
    }


async def register_project(alias: str, repo_url: str, base_branch: str = "main") -> dict[str, Any]:
    try:
        name = _alias(alias)
        repo = _repo(repo_url)
        branch = _branch(base_branch)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    await db.upsert_project(name, repo, branch)
    logger.info("Proyecto Cursor %s registrado", name)
    return {"ok": True, "project": {"alias": name, "repo_url": repo, "base_branch": branch}}


async def list_projects() -> dict[str, Any]:
    rows = await db.list_projects()
    return {
        "ok": True,
        "projects": [
            {
                "alias": row["alias"],
                "repo_url": row["repo_url"],
                "base_branch": row["base_branch"],
            }
            for row in rows
        ],
        "count": len(rows),
    }


def _github_owner_repo(repo_url: str) -> tuple[str, str]:
    match = _GITHUB_REPO.fullmatch(str(repo_url or "").strip())
    if match is None:
        raise ValueError("Este proyecto no es un repo de github.com. Solo puedo leer commits de GitHub.")
    return match.group(1), match.group(2)


def _clamp_limit(value: object) -> int:
    try:
        count = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        count = 5
    return min(20, max(1, count))


def _fetch_commits(owner: str, repo: str, limit: int) -> list[Any]:
    safe_owner = urllib.parse.quote(owner)
    safe_repo = urllib.parse.quote(repo)
    url = f"https://api.github.com/repos/{safe_owner}/{safe_repo}/commits?per_page={limit}"
    headers = {
        "User-Agent": "Jarvis-Bot",
        "Accept": "application/vnd.github+json",
    }
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"GitHub no encontró {owner}/{repo}.") from exc
        if exc.code in {401, 403}:
            raise RuntimeError(
                "GitHub rechazó la lectura. Si el repo es privado, falta un GITHUB_TOKEN válido."
            ) from exc
        raise RuntimeError(f"GitHub respondió {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("No pude llegar a GitHub.") from exc
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise RuntimeError("GitHub devolvió una respuesta inesperada.")
    return parsed


def _commit_row(item: dict[str, Any]) -> dict[str, str]:
    from timefmt import format_datetime, parse_datetime

    commit = item.get("commit") if isinstance(item.get("commit"), dict) else {}
    author = commit.get("author") if isinstance(commit.get("author"), dict) else {}
    name = str(author.get("name") or "").strip()
    if not name and isinstance(item.get("author"), dict):
        name = str(item["author"].get("login") or "").strip()
    raw_date = str(author.get("date") or "")
    try:
        shown = format_datetime(parse_datetime(raw_date)) if raw_date else ""
    except ValueError:
        shown = raw_date
    message = " ".join(str(commit.get("message") or "").split())[:300]
    return {"date": shown, "author": name or "desconocido", "message": message}


async def get_recent_commits(project_alias: str, limit: int = 5) -> dict[str, Any]:
    """Lee los últimos commits de un proyecto registrado. No modifica el repositorio."""
    try:
        name = _alias(project_alias)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    project = await db.get_project(name)
    if project is None:
        return {"ok": False, "error": f"No tengo registrado el proyecto {name}."}
    try:
        owner, repo = _github_owner_repo(str(project["repo_url"]))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    count = _clamp_limit(limit)
    try:
        payload = await asyncio.to_thread(_fetch_commits, owner, repo, count)
    except Exception as exc:
        logger.warning("No pude leer commits de %s: %s", name, exc)
        return {"ok": False, "error": str(exc)[:300]}
    commits = [_commit_row(item) for item in payload if isinstance(item, dict)]
    logger.info("Leí %s commits de %s", len(commits), name)
    return {
        "ok": True,
        "project": name,
        "repository": f"{owner}/{repo}",
        "commits": commits,
        "count": len(commits),
    }


async def launch_cursor_agent(project_alias: str, prompt: str) -> dict[str, Any]:
    """Pide confirmación para modificar código o crear una funcionalidad.

    No la uses para últimos cambios, commits ni el estado del proyecto:
    eso lo resuelve get_recent_commits. El agente no se lanza hasta el botón.
    """
    if not settings.cursor_api_key:
        return {"ok": False, "error": "Falta CURSOR_API_KEY en el .env. No lancé nada."}
    try:
        name = _alias(project_alias)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    text = " ".join(str(prompt or "").split())
    if len(text) < 8:
        return {"ok": False, "error": "El pedido para Cursor está vacío."}
    if len(text) > 8000:
        text = text[:8000]
    project = await db.get_project(name)
    if project is None:
        return {"ok": False, "error": f"No tengo registrado el proyecto {name}. Primero hay que registrarlo."}
    preview = (
        "<b>Lanzar un agente de Cursor</b>\n"
        f"Proyecto: {project['alias']}\n"
        f"Repo: {project['repo_url']}\n"
        f"Rama base: {project['base_branch']}\n\n"
        f"{text[:700]}"
    )
    return {
        "ok": True,
        "executed": False,
        "confirmation_required": True,
        "preview_html": preview,
        "action": {
            "type": "launch_cursor",
            "project_alias": project["alias"],
            "prompt": text,
        },
    }


async def perform_launch(project_alias: str, prompt: str) -> dict[str, Any]:
    project = await db.get_project(project_alias)
    if project is None:
        return {"ok": False, "error": f"No tengo registrado el proyecto {project_alias}."}
    if not settings.cursor_api_key:
        return {"ok": False, "error": "Falta CURSOR_API_KEY en el .env."}
    body = {
        "prompt": {"text": prompt},
        "source": {"repository": project["repo_url"], "ref": project["base_branch"]},
    }
    try:
        import asyncio

        payload = await asyncio.to_thread(_request, "POST", _API, body)
    except Exception as exc:
        logger.warning("No pude lanzar el agente de Cursor: %s", exc)
        return {"ok": False, "error": str(exc)[:300]}
    view = _view(payload)
    if not view["agent_id"]:
        return {"ok": False, "error": "Cursor no devolvió un id de agente."}
    link = view["pr_url"] or view["url"]
    await db.insert_cursor_task(
        agent_id=view["agent_id"],
        project_alias=project["alias"],
        prompt=prompt[:4000],
        status=view["status"] if view["status"] not in _TERMINAL else "RUNNING",
        pr_url=link,
    )
    logger.info("Agente Cursor %s lanzado para %s", view["agent_id"], project["alias"])
    return {"ok": True, "agent": view, "project": project["alias"]}


async def get_cursor_agent_status(agent_id: str) -> dict[str, Any]:
    text = str(agent_id or "").strip()
    if not text or len(text) > 120 or any(character.isspace() for character in text):
        return {"ok": False, "error": "Falta el id del agente."}
    if not settings.cursor_api_key:
        return {"ok": False, "error": "Falta CURSOR_API_KEY en el .env."}
    try:
        import asyncio

        payload = await asyncio.to_thread(_request, "GET", f"{_API}/{text}", None)
    except Exception as exc:
        logger.warning("No pude consultar el agente %s: %s", text, exc)
        return {"ok": False, "error": str(exc)[:300]}
    view = _view(payload)
    view["agent_id"] = view["agent_id"] or text
    return {"ok": True, "agent": view}


async def poll_open_agents() -> list[dict[str, Any]]:
    """Consulta los agentes que siguen en curso. No avisa: el scheduler decide el mensaje."""
    rows = await db.list_open_cursor_tasks()
    updates: list[dict[str, Any]] = []
    for row in rows:
        result = await get_cursor_agent_status(str(row["agent_id"]))
        if not result.get("ok"):
            logger.info("Sigo sin novedad del agente %s", row["agent_id"])
            continue
        view = result["agent"]
        status = str(view.get("status") or "").upper()
        if status not in {"FINISHED", "ERROR", "FAILED"}:
            if status and status != str(row["status"]).upper():
                await db.update_cursor_task(str(row["agent_id"]), status, str(row.get("pr_url") or ""))
            continue
        link = str(view.get("pr_url") or view.get("url") or row.get("pr_url") or "")
        updates.append(
            {
                "agent_id": row["agent_id"],
                "project_alias": row["project_alias"],
                "status": "ERROR" if status == "FAILED" else status,
                "pr_url": view.get("pr_url") or "",
                "branch": view.get("branch") or "",
                "url": view.get("url") or "",
                "link": link,
                "summary": view.get("summary") or "",
            }
        )
    return updates
