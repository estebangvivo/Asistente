"""SimpleObra: caja, listado e informe de obras."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from config import settings
from tools.expenses_tool import _amount, format_money

logger = logging.getLogger("jarvis.cash")

_TOKEN_RE = re.compile(r"sobra_[A-Za-z0-9_-]{20,80}")
_URL_RE = re.compile(r"SIMPLEOBRA_URL=(https://[^\s]+)", re.IGNORECASE)

_OUT = {
    "egreso",
    "gasto",
    "salida",
    "pago",
    "out",
    "expense",
    "debit",
}
_IN = {
    "ingreso",
    "entrada",
    "cobro",
    "in",
    "income",
    "credit",
}

SPECS: list[dict[str, Any]] = [
    {
        "name": "get_cash",
        "description": (
            "Consulta la caja de SimpleObra. Solo lectura: dice si está abierta y devuelve el resumen. "
            "No anota movimientos."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "add_cash_movement",
        "description": (
            "Prepara un gasto o un cobro en la caja de SimpleObra. "
            "direction es egreso para un gasto e ingreso para un cobro. "
            "amount es el importe en pesos. description es el motivo, corto. "
            "Si el usuario nombró una obra, project es el código o el nombre. "
            "Sin obra, no mandes project. No anota nada: arma la confirmación. "
            "El movimiento se manda recién cuando el usuario aprieta Confirmar. "
            "Un gasto o un cobro de una obra no se carga con add_expense."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "description": "egreso (gasto) o ingreso (cobro).",
                },
                "amount": {"type": "number", "description": "Importe en pesos, mayor a cero."},
                "description": {"type": "string", "description": "Motivo corto, por ejemplo pago de ferretería."},
                "project": {
                    "type": "string",
                    "description": "Código o nombre de la obra, solo si el usuario la nombró.",
                },
            },
            "required": ["direction", "amount", "description"],
        },
    },
    {
        "name": "list_obras",
        "description": (
            "Lista las obras de SimpleObra. Solo lectura. "
            "scope es open para las abiertas (por defecto), closed para las cerradas o all para todas. "
            "Usala cuando pidan las obras o las obras abiertas. "
            "No digas que no tenés el listado: llamala y respondé con código, nombre, estado, cliente y avance."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "open, closed o all. Si piden las abiertas, open.",
                },
            },
        },
    },
    {
        "name": "get_obra_report",
        "description": (
            "Informe de solo lectura de una obra de SimpleObra. No carga gastos: para eso está add_cash_movement. "
            "project es el nombre o el código. "
            "Usala cuando pidan el avance, lo que falta cobrar, lo que falta pagar, "
            "el presupuesto, los partes o un informe de una obra. "
            "money.toCollect es lo que falta cobrar. money.toPay es lo que falta pagar. "
            "money.paid y el costo real del presupuesto son el pagado/costo de la pantalla. "
            "add_expense no los modifica: un gasto personal no aparece acá. "
            "progress.schedulePct es el avance. "
            "Si hay varias coincidencias, no elijas: preguntá cuál."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Nombre o código de la obra.",
                },
            },
            "required": ["project"],
        },
    },
]


def find_token(text: str) -> str | None:
    match = _TOKEN_RE.search(text or "")
    if match is None:
        return None
    return match.group(0)


def find_base_url(text: str) -> str | None:
    match = _URL_RE.search(text or "")
    if match is None:
        return None
    return match.group(1).rstrip("/").rstrip(".,)")


def strip_token(text: str) -> str:
    cleaned = _TOKEN_RE.sub(" ", text or "")
    return " ".join(cleaned.split())


async def _bearer() -> str:
    from database import db
    from tenant import is_owner

    saved = await db.get_preference("simpleobra_token")
    if saved and saved.strip():
        return saved.strip()
    if is_owner() and settings.simpleobra_token:
        return settings.simpleobra_token
    return ""


async def _base_url() -> str:
    from database import db

    saved = await db.get_preference("simpleobra_url")
    if saved and saved.strip():
        return saved.strip().rstrip("/")
    return settings.simpleobra_url.rstrip("/")


_SCOPES = {
    "open": "open",
    "abierta": "open",
    "abiertas": "open",
    "abierto": "open",
    "abiertos": "open",
    "closed": "closed",
    "cerrada": "closed",
    "cerradas": "closed",
    "cerrado": "closed",
    "cerrados": "closed",
    "all": "all",
    "todas": "all",
    "todos": "all",
}


def _missing(token: str) -> str | None:
    if not settings.simpleobra_url:
        return "Falta SIMPLEOBRA_URL en el servidor."
    if not token:
        return (
            "Pasame el token de SimpleObra, el que empieza con sobra_. "
            "Lo guardo en tu cuenta y después podés usar la caja y las obras."
        )
    return None


def _scope(value: object) -> str:
    key = str(value or "open").strip().lower()
    mapped = _SCOPES.get(key or "open")
    if mapped is None:
        raise ValueError("El alcance tiene que ser open, closed o all.")
    return mapped


def _progress(value: object) -> str:
    if isinstance(value, bool) or value is None or value == "":
        return "sin avance"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "sin avance"
    if number.is_integer():
        return f"{int(number)}%"
    return f"{number:.1f}%"


def _project_line(item: dict[str, Any]) -> str:
    code = str(item.get("code") or "").strip() or "—"
    name = str(item.get("name") or "").strip() or "Sin nombre"
    status = str(item.get("statusLabel") or item.get("status") or "").strip() or "sin estado"
    client = str(item.get("clientName") or "").strip() or "sin cliente"
    return f"{code} · {name} · {status} · {client} · {_progress(item.get('progressPct'))}"


def _projects_text(projects: list[dict[str, Any]], scope: str, count: int) -> str:
    if count <= 0 or not projects:
        empty = {
            "open": "No hay obras abiertas.",
            "closed": "No hay obras cerradas.",
            "all": "No hay obras.",
        }
        return empty.get(scope, "No hay obras.")
    noun = "obra" if count == 1 else "obras"
    adjective = {
        "open": "abierta" if count == 1 else "abiertas",
        "closed": "cerrada" if count == 1 else "cerradas",
    }.get(scope, "")
    title = f"{count} {noun}" if not adjective else f"{count} {noun} {adjective}"
    lines = [f"{title}:"]
    lines.extend(_project_line(item) for item in projects if isinstance(item, dict))
    return "\n".join(lines)


def _direction(value: object) -> str:
    key = str(value or "").strip().lower()
    if key in _OUT:
        return "egreso"
    if key in _IN:
        return "ingreso"
    raise ValueError("El movimiento tiene que ser un ingreso o un egreso.")


def _api_direction(kind: str) -> str:
    return "EXPENSE" if kind == "egreso" else "INCOME"


def _description(value: object) -> str:
    text = " ".join(str(value or "").split())[:200]
    if len(text) < 2:
        raise ValueError("Falta el motivo del movimiento.")
    return text


def _project(value: object) -> str:
    return " ".join(str(value or "").split())[:200]


def _doc_number(payload: dict[str, Any], key: str) -> str:
    movement = payload.get("movement") if isinstance(payload.get("movement"), dict) else {}
    for source in (payload, movement):
        node = source.get(key)
        if isinstance(node, dict):
            number = node.get("number")
            if number is not None and str(number).strip():
                return str(number).strip()
    return ""


def _balance_text(value: object) -> str:
    if isinstance(value, bool) or value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        return format_money(float(value), "ARS")
    text = str(value).strip()
    if not text:
        return ""
    try:
        return format_money(_amount(text), "ARS")
    except ValueError:
        return text


def _saved_reply(
    result: dict[str, Any],
    kind: str,
    value: float,
    text: str,
    project: str,
) -> str | None:
    movement = result.get("movement") if isinstance(result.get("movement"), dict) else None
    if not result.get("ok") or not movement or not movement.get("id"):
        return None
    label = "gasto" if kind == "egreso" else "cobro"
    parts = [f"Anoté el {label} de {format_money(value, 'ARS')}: {text}."]
    session = movement.get("sessionNumber")
    if session is not None and str(session).strip():
        parts.append(f"Caja {str(session).strip()}.")
    balance = _balance_text(movement.get("balanceAfter"))
    if balance:
        parts.append(f"Saldo {balance}.")
    if project:
        order = _doc_number(result, "paymentOrder")
        receipt = _doc_number(result, "receipt")
        if order:
            parts.append(f"Orden de pago {order}.")
        if receipt:
            parts.append(f"Recibo {receipt}.")
        if not order and not receipt:
            parts.append("No vino el número de la orden de pago ni del recibo.")
    return " ".join(parts)


def _request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    token: str = "",
    base_url: str = "",
) -> dict[str, Any]:
    root = (base_url or settings.simpleobra_url).rstrip("/")
    url = root + path
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "jarvis-personal",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except Exception as exc:
        logger.warning("SimpleObra %s %s no respondió: %s", method, path, type(exc).__name__)
        return {"ok": False, "error": "No pude llegar a SimpleObra. Probá de nuevo en un momento."}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {"data": parsed}
    if status == 401:
        return {
            "ok": False,
            "status": 401,
            "error": "SimpleObra respondió que el token no está autorizado.",
        }
    if status == 404 and "Application not found" in raw:
        return {
            "ok": False,
            "status": 404,
            "app_missing": True,
            "error": "Ese dominio no tiene la aplicación de SimpleObra conectada.",
        }
    if status >= 400:
        message = str(parsed.get("error") or parsed.get("message") or "").strip()
        if not message:
            message = f"SimpleObra respondió {status}."
        result: dict[str, Any] = {"ok": False, "error": message, "status": status}
        if isinstance(parsed.get("projects"), list):
            result["projects"] = parsed["projects"]
        return result
    if parsed.get("ok") is False:
        return parsed
    parsed["ok"] = True
    return parsed


def _open_flag(data: Any) -> bool | None:
    if not isinstance(data, dict):
        return None
    for key in ("open", "isOpen", "is_open", "abierta", "cajaAbierta", "cashOpen"):
        if isinstance(data.get(key), bool):
            return bool(data[key])
    status = str(data.get("status") or data.get("state") or data.get("estado") or "").strip().lower()
    if status in {"open", "abierta", "opened", "abierto"}:
        return True
    if status in {"closed", "cerrada", "cerrado"}:
        return False
    for value in data.values():
        if isinstance(value, dict):
            flag = _open_flag(value)
            if flag is not None:
                return flag
    return None


def _money_value(data: dict[str, Any]) -> str | None:
    for key in ("balance", "saldo", "total", "cash", "amount"):
        value = data.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return format_money(float(value), "ARS")
        if isinstance(value, str):
            try:
                return format_money(_amount(value), "ARS")
            except ValueError:
                continue
    return None


def _summary(payload: dict[str, Any], depth: int = 0) -> str:
    if depth > 2:
        return ""
    lines: list[str] = []
    opened = _open_flag(payload)
    if opened is True:
        lines.append("Caja abierta.")
    elif opened is False:
        lines.append("Caja cerrada.")
    for key in ("summary", "resumen", "message"):
        text = payload.get(key)
        if isinstance(text, str) and text.strip():
            lines.append(text.strip())
    nested = payload.get("cash") or payload.get("caja") or payload.get("data")
    if isinstance(nested, dict):
        extra = _summary(nested, depth + 1)
        if extra and extra not in lines:
            lines.append(extra)
    money = _money_value(payload)
    if money and all(money not in line for line in lines):
        lines.append(f"Saldo: {money}")
    if not lines:
        visible = {key: value for key, value in payload.items() if key != "ok"}
        lines.append(json.dumps(visible, ensure_ascii=False)[:500])
    return "\n".join(lines)


async def accept_pasted_token(text: str) -> dict[str, Any]:
    """Guarda el token de quien está hablando, si SimpleObra lo acepta."""
    from database import db

    token = find_token(text)
    if token is None:
        return {"ok": False, "error": "No encontré un token de SimpleObra."}
    pasted = find_base_url(text)
    bases: list[str] = []
    for candidate in (pasted, settings.simpleobra_url.rstrip("/")):
        if candidate and candidate not in bases:
            bases.append(candidate)
    if not bases:
        return {"ok": False, "error": "Falta SIMPLEOBRA_URL en el servidor. No guardé el token."}
    attempts: list[tuple[str, dict[str, Any]]] = []
    for base in bases:
        probe = await asyncio.to_thread(_request, "GET", "/api/jarvis/cash", None, token, base)
        if probe.get("ok"):
            await db.set_preference("simpleobra_token", token)
            await db.set_preference("simpleobra_url", base)
            logger.info("Token de SimpleObra guardado para el usuario actual")
            return {"ok": True, "open": _open_flag(probe), "summary": _summary(probe)}
        attempts.append((base, probe))
    return {"ok": False, "error": _reject_reason(attempts)}


def _reject_reason(attempts: list[tuple[str, dict[str, Any]]]) -> str:
    lines = ["No lo guardé."]
    for base, result in attempts:
        host = base.removeprefix("https://").removeprefix("http://")
        if result.get("app_missing"):
            lines.append(f"{host} no tiene la aplicación de SimpleObra conectada.")
        elif result.get("status") == 401:
            lines.append(f"{host} tiene la API, pero no autoriza ese token.")
        else:
            lines.append(f"{host}: {result.get('error') or 'no respondió'}.")
    if any(item.get("app_missing") for _, item in attempts) and any(item.get("status") == 401 for _, item in attempts):
        lines.append("Generar otro token en la misma pantalla no lo cambia.")
    return " ".join(lines)


async def list_obras(scope: object = "open") -> dict[str, Any]:
    token = await _bearer()
    missing = _missing(token)
    if missing:
        return {"ok": False, "error": missing}
    try:
        chosen = _scope(scope)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    path = "/api/jarvis/projects?" + urllib.parse.urlencode({"scope": chosen})
    payload = await asyncio.to_thread(_request, "GET", path, None, token, await _base_url())
    if not payload.get("ok"):
        return payload
    raw_projects = payload.get("projects")
    projects = [item for item in raw_projects if isinstance(item, dict)] if isinstance(raw_projects, list) else []
    count = payload.get("count")
    if not isinstance(count, int):
        count = len(projects)
    return {
        "ok": True,
        "scope": chosen,
        "count": count,
        "summary": _projects_text(projects, chosen, count),
        "projects": [
            {
                "id": item.get("id"),
                "code": item.get("code"),
                "name": item.get("name"),
                "status": item.get("status"),
                "statusLabel": item.get("statusLabel"),
                "city": item.get("city"),
                "address": item.get("address"),
                "clientName": item.get("clientName"),
                "progressPct": item.get("progressPct"),
            }
            for item in projects
        ],
    }


def _project_query(value: object) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ValueError("Falta el nombre o el código de la obra.")
    return text[:200]


def _money_list(value: object, empty: str) -> str:
    if not isinstance(value, list) or not value:
        return empty
    parts: list[str] = []
    for item in value:
        if not isinstance(item, dict) or isinstance(item.get("amount"), bool):
            continue
        if isinstance(item.get("amount"), (int, float)):
            currency = str(item.get("currency") or "ARS").strip() or "ARS"
            parts.append(format_money(float(item["amount"]), currency))
    return ", ".join(parts) if parts else empty


def _day(value: object) -> str:
    text = str(value or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return f"{text[8:10]}-{text[5:7]}-{text[0:4]}"
    return text


def _report_text(report: dict[str, Any]) -> str:
    project = report.get("project") if isinstance(report.get("project"), dict) else {}
    progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
    money = report.get("money") if isinstance(report.get("money"), dict) else {}
    code = str(project.get("code") or "").strip() or "—"
    name = str(project.get("name") or "").strip() or "Sin nombre"
    status = str(project.get("statusLabel") or project.get("status") or "").strip()
    client = str(project.get("clientName") or "").strip()
    head = f"{code} · {name}"
    if status:
        head += f" · {status}"
    if client:
        head += f" · {client}"
    lines = [head, f"Avance: {_progress(progress.get('schedulePct'))}"]
    tasks = progress.get("tasks") if isinstance(progress.get("tasks"), dict) else {}
    total = tasks.get("total")
    done = tasks.get("completed")
    if isinstance(total, int) and total > 0:
        finished = done if isinstance(done, int) else 0
        lines.append(f"Tareas: {finished} de {total} hechas.")
    overdue = progress.get("overdue")
    if isinstance(overdue, list) and overdue:
        lines.append(f"Atrasadas: {len(overdue)}.")
    lines.append(f"Falta cobrar: {_money_list(money.get('toCollect'), 'nada')}")
    lines.append(f"Falta pagar: {_money_list(money.get('toPay'), 'nada')}")
    budget = money.get("budget") if isinstance(money.get("budget"), dict) else None
    if budget is None:
        lines.append("Presupuesto: no hay.")
    else:
        title = str(budget.get("name") or "Presupuesto").strip() or "Presupuesto"
        label = str(budget.get("statusLabel") or "").strip()
        if label:
            title = f"{title} ({label})"
        lines.append(f"Presupuesto: {title} · {_money_list(budget.get('estimated'), 'sin monto')}")
    reports = report.get("dailyReports") if isinstance(report.get("dailyReports"), list) else []
    if not reports:
        lines.append("Partes: no hay.")
    else:
        lines.append(f"Partes: {len(reports)}.")
        shown = 0
        for item in reports:
            if not isinstance(item, dict):
                continue
            bits = [
                _day(item.get("date")),
                str(item.get("weather") or "").strip(),
                str(item.get("advanceNotes") or item.get("notes") or "").strip(),
            ]
            line = " · ".join(bit for bit in bits if bit)
            if line:
                lines.append(line)
                shown += 1
            if shown >= 5:
                break
        if len(reports) > shown:
            lines.append(f"Y {len(reports) - shown} partes más.")
    return "\n".join(lines)


def _ambiguous_text(projects: list[Any]) -> str:
    lines = ["Hay más de una obra. ¿Cuál?"]
    for item in projects:
        if isinstance(item, dict):
            lines.append(_project_line(item))
    return "\n".join(lines)


async def _project_rows(token: str, base: str) -> list[dict[str, Any]]:
    payload = await asyncio.to_thread(
        _request, "GET", "/api/jarvis/projects?scope=all", None, token, base
    )
    raw = payload.get("projects")
    if not payload.get("ok") or not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _project_label(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "").strip()
    code = str(item.get("code") or "").strip()
    if len(name) >= 3:
        return name
    return code or name


async def resolve_project(query: str, token: str = "", base: str = "") -> dict[str, Any]:
    """Una obra, varias, o ninguna. El nombre que devuelve entra en el movimiento."""
    text = " ".join(str(query or "").split())
    if not text:
        return {"ok": True, "name": ""}
    token = token or await _bearer()
    base = (base or await _base_url()).rstrip("/")
    rows = await _project_rows(token, base)
    needle = text.casefold()
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for item in rows:
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        folded = {code.casefold(), name.casefold()}
        if needle in folded:
            exact.append(item)
        elif needle in name.casefold() or needle in code.casefold():
            partial.append(item)
        else:
            words = [word for word in re.split(r"[^0-9a-záéíóúñ]+", needle) if len(word) >= 4]
            blob = f"{code} {name}".casefold()
            if words and all(word in blob for word in words):
                partial.append(item)
    chosen = exact or partial
    if len(chosen) == 1:
        return {"ok": True, "matched": True, "name": _project_label(chosen[0])}
    if len(chosen) > 1:
        return {
            "ok": False,
            "ambiguous": True,
            "error": "Hay más de una obra. Preguntá cuál, con código y nombre. No elijas una.",
            "summary": _ambiguous_text(chosen),
            "projects": chosen,
        }
    if len(text) < 3:
        return {"ok": False, "error": "No encontré esa obra. Decime el nombre completo."}
    return {"ok": True, "matched": False, "name": text}


async def _exact_project_name(query: str, token: str, base: str) -> str:
    payload = await asyncio.to_thread(
        _request, "GET", "/api/jarvis/projects?scope=all", None, token, base
    )
    raw = payload.get("projects")
    if not payload.get("ok") or not isinstance(raw, list):
        return ""
    needle = query.casefold()
    found: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        if needle in {code.casefold(), name.casefold()}:
            found.append(item)
    if len(found) != 1:
        return ""
    name = str(found[0].get("name") or "").strip()
    return name if len(name) >= 3 else ""


async def get_obra_report(project: object) -> dict[str, Any]:
    token = await _bearer()
    missing = _missing(token)
    if missing:
        return {"ok": False, "error": missing}
    try:
        query = _project_query(project)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    base = await _base_url()
    path = "/api/jarvis/projects/report?" + urllib.parse.urlencode({"project": query})
    payload = await asyncio.to_thread(_request, "GET", path, None, token, base)
    if payload.get("status") == 400 and len(query) < 3:
        resolved = await _exact_project_name(query, token, base)
        if resolved:
            path = "/api/jarvis/projects/report?" + urllib.parse.urlencode({"project": resolved})
            payload = await asyncio.to_thread(_request, "GET", path, None, token, base)
    if payload.get("status") == 409:
        projects = payload.get("projects") if isinstance(payload.get("projects"), list) else []
        return {
            "ok": False,
            "ambiguous": True,
            "error": "Hay más de una obra. Preguntá cuál, con código y nombre. No elijas una.",
            "summary": _ambiguous_text(projects),
            "projects": [item for item in projects if isinstance(item, dict)],
        }
    if not payload.get("ok"):
        return payload
    report = payload.get("report") if isinstance(payload.get("report"), dict) else {}
    project_info = report.get("project") if isinstance(report.get("project"), dict) else {}
    return {
        "ok": True,
        "summary": _report_text(report),
        "project": {
            "id": project_info.get("id"),
            "code": project_info.get("code"),
            "name": project_info.get("name"),
            "statusLabel": project_info.get("statusLabel"),
            "clientName": project_info.get("clientName"),
        },
        "report": report,
    }


async def get_cash() -> dict[str, Any]:
    token = await _bearer()
    missing = _missing(token)
    if missing:
        return {"ok": False, "error": missing}
    payload = await asyncio.to_thread(_request, "GET", "/api/jarvis/cash", None, token, await _base_url())
    if not payload.get("ok"):
        return payload
    opened = _open_flag(payload)
    text = _summary(payload)
    return {
        "ok": True,
        "open": opened,
        "summary": text,
        "cash": {key: value for key, value in payload.items() if key != "ok"},
    }


async def add_cash_movement(
    direction: object,
    amount: object,
    description: object,
    project: object = None,
) -> dict[str, Any]:
    token = await _bearer()
    missing = _missing(token)
    if missing:
        return {"ok": False, "error": missing}
    try:
        kind = _direction(direction)
        value = _amount(amount)
        text = _description(description)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    obra = _project(project)
    if obra:
        found = await resolve_project(obra, token, await _base_url())
        if not found.get("ok"):
            return found
        obra = str(found.get("name") or "")
    if value <= 0 or value > 100_000_000:
        return {"ok": False, "error": "El importe tiene que ser mayor a cero."}
    current = await get_cash()
    if not current.get("ok"):
        return current
    if current.get("open") is False:
        return {
            "ok": False,
            "error": "La caja está cerrada. Abrila en Tesorería → Caja y pedímelo de nuevo.",
            "summary": current.get("summary"),
        }
    money = format_money(value, "ARS")
    label = "gasto" if kind == "egreso" else "cobro"
    where = f" en {html.escape(obra)}" if obra else ""
    summary = html.escape(str(current.get("summary") or "Consulté la caja."))
    preview = (
        f"<b>Caja</b>\n{summary}\n\n"
        f"Vas a anotar un <b>{label}</b> de {html.escape(money)}{where}: {html.escape(text)}.\n"
        "Todavía no lo anoté."
    )
    action: dict[str, Any] = {
        "type": "cash_movement",
        "direction": kind,
        "amount": value,
        "description": text,
    }
    if obra:
        action["project"] = obra
    return {
        "ok": True,
        "executed": False,
        "confirmation_required": True,
        "preview_html": preview,
        "message": (
            "El movimiento NO se anotó. Ya hay botones Confirmar y Cancelar. "
            "No hagas preguntas. No digas que ya quedó cargado. "
            "No menciones direction, INCOME, EXPENSE ni varios."
        ),
        "action": action,
        "summary": current.get("summary"),
    }


async def perform_cash_movement(
    direction: object,
    amount: object,
    description: object,
    project: object = None,
) -> dict[str, Any]:
    token = await _bearer()
    missing = _missing(token)
    if missing:
        return {"ok": False, "error": missing}
    try:
        kind = _direction(direction)
        value = _amount(amount)
        text = _description(description)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    obra = _project(project)
    if obra:
        found = await resolve_project(obra, token, await _base_url())
        if not found.get("ok"):
            return found
        obra = str(found.get("name") or "")
    body: dict[str, Any] = {
        "direction": _api_direction(kind),
        "amount": value,
        "description": text,
    }
    if obra:
        body["project"] = obra
    result = await asyncio.to_thread(
        _request, "POST", "/api/jarvis/cash-movements", body, token, await _base_url()
    )
    error = str(result.get("error") or "")
    if "INCOME" in error or "EXPENSE" in error:
        result = {**result, "ok": False, "error": "No se guardó el movimiento. Escribí confirmar para reintentar."}
    reply = _saved_reply(result, kind, value, text, obra)
    if reply is None:
        if not result.get("ok"):
            return result
        return {"ok": False, "saved": False, "error": "No se guardó."}
    result["saved"] = True
    result["direction"] = kind
    result["amount"] = value
    result["description"] = text
    result["money"] = format_money(value, "ARS")
    result["reply"] = reply
    if obra:
        result["project"] = obra
    logger.info("Movimiento de caja anotado (%s)", kind)
    return result
