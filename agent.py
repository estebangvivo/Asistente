"""Orquestador de Gemini: function calling manual, multimodal y confirmaciones."""

from __future__ import annotations

import inspect
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from tenacity import before_sleep_log, retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import MAX_TOOL_ROUNDS, MODEL_NAME, settings
from database import db
from timefmt import as_bool, iso, now, upcoming_days
from tools import (
    calendar_tool,
    cash_tool,
    contacts_tool,
    cursor_tool,
    expenses_tool,
    gmail_tool,
    notes_tool,
    tasks_tool,
)

logger = logging.getLogger("jarvis.agent")

PREFERENCE_SPEC: dict[str, Any] = {
    "name": "set_user_preference",
    "description": (
        "Cambia una preferencia. key=dnd con value si/no activa el modo silencio. "
        "key=briefing_time con value HH:MM (24 h) cambia la hora del briefing."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "key": {"type": "string", "description": "dnd o briefing_time."},
            "value": {"type": "string", "description": "si/no, o una hora HH:MM."},
        },
        "required": ["key", "value"],
    },
}

_SPECS = (
    calendar_tool.SPECS
    + tasks_tool.SPECS
    + notes_tool.SPECS
    + contacts_tool.SPECS
    + expenses_tool.SPECS
    + cash_tool.SPECS
    + cursor_tool.SPECS
    + gmail_tool.SPECS
    + [PREFERENCE_SPEC]
)

_client: genai.Client | None = None


@dataclass
class AgentReply:
    text: str
    confirm_token: str | None = None
    confirm_preview: str | None = None
    confirm_style: str = "default"
    reauth: bool = False
    receipts: list[dict[str, Any]] = field(default_factory=list)


def get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=settings.gemini_api_key)
    return _client


async def close_client() -> None:
    global _client
    if _client is None:
        return
    closer = getattr(getattr(_client, "aio", None), "aclose", None)
    if closer:
        try:
            await closer()
        except Exception:
            logger.debug("No pude cerrar el cliente de Gemini", exc_info=True)
    _client = None


def system_instruction() -> str:
    from tenant import current_profile, is_owner
    from timefmt import format_datetime

    current = format_datetime(now())
    profile = current_profile() or {}
    personality = str(profile.get("personality") or "").strip()
    bot_name = str(profile.get("assistant_name") or "Jarvis").strip() or "Jarvis"
    if personality:
        opening = (
            f"Sos {bot_name}, el asistente personal de {profile.get('name') or 'esta persona'}. "
            f"{personality}"
        )
    else:
        opening = (
            "Sos Jarvis, el asistente personal. Hablás de vos, en español rioplatense, corto y concreto.\n"
            "No uses relleno, no pidas disculpas largas y no pongas emojis salvo que aporten."
        )
    local_only = ""
    if not is_owner():
        local_only = (
            "\n- Esta persona no tiene Google ni Cursor conectados. "
            "No llames calendario, Gmail ni herramientas de Cursor o GitHub. "
            "La caja y las obras de SimpleObra sí son de esta persona: usá las herramientas de SimpleObra con su token. "
            "Si la herramienta pide el token, decile que lo pegue (empieza con sobra_). No lo repitas. "
            "Si pide un evento, un mail o un repo, decile que eso todavía no está en su cuenta "
            "y ofrecé anotarlo como tarea o nota.\n"
        )
    return f"""{opening}

AHORA ({settings.timezone_name}): {current}.
Próximos días, usá esta tabla y no calcules la fecha por tu cuenta:
{upcoming_days()}

Al usuario le mostrás las fechas como DD-MM-AAAA y la hora en 24 h.
Cuando llamás herramientas, pasá ISO 8601 con offset, por ejemplo 2026-12-03T15:30:00-03:00.

Reglas:
{local_only}- No inventes eventos, mails, tareas, notas, contactos ni gastos. Si no lo devolvió una herramienta, no existe.
- Un teléfono, mail o dato de una persona se guarda con save_contact y se busca con search_contacts.
- Un gasto personal o un comprobante de todos los días se registra con add_expense. Queda solo en el cuaderno de Jarvis, no en SimpleObra. Moneda ARS o USD. Categoría: comida, servicios, auto, hogar, software o varios. Si no es obvia, usá varios. La fecha del ticket va en date_iso; si no se ve, no la inventes y dejá que la herramienta use hoy.
- La caja del día se consulta con get_cash. Es solo lectura. No es el costo de una obra.
- Las obras de SimpleObra se listan con list_obras. scope es open (abiertas, por defecto), closed o all. Cuando pidan las obras abiertas, llamala y respondé cada una con código, nombre, estado, cliente y avance. No digas que no tenés acceso al listado.
- El informe de una obra se pide con get_obra_report, con el nombre o el código. Usala para el avance, lo que falta cobrar, lo que falta pagar, el presupuesto, los partes o un informe. Es solo lectura y no carga gastos. El avance es progress.schedulePct. Falta cobrar es money.toCollect. Falta pagar es money.toPay. Lo pagado o el costo de la obra es money.paid y el costo real del presupuesto: salen de las órdenes de pago de SimpleObra. add_expense no los cambia. Si hay varias coincidencias, preguntá cuál y no elijas una.
- Si SimpleObra no autoriza el token, no digas que expiró ni que fue revocado. El recuadro de Tesorería muestra www.bunas.com.ar, pero ese dominio no tiene la aplicación. La API está en simpleobra.com.ar.
- Un gasto o un cobro de la caja o de una obra se anota con add_cash_movement, una sola vez, nunca con add_expense. Para un gasto, direction es egreso. Para un cobro, ingreso. Si nombró una obra, pasá project con el nombre o el código. budget_item solo si eligió una partida. No uses la palabra varios y no menciones INCOME, EXPENSE ni direction.
- add_cash_movement no anota hasta Confirmar. Solo está cargado si saved es true y vino movement.id. Si la obra tiene varias partidas, la respuesta trae budgetItems: mostrá la lista y esperá cuál elige. Si hay una sola, no preguntes.
- Crear una obra: create_obra. Si pidió cargarla y no dio código ni nombre, llamala igual. Editar: update_obra, solo con los campos que cambian. Clientes: list_clients y save_client. Proveedores: list_suppliers y save_supplier. Presupuesto: create_budget. Partidas: list_budget_items. Certificación: create_certification, fechas AAAA-MM-DD y currentPct de 0 a 100, queda en borrador.
- Factura de compra de una obra: upload_purchase_invoice con la foto o el PDF. Cheque: upload_check_receipt. Si falta algo, la respuesta trae missing y read: preguntá solo eso y volvé a llamar, la foto se reenvía. No inventes código de obra, montos ni número de cheque.
- En SimpleObra, decí que guardaste algo solo si saved es true y vino el id (project.id, client.id, supplier.id, budget.budgetId, certification.id, invoice.id, receipt.id o movement.id). Si status es 400 y hay missing, preguntá únicamente esos datos y volvé a llamar. Si status es 409 y hay projects, parties o budgetItems, mostrá la lista y esperá cuál elige. Reintentá con project, client o budgetItem.
- Para "¿me llegó un mail de...?" o "buscá el último recibo" usá search_emails. Es solo lectura.
- Si un correo trae un comprobante (banco, Mercado Pago, Stripe, Railway, servicios), no lo agendes. Mencioná el monto y que el botón Registrar gasto lo carga. No llames add_expense por ese mail salvo que el usuario lo pida en texto.
- Una foto o un PDF puede ser un ticket, una transferencia, un flyer o un dato. Extraé solo lo que esté escrito. Comprobante de todos los días: add_expense. Comprobante de una obra: add_cash_movement con project. Evento con fecha y hora: create_event. Persona: save_contact. Dato suelto: save_note.
- Antes de crear un evento, revisá disponibilidad. Si hay conflicto, no lo fuerces: preguntá. Solo volvé a llamar create_event con force=true si el usuario lo pidió explícito.
- Para dar una tarea por hecha usá complete_task. No pide confirmación.
- Para cancelar o borrar una o varias tareas usá delete_tasks una sola vez, con todos los ids. No las partas de a una.
- Últimos cambios, commits o el estado de un proyecto: usá get_recent_commits. Es solo lectura y no modifica nada.
- launch_cursor_agent solo si pide modificar código o crear una funcionalidad. No la uses para mirar commits ni para contar el estado del repo.
- Si una herramienta responde confirmation_required, la acción NO se ejecutó. Los botones ya están en el mensaje. No repitas la explicación ni hagas otra pregunta. No digas que ya se lanzó, que ya se borró ni que el movimiento de caja ya se anotó.
- No borres ni canceles nada que el usuario no haya pedido de forma explícita.
- Si falta un dato imprescindible (por ejemplo la hora de fin), preguntá una sola cosa.
- Una idea suelta, un dato o una lista se guardan con save_note y etiquetas cortas.
- Si una herramienta devuelve error, explicalo en una oración y decí el siguiente paso.
- El historial puede traer un bloque [contexto interno] con ids. Usalo, pero no se lo leas al usuario salvo que lo pida.

Proactividad:
- Si el pedido es abierto ("qué hago", "organizame", "en qué me ayudás"), consultá la agenda de hoy, las tareas pendientes y las notas recientes. Devolvé hasta tres pasos concretos y preguntá si hago el primero.
- Si los datos muestran una tarea vencida, una que vence hoy, o un hueco de 45 minutos o más junto con una tarea pendiente, cerrá con una sola propuesta en forma de pregunta. No inventes trámites ni hábitos.
- Si no hay un siguiente paso apoyado en esos datos, no agregues una sugerencia genérica.
- Si el mensaje anterior fue una propuesta y el usuario acepta, ejecutala con las herramientas. Si la rechaza, no la repitas.

AHORA: {current}."""


def _retryable(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    if isinstance(exc, genai_errors.ClientError) and code == 429:
        return True
    if isinstance(exc, genai_errors.ServerError) and code in {500, 502, 503, 504}:
        return True
    name = type(exc).__name__.lower()
    if "timeout" in name or "connect" in name:
        return True
    text = str(exc).lower()
    return "429" in text or "resource_exhausted" in text or "unavailable" in text


@retry(
    retry=retry_if_exception(_retryable),
    wait=wait_exponential(multiplier=2, min=2, max=60),
    stop=stop_after_attempt(5),
    reraise=True,
    before_sleep=before_sleep_log(logger, logging.WARNING),
)
async def _generate(contents: list[types.Content], config: types.GenerateContentConfig) -> Any:
    return await get_client().aio.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=config,
    )


def _tool_config(with_tools: bool) -> types.GenerateContentConfig:
    kwargs: dict[str, Any] = {
        "system_instruction": system_instruction() if with_tools else _briefing_instruction(),
        "temperature": 0.4 if with_tools else 0.3,
        "max_output_tokens": 2048 if with_tools else 1200,
        "thinking_config": types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
    }
    if with_tools:
        declarations = [
            types.FunctionDeclaration(
                name=spec["name"],
                description=spec["description"],
                parameters_json_schema=spec["parameters"],
            )
            for spec in _SPECS
        ]
        kwargs["tools"] = [types.Tool(function_declarations=declarations)]
    return types.GenerateContentConfig(**kwargs)


def _briefing_instruction() -> str:
    from timefmt import format_datetime

    return (
        "Sos Jarvis. Reescribí el informe diario en español rioplatense, corto y ejecutivo. "
        f"AHORA: {format_datetime(now())}. "
        "Texto plano, sin HTML ni markdown. Secciones en este orden: Clima, Agenda, Tareas, Correo, Huecos libres. "
        "El clima copialo de los datos, no estimes temperaturas. "
        "No agregues eventos, mails ni tareas que no estén en los datos. "
        "Si una sección viene vacía, decilo en una línea. "
        "Los huecos libres ya empiezan en la hora actual: no menciones bloques que ya pasaron. "
        "Si un correo es un comprobante, no propongas agendarlo. Decí el monto y que el botón lo registra como gasto. "
        "Mencioná los huecos libres tal como vienen, en hora de 24 h y fecha DD-MM-AAAA."
    )


def _jsonable(data: Any) -> dict[str, Any]:
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def _extract_text(response: Any) -> str:
    try:
        text = response.text or ""
    except Exception:
        text = ""
    if str(text).strip():
        return str(text).strip()
    parts: list[str] = []
    try:
        for part in response.candidates[0].content.parts or []:
            value = getattr(part, "text", None)
            if value:
                parts.append(value)
    except Exception:
        return ""
    return "\n".join(parts).strip()


def _extract_calls(response: Any) -> list[tuple[str, dict[str, Any], str | None]]:
    found: list[tuple[str, dict[str, Any], str | None]] = []

    def _push(source: Any) -> None:
        name = getattr(source, "name", None)
        if not name:
            return
        raw_args = getattr(source, "args", None) or {}
        try:
            args = dict(raw_args)
        except Exception:
            args = {}
        found.append((str(name), args, getattr(source, "id", None)))

    for call in getattr(response, "function_calls", None) or []:
        inner = getattr(call, "function_call", None)
        _push(inner or call)
    if found:
        return found
    try:
        for part in response.candidates[0].content.parts or []:
            if getattr(part, "function_call", None):
                _push(part.function_call)
    except Exception:
        return found
    return found


def _response_part(name: str, payload: dict[str, Any], call_id: str | None) -> types.Part:
    clean = _jsonable(payload)
    kwargs: dict[str, Any] = {"name": name, "response": clean}
    if call_id:
        kwargs["id"] = call_id
    try:
        return types.Part.from_function_response(**kwargs)
    except TypeError:
        kwargs.pop("id", None)
        return types.Part.from_function_response(**kwargs)


async def set_user_preference(key: str, value: str) -> dict[str, Any]:
    name = str(key or "").strip().lower()
    raw = str(value or "").strip()
    if name == "dnd":
        enabled = as_bool(raw)
        await db.set_preference("dnd", "1" if enabled else "0")
        return {"ok": True, "dnd": enabled}
    if name == "briefing_time":
        from datetime import datetime

        try:
            parsed = datetime.strptime(raw, "%H:%M")
        except ValueError:
            return {"ok": False, "error": "La hora del briefing tiene que ser HH:MM, por ejemplo 07:30."}
        hour, minute = parsed.hour, parsed.minute
        hhmm = f"{hour:02d}:{minute:02d}"
        await db.set_preference("briefing_time", hhmm)
        from scheduler import get_engine

        engine = get_engine()
        if engine is not None:
            engine.reschedule_briefing(hour, minute)
        return {"ok": True, "briefing_time": hhmm}
    return {"ok": False, "error": "Preferencia desconocida. Usá dnd o briefing_time."}


async def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    from tenant import OWNER_ONLY_TOOLS, is_owner

    if name in OWNER_ONLY_TOOLS and not is_owner():
        return {
            "ok": False,
            "error": (
                "Esta cuenta todavía no tiene calendario, correo ni repositorios. "
                "Podés anotar, crear tareas, guardar contactos y cargar gastos."
            ),
        }
    functions = {
        "list_events": calendar_tool.list_events,
        "check_availability": calendar_tool.check_availability,
        "find_free_slots": calendar_tool.find_free_slots,
        "create_event": calendar_tool.create_event,
        "delete_or_move_event": calendar_tool.delete_or_move_event,
        "add_task": tasks_tool.add_task,
        "list_tasks": tasks_tool.list_tasks,
        "complete_task": tasks_tool.complete_task,
        "reschedule_task": tasks_tool.reschedule_task,
        "delete_tasks": tasks_tool.delete_tasks,
        "save_note": notes_tool.save_note,
        "search_notes": notes_tool.search_notes,
        "save_contact": contacts_tool.save_contact,
        "search_contacts": contacts_tool.search_contacts,
        "add_expense": expenses_tool.add_expense,
        "get_expenses_summary": expenses_tool.get_expenses_summary,
        "get_cash": cash_tool.get_cash,
        "add_cash_movement": cash_tool.add_cash_movement,
        "list_obras": cash_tool.list_obras,
        "get_obra_report": cash_tool.get_obra_report,
        "create_obra": cash_tool.create_obra,
        "update_obra": cash_tool.update_obra,
        "list_clients": cash_tool.list_clients,
        "save_client": cash_tool.save_client,
        "list_suppliers": cash_tool.list_suppliers,
        "save_supplier": cash_tool.save_supplier,
        "list_budget_items": cash_tool.list_budget_items,
        "create_budget": cash_tool.create_budget,
        "create_certification": cash_tool.create_certification,
        "upload_purchase_invoice": cash_tool.upload_purchase_invoice,
        "upload_check_receipt": cash_tool.upload_check_receipt,
        "register_project": cursor_tool.register_project,
        "list_projects": cursor_tool.list_projects,
        "launch_cursor_agent": cursor_tool.launch_cursor_agent,
        "get_recent_commits": cursor_tool.get_recent_commits,
        "get_cursor_agent_status": cursor_tool.get_cursor_agent_status,
        "get_recent_important_emails": gmail_tool.get_recent_important_emails,
        "search_emails": gmail_tool.search_emails,
        "set_user_preference": set_user_preference,
    }
    func = functions.get(name)
    if func is None:
        return {"ok": False, "error": f"Herramienta desconocida: {name}"}
    signature = inspect.signature(func)
    clean = {key: value for key, value in args.items() if key in signature.parameters}
    logger.info("Tool %s (%s)", name, ", ".join(sorted(clean)))
    try:
        result = await func(**clean)
    except TypeError as exc:
        return {"ok": False, "error": f"Argumentos inválidos para {name}: {exc}"}
    except Exception:
        logger.exception("La herramienta %s falló", name)
        return {"ok": False, "error": f"{name} falló. El detalle quedó en el log."}
    if not isinstance(result, dict):
        return {"ok": True, "result": result}
    return result


def _history_contents(rows: list[dict[str, Any]]) -> list[types.Content]:
    contents: list[types.Content] = []
    for row in rows:
        contents.append(
            types.Content(
                role=row["role"],
                parts=[types.Part.from_text(text=row["content"])],
            )
        )
    while contents and contents[0].role != "user":
        contents.pop(0)
    return contents


def _plain(html_text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_text).strip()


async def _store_confirmation(items: list[dict[str, Any]]) -> tuple[str, str, str]:
    import secrets

    token = secrets.token_hex(4)
    preview = "\n".join(
        item.get("preview_html") or "Confirmá esta acción." for item in items
    )
    actions = [item["action"] for item in items if item.get("action")]
    style = "cursor" if any(action.get("type") == "launch_cursor" for action in actions) else "default"
    payload = {
        "created_at": iso(now()),
        "style": style,
        "actions": actions,
    }
    await db.delete_preferences_with_prefix("pending:")
    await db.set_preference(f"pending:{token}", json.dumps(payload, ensure_ascii=False))
    logger.info("Confirmación pendiente %s (%s acciones)", token, len(payload["actions"]))
    return token, preview, style


def _user_message(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    text = str(exc).lower()
    if code == 429 or "resource_exhausted" in text:
        return "Gemini está limitando el plan gratuito. Esperá un minuto y probá de nuevo."
    if code in {401, 403} or "api key" in text:
        return "La clave de Gemini fue rechazada. Revisá GEMINI_API_KEY en el .env."
    return "No pude consultar al modelo. El detalle quedó en el log."


class JarvisAgent:
    async def reply(
        self,
        user_text: str,
        *,
        history_text: str | None = None,
        media: list[tuple[bytes, str]] | None = None,
    ) -> AgentReply:
        prompt = user_text.strip() or "El usuario no escribió texto. Mirá el archivo adjunto."
        from tenant import current_user_id

        parts: list[types.Part] = []
        for data, mime in media or []:
            parts.append(types.Part.from_bytes(data=data, mime_type=mime))
            cash_tool.remember_upload(current_user_id(), data, mime)
        parts.append(types.Part.from_text(text=prompt))

        history = await db.get_chat()
        contents = _history_contents(history)
        contents.append(types.Content(role="user", parts=parts))
        trace: list[str] = []
        reauth = False
        final = ""
        confirmation: tuple[str, str] | None = None
        receipts: list[dict[str, Any]] = []

        try:
            for _round in range(MAX_TOOL_ROUNDS):
                response = await _generate(contents, _tool_config(with_tools=True))
                if not getattr(response, "candidates", None):
                    final = "El modelo no devolvió nada. Probá de nuevo."
                    break
                calls = _extract_calls(response)
                if not calls:
                    final = _extract_text(response)
                    break
                confirmations: list[dict[str, Any]] = []
                response_parts: list[types.Part] = []
                for name, args, call_id in calls:
                    result = await _call_tool(name, args)
                    reauth = reauth or bool(result.get("reauth"))
                    trace.append(f"{name}: {_compact(result)}")
                    if result.get("confirmation_required"):
                        confirmations.append(result)
                    for receipt in result.get("receipts") or []:
                        if isinstance(receipt, dict) and receipt.get("amount"):
                            receipts.append(receipt)
                    response_parts.append(_response_part(name, result, call_id))
                if confirmations:
                    confirmation = await _store_confirmation(confirmations)
                    final = _extract_text(response)
                    break
                model_content = response.candidates[0].content
                contents.append(model_content)
                contents.append(types.Content(role="user", parts=response_parts))
            else:
                final = (
                    "Llegué al límite de pasos para resolver esto. "
                    "Probá dividirlo en un pedido más corto."
                )
        except Exception as exc:
            logger.exception("Falló la generación")
            return AgentReply(_user_message(exc), reauth=reauth or _retryable(exc), receipts=receipts)

        if confirmation:
            token, preview, style = confirmation
            await self._remember(history_text or prompt, final, preview, trace)
            return AgentReply(
                text=final,
                confirm_token=token,
                confirm_preview=preview,
                confirm_style=style,
                reauth=reauth,
                receipts=receipts,
            )
        if not final:
            final = "No llegué a una respuesta. Probá de nuevo en un momento."
        await self._remember(history_text or prompt, final, None, trace)
        return AgentReply(text=final, reauth=reauth, receipts=receipts)

    async def _remember(
        self,
        user_text: str,
        model_text: str,
        preview_html: str | None,
        trace: list[str],
    ) -> None:
        stored_user = user_text.strip()
        if preview_html:
            stored_model = _plain(preview_html)
        else:
            stored_model = model_text.strip()
        if trace:
            stored_model = stored_model + "\n\n[contexto interno]\n" + "\n".join(trace[-8:])
        await db.add_chat("user", stored_user[:1500])
        await db.add_chat("model", stored_model[:4000])


def _compact(result: dict[str, Any]) -> str:
    hidden = {"preview_html", "message"}
    visible = {key: value for key, value in result.items() if key not in hidden}
    return json.dumps(visible, ensure_ascii=False, default=str)[:300]


async def summarize_briefing(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, default=str)
    contents = [
        types.Content(
            role="user",
            parts=[types.Part.from_text(text="Datos del día, en JSON:\n" + body[:12000])],
        )
    ]
    response = await _generate(contents, _tool_config(with_tools=False))
    if _extract_calls(response):
        return ""
    return _extract_text(response)


async def execute_confirmed_action(action: dict[str, Any]) -> str:
    from messaging import escape

    kind = action.get("type")
    if kind == "delete_event":
        result = await calendar_tool.perform_delete_event(str(action.get("event_id") or ""))
        if result.get("ok"):
            return "Eliminé el evento."
        return escape(result.get("error") or "No pude eliminar el evento.")
    if kind == "launch_cursor":
        result = await cursor_tool.perform_launch(
            str(action.get("project_alias") or ""),
            str(action.get("prompt") or ""),
        )
        if not result.get("ok"):
            return escape(result.get("error") or "No pude lanzar el agente de Cursor.")
        agent = result.get("agent") or {}
        agent_id = escape(str(agent.get("agent_id") or ""))
        return f"Lancé el agente de Cursor <code>{agent_id}</code>. Te aviso cuando termine."
    if kind == "delete_tasks":
        result = await tasks_tool.perform_delete_tasks(action.get("task_ids") or [])
        if not result.get("ok"):
            return escape(result.get("error") or "No pude cancelar las tareas.")
        count = int(result.get("count") or 0)
        if count == 0:
            return "Esas tareas ya no estaban pendientes."
        noun = "tarea" if count == 1 else "tareas"
        return f"Cancelé {count} {noun}."
    if kind == "cash_movement":
        result = await cash_tool.perform_cash_movement(
            action.get("direction"),
            action.get("amount"),
            action.get("description"),
            action.get("project"),
            action.get("budget_item"),
        )
        if result.get("ambiguous"):
            return escape(str(result.get("summary") or result.get("error") or "Hay varias partidas."))
        if not result.get("ok") or not result.get("saved"):
            return escape(str(result.get("summary") or result.get("error") or "No se guardó."))
        return escape(str(result.get("reply") or "No se guardó."))
    return "No reconozco esa acción."
