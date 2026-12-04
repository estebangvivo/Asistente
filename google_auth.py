"""OAuth2 de Calendar, Tasks y Gmail, con refresco automático y alta por SSH."""

from __future__ import annotations

import argparse
import json
import logging
import threading
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from config import CREDENTIALS_PATH, TOKEN_PATH

logger = logging.getLogger("jarvis.google")

SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/gmail.readonly",
]
OAUTH_PORT = 8765
REDIRECT_URI = f"http://localhost:{OAUTH_PORT}/"

_lock = threading.Lock()


class GoogleReauthRequired(RuntimeError):
    """El refresh token venció o no alcanza. Hay que correr google_auth.py."""


class GoogleUnavailable(RuntimeError):
    """Corte de red o API caída. El token sigue guardado y la base local sigue sirviendo."""


class GoogleApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _save(creds: Credentials) -> None:
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    try:
        TOKEN_PATH.chmod(0o600)
    except OSError:
        pass


def _missing_credentials_message() -> str:
    return (
        f"No encuentro {CREDENTIALS_PATH.name}. Descargá el cliente OAuth de "
        "escritorio desde Google Cloud Console y guardalo en la raíz del proyecto."
    )


def load_credentials() -> Credentials:
    """Devuelve credenciales vigentes. Refresca el access token si expiró."""
    with _lock:
        if not TOKEN_PATH.exists():
            raise GoogleReauthRequired(
                "Google todavía no está autorizado. En el servidor corré: python google_auth.py"
            )
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        if creds.has_scopes and not creds.has_scopes(SCOPES):
            raise GoogleReauthRequired(
                "El token no tiene Calendar, Tasks y Gmail. Volvé a correr python google_auth.py"
            )
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as exc:
                logger.error("No se pudo refrescar el token de Google: %s", exc)
                raise GoogleReauthRequired(
                    "El acceso a Google venció. Entrá por SSH y corré python google_auth.py"
                ) from exc
            except Exception as exc:
                if not _transient(exc):
                    raise
                logger.warning("No pude renovar el token por un corte de red: %s", exc)
                raise GoogleUnavailable(
                    "Google no responde ahora. Sigo con tareas, notas, contactos y gastos locales."
                ) from exc
            _save(creds)
            logger.info("Access token de Google refrescado")
            return creds
        raise GoogleReauthRequired(
            "No hay refresh token. En el servidor corré python google_auth.py"
        )


def build_service(api: str, version: str) -> Any:
    creds = load_credentials()
    return build(api, version, credentials=creds, cache_discovery=False)


def _http_error_text(exc: HttpError) -> str:
    try:
        payload = json.loads(exc.content.decode("utf-8"))
        message = payload.get("error", {}).get("message") or str(exc)
    except Exception:
        message = str(exc)
    return str(message)[:400]


def call_google(func: Callable[[], Any]) -> Any:
    try:
        return func()
    except (GoogleReauthRequired, GoogleUnavailable):
        raise
    except HttpError as exc:
        status = int(getattr(exc.resp, "status", 0) or 0)
        raise GoogleApiError(status, _http_error_text(exc)) from exc
    except Exception as exc:
        if _transient(exc):
            logger.warning("Google no respondió: %s", exc)
            raise GoogleUnavailable(
                "Google no responde ahora. Sigo con tareas, notas, contactos y gastos locales."
            ) from exc
        raise


def token_status() -> dict[str, str]:
    """Lee token.json sin renovarlo. No tira el proceso si falta o está vencido."""
    from datetime import timezone

    from timefmt import format_datetime, now

    if not TOKEN_PATH.exists():
        return {
            "state": "expirado",
            "detail": "No hay token.json. Corré python google_auth.py",
        }
    try:
        raw = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
        creds = Credentials.from_authorized_user_info(raw, SCOPES)
    except Exception:
        logger.warning("token.json no se pudo leer", exc_info=True)
        return {
            "state": "expirado",
            "detail": "token.json no se puede leer. Volvé a correr python google_auth.py",
        }
    if not creds.refresh_token:
        return {
            "state": "expirado",
            "detail": "No hay refresh token. Corré python google_auth.py",
        }
    expiry = creds.expiry
    if expiry is None:
        return {"state": "válido", "detail": "Hay refresh token"}
    aware = expiry if expiry.tzinfo else expiry.replace(tzinfo=timezone.utc)
    local = aware.astimezone(now().tzinfo)
    remaining = local - now()
    shown = format_datetime(local)
    if remaining.total_seconds() <= 0:
        return {
            "state": "expirado",
            "detail": f"El access token venció el {shown}. Se renueva solo si Google responde",
        }
    if remaining.total_seconds() <= 15 * 60:
        return {"state": "próximo a vencer", "detail": f"Vence el {shown}"}
    return {"state": "válido", "detail": f"Access token hasta {shown}"}


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, RefreshError):
        return False
    if isinstance(exc, (TransportError, TimeoutError, ConnectionError, OSError)):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name or "transport" in name


def ping() -> dict[str, Any]:
    """Comprueba Calendar, Tasks y Gmail con una lectura mínima."""
    try:
        load_credentials()
    except GoogleReauthRequired as exc:
        return {
            "ok": False,
            "calendar": "reauth",
            "tasks": "reauth",
            "gmail": "reauth",
            "error": str(exc),
        }
    except GoogleUnavailable as exc:
        return {
            "ok": False,
            "calendar": "sin red",
            "tasks": "sin red",
            "gmail": "sin red",
            "error": str(exc),
        }

    result: dict[str, Any] = {"ok": True, "calendar": "ok", "tasks": "ok", "gmail": "ok"}

    def _check(name: str, api: str, version: str, caller: Callable[[Any], Any]) -> None:
        try:
            service = build_service(api, version)
            call_google(lambda: caller(service))
        except Exception as exc:
            result[name] = str(exc)[:180]
            result["ok"] = False

    _check(
        "calendar",
        "calendar",
        "v3",
        lambda service: service.calendarList().list(maxResults=1).execute(),
    )
    _check(
        "tasks",
        "tasks",
        "v1",
        lambda service: service.tasklists().list(maxResults=1).execute(),
    )
    _check(
        "gmail",
        "gmail",
        "v1",
        lambda service: service.users().getProfile(userId="me").execute(),
    )
    return result


def _flow() -> InstalledAppFlow:
    if not CREDENTIALS_PATH.exists():
        raise SystemExit(_missing_credentials_message())
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    flow.redirect_uri = REDIRECT_URI
    return flow


def _run_paste_flow() -> Credentials:
    """Imprime la URL y espera el código o la URL de redirección. No abre navegador."""
    flow = _flow()
    auth_url, _state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
    )
    print()
    print("Autorización de Google para un servidor sin escritorio.")
    print("open_browser=False: esta consola no abre ningún navegador.")
    print()
    print("1. Abrí esta URL en el navegador de tu PC:")
    print()
    print(auth_url)
    print()
    print(
        "2. Iniciá sesión con la cuenta de prueba, aceptá los permisos y, "
        "cuando el navegador intente entrar a localhost y falle, copiá la URL "
        "completa de la barra de direcciones."
    )
    print(f"   Tiene que empezar con {REDIRECT_URI}")
    print("3. Pegala acá. También sirve pegar solo el código.")
    print()
    raw = input("URL de redirección o código: ").strip()
    if not raw:
        raise SystemExit("No pegaste nada. Cancelado.")
    if "error=" in raw and "code=" not in raw:
        query = parse_qs(urlparse(raw).query)
        message = query.get("error", ["autorización rechazada"])[0]
        raise SystemExit(f"Google devolvió un error: {message}")
    if raw.startswith("http://") or raw.startswith("https://"):
        flow.fetch_token(authorization_response=raw)
    else:
        flow.fetch_token(code=raw)
    return flow.credentials


def _run_local_server() -> Credentials:
    """Para cuando hay un túnel SSH: ssh -L 8765:localhost:8765 usuario@servidor."""
    flow = _flow()
    print()
    print(
        f"Servidor local en {REDIRECT_URI} con open_browser=False. "
        "Si estás por SSH, abrí antes el túnel: ssh -L 8765:localhost:8765 ..."
    )
    return flow.run_local_server(
        host="localhost",
        port=OAUTH_PORT,
        open_browser=False,
        redirect_uri_trailing_slash=True,
        authorization_prompt_message="Abrí esta URL en tu navegador:\n{url}",
        success_message="Jarvis ya recibió la autorización. Podés cerrar esta pestaña.",
        access_type="offline",
        prompt="consent",
    )


def _verify(creds: Credentials) -> None:
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    service.calendarList().list(maxResults=1).execute()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Autoriza a Jarvis contra Calendar, Tasks y Gmail."
    )
    parser.add_argument(
        "--local-server",
        action="store_true",
        help=(
            "Escucha en localhost:8765 (open_browser=False). "
            "Sirve si abrís un túnel SSH hacia ese puerto."
        ),
    )
    args = parser.parse_args()

    if TOKEN_PATH.exists():
        answer = input("Ya existe token.json. ¿Lo reemplazo? [s/N]: ").strip().lower()
        if answer not in {"s", "si", "sí", "y", "yes"}:
            raise SystemExit("Cancelado. Se mantiene el token actual.")

    creds = _run_local_server() if args.local_server else _run_paste_flow()
    if not creds.refresh_token:
        raise SystemExit(
            "Google no entregó refresh token. Borrá el acceso de Jarvis en "
            "https://myaccount.google.com/permissions y corré este comando de nuevo."
        )
    _save(creds)
    try:
        _verify(creds)
    except Exception as exc:
        raise SystemExit(f"El token se guardó, pero Calendar no respondió: {exc}") from exc
    print(f"Listo. Guardé {TOKEN_PATH} y Calendar respondió.")


if __name__ == "__main__":
    main()
