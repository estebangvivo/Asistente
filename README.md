# Jarvis

Asistente personal para agenda, tareas, recordatorios y notas. Corre 24/7 en un servidor sin escritorio, habla por Telegram y usa Gemini en el tier gratuito. Calendar, Tasks y Gmail se leen con OAuth de una cuenta personal: no hay APIs de pago.

Zona horaria fija: `America/Argentina/Cordoba`. Fechas hacia vos: `DD-MM-AAAA` y reloj de 24 h.

## Qué hace solo

| Cuándo | Qué |
|---|---|
| 07:30, o la hora que guardés en preferencias | Briefing: clima de Villa María (Open-Meteo, sin API key), agenda del día, tareas vencidas o de hoy, correos de personas, bancos y servicios, huecos desde la hora actual hasta las 21:00, un plan de hasta tres ítems y una propuesta con botones **Hacerlo** y **Ahora no**. Un comprobante trae el botón Registrar gasto |
| 13:30 | Una sola propuesta, con **Hacerlo** y **Ahora no**, si hay un paso concreto. Si no hay nada, no escribe. **Ahora no** deja esa propuesta quieta el resto del día |
| 17:30 | Cómo sigue el plan de la mañana. Si no había plan, una propuesta. Si no queda nada, no escribe |
| Cada 45 minutos, de 08:00 a 22:00 | Radar. Si no hay un evento en los próximos 90 minutos ni una tarea que venza en 2 horas, no manda nada. En el mismo ciclo mira los agentes de Cursor que siguen en curso y avisa una sola vez cuando terminan o fallan, con el link de la rama o del Pull Request |
| 21:00 | Cierre: tareas de hoy que quedaron abiertas, cuál conviene cerrar primero, y un botón para pasarlas todas a mañana 09:00 |
| Domingo 03:00 | Copia comprimida de `data/jarvis.db` en `backups/`. Conserva las últimas 4 y borra alertas de más de 30 días |

`/silencio` pausa briefing, propuestas, radar y cierre. El backup sigue corriendo. Volvé a mandar `/silencio` para reactivar.

En el chat, si le preguntás qué hacer, mira agenda, tareas y notas y te propone el siguiente paso. Si aceptás una propuesta, la ejecuta.

Los comandos `/hoy`, `/tareas`, `/notas`, `/gastos`, `/semana`, `/exportar`, `/silencio` y `/estado` no gastan tokens de Gemini. `/test_briefing` sí, porque arma el resumen con el modelo.

Borrar un evento de Calendar o cancelar tareas no se ejecuta hasta que apretás **Confirmar**. Marcar una tarea como hecha no pide esa confirmación.

## Estructura

```
main.py                 arranque, señales y registro de handlers
config.py               .env, rutas y constantes
database.py             SQLite con WAL
google_auth.py          OAuth y modo consola para SSH
agent.py                Gemini, tools y confirmaciones
scheduler.py            briefing, propuestas, radar, cierre y backup
handlers.py             comandos, voz, fotos y botones
messaging.py            mensajes largos de Telegram
timefmt.py              fechas en Córdoba
tools/calendar_tool.py
tools/tasks_tool.py
tools/notes_tool.py
tools/contacts_tool.py
tools/expenses_tool.py
tools/cursor_tool.py
tools/gmail_tool.py
```

La base queda en `data/jarvis.db` con estas tablas:

- `tasks`: título, categoría (`personal`, `trabajo`, `desarrollo`, `hogar`), vencimiento, recurrencia (`none`, `daily`, `weekly`, `monthly`), prioridad (`alta`, `media`, `baja`) y estado.
- `notes`: texto y etiquetas. Si SQLite trae FTS5, la búsqueda lo usa.
- `contacts`: nombre, relación o empresa, teléfono, mail y notas.
- `expenses`: importe, moneda (`ARS` o `USD`), categoría (`comida`, `servicios`, `auto`, `hogar`, `software`, `varios`), descripción y fecha.
- `projects`: alias, URL del repo y rama base para Cursor.
- `cursor_tasks`: agente lanzado, proyecto, pedido, estado y link del PR o de la rama.
- `notification_log`: clave única para no repetir la misma alerta.
- `chat_history`: últimos 20 mensajes.
- `user_preferences`: hora del briefing y modo silencio.

## 1. Bot de Telegram

1. Abrí Telegram y hablá con [@BotFather](https://t.me/BotFather).
2. Mandá `/newbot`.
3. Elegí un nombre visible y un usuario que termine en `bot`.
4. Copiá el token. Va en `TELEGRAM_BOT_TOKEN`. No lo pegues en el chat ni en un repo.
5. Abrí [@userinfobot](https://t.me/userinfobot) y mandá `/start`.
6. Copiá el `Id` numérico. Va en `ALLOWED_TELEGRAM_USER_ID`. Jarvis ignora al resto.

## 2. Clave de Gemini

1. Entrá a [Google AI Studio](https://aistudio.google.com/apikey) con la misma cuenta de Google, o con otra: da igual.
2. Creá una API key del tier gratuito. No actives facturación.
3. Pegala en `GEMINI_API_KEY`.

El modelo es `gemini-3.5-flash-lite`, con razonamiento al mínimo para que el chat responda rápido. Google ya no habilita `gemini-2.5-flash` para API keys nuevas. Si Google responde 429, Jarvis reintenta con espera exponencial (hasta 5 veces, entre 2 y 60 segundos) y, si sigue limitado, te lo dice en el chat. El briefing, si Gemini no responde, sale igual armado directo desde el calendario y la base.

## 3. Google Cloud Console

Jarvis necesita un cliente OAuth de **escritorio** y tres APIs habilitadas. El uso personal entra en la cuota gratuita de esas APIs.

### Proyecto y APIs

1. Entrá a [Google Cloud Console](https://console.cloud.google.com/).
2. Arriba, creá un proyecto. Por ejemplo `jarvis`.
3. Menú **APIs y servicios → Biblioteca**. Habilitá, una por una:
   - Google Calendar API
   - Google Tasks API
   - Gmail API

### Pantalla de consentimiento

1. **APIs y servicios → Pantalla de consentimiento de OAuth**.
2. Tipo de usuario: **Externo**. Creala.
3. Completá nombre de la app (`Jarvis`), tu mail de asistencia y el mail del desarrollador. Guardá.
4. En **Permisos** (scopes), agregá exactamente estos tres:
   - `https://www.googleapis.com/auth/calendar`
   - `https://www.googleapis.com/auth/tasks`
   - `https://www.googleapis.com/auth/gmail.readonly`
5. En **Usuarios de prueba**, agregá el Gmail con el que vas a autorizar el calendario. Si no está en esa lista, Google bloquea el acceso mientras la app sigue en pruebas.
6. Dejá el estado de publicación en **Testing**.

En modo Testing el refresh token dura 7 días. Cuando vence, Jarvis te avisa por Telegram y hay que volver a correr `python google_auth.py`. Para no renovarlo todas las semanas podés pasar la pantalla a **En producción**. Gmail es un permiso sensible: Google puede mostrar la advertencia de app no verificada. En tu propia cuenta se puede continuar con **Configuración avanzada → Ir a Jarvis (no seguro)**. No hace falta verificación de Google si el único usuario sos vos.

Jarvis solo lee el correo (remitente, asunto y extracto). No manda, no borra y no marca como leído.

### Credenciales

1. **APIs y servicios → Credenciales → Crear credenciales → ID de cliente de OAuth**.
2. Tipo de aplicación: **Aplicación de escritorio**. No uses "Aplicación web".
3. Descargá el JSON y copialo al servidor como `credentials.json`, en la misma carpeta que `main.py`.
4. `chmod 600 credentials.json`.

## 4. Instalación en Ubuntu Server 26.04 LTS

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip
sudo useradd --system --create-home --shell /usr/sbin/nologin jarvis || true
sudo mkdir -p /opt/jarvis
sudo chown jarvis:jarvis /opt/jarvis
```

Copiá el proyecto a `/opt/jarvis` (git, scp o rsync) y después:

```bash
sudo -u jarvis -H bash -lc 'cd /opt/jarvis && bash setup.sh'
sudo -u jarvis -H nano /opt/jarvis/.env
```

`.env`:

```
TELEGRAM_BOT_TOKEN=123456:abc
ALLOWED_TELEGRAM_USER_ID=123456789
GEMINI_API_KEY=AIza...
TIMEZONE=America/Argentina/Cordoba
```

```bash
sudo chmod 600 /opt/jarvis/.env /opt/jarvis/credentials.json
```

`setup.sh` crea `.venv`, instala `requirements.txt` y las carpetas `data/`, `backups/` y `logs/`.

## 5. Autorizar Google por SSH

El servidor no abre un navegador. El flujo por defecto imprime la URL (`open_browser=False`) y espera que pegues la redirección.

```bash
sudo -u jarvis -H bash -lc 'cd /opt/jarvis && .venv/bin/python google_auth.py'
```

1. Copiá la URL que imprime la consola.
2. Abrila en el navegador de tu PC, con el Gmail que agregaste como usuario de prueba.
3. Aceptá los tres permisos. Si aparece la advertencia de app no verificada, entrá por **Configuración avanzada**.
4. El navegador va a intentar abrir `http://localhost:8765/?code=...&state=...` y va a fallar. Eso es esperable: ese puerto está en el servidor, no en tu PC.
5. Copiá la URL completa de la barra de direcciones, aunque la página no haya cargado.
6. Pegala en la sesión SSH y apretá Enter.

Tiene que decir que Calendar respondió y dejar `token.json` al lado de `main.py`.

```bash
sudo chmod 600 /opt/jarvis/token.json
```

Si preferís un túnel en lugar de copiar la URL:

```bash
ssh -L 8765:localhost:8765 usuario@tu-servidor
sudo -u jarvis -H bash -lc 'cd /opt/jarvis && .venv/bin/python google_auth.py --local-server'
```

`--local-server` también usa `open_browser=False`. El navegador de tu PC, gracias al túnel, llega a localhost:8765 y la consola sigue sola.

Si más adelante Google responde `invalid_grant`, borrá el acceso de Jarvis en [Permisos de la cuenta](https://myaccount.google.com/permissions) y corré `google_auth.py` de nuevo.

## 6. Servicio systemd

Revisá que `jarvis.service` apunte a `/opt/jarvis` y al usuario `jarvis`. Si usás otra ruta, editalo.

```bash
sudo cp /opt/jarvis/jarvis.service /etc/systemd/system/jarvis.service
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis.service
sudo systemctl status jarvis.service
```

`Restart=always` y `RestartSec=10` lo levantan de nuevo si el proceso muere, si reiniciás el servidor o si vuelve la luz. Espera `network-online.target`, así no arranca antes de que el router tenga red. Si Google no autoriza o no responde, el proceso sigue con tareas, notas, contactos y gastos, y manda un solo aviso por día con el comando para renovar `token.json`. `enable` lo deja en el arranque.

Logs del proceso y de la app:

```bash
journalctl -u jarvis -f
sudo -u jarvis tail -f /opt/jarvis/logs/jarvis.log
```

Parar, arrancar o recargar después de un cambio:

```bash
sudo systemctl restart jarvis.service
```

## Comandos

| Comando | Respuesta |
|---|---|
| `/start` | Ayuda |
| `/hoy` | Eventos de hoy y tareas vencidas o de hoy |
| `/tareas` | Pendientes, con botones para completar |
| `/notas` | Últimas 10 notas |
| `/gastos` | Resumen del mes actual, por categoría, directo de SQLite |
| `/semana` | Eventos y tareas con vencimiento de los próximos 7 días, agrupados por día |
| `/exportar` | Te manda un zip con los CSV de tareas, notas, contactos y gastos |
| `/silencio` | Alterna el modo no molestar |
| `/estado` | Uptime, RAM del proceso, estado de `token.json`, Calendar, Tasks, Gmail, pendientes, notas, contactos, gastos del mes y último backup (fecha y tamaño) |
| `/test_briefing` | Corre ahora el briefing completo: Calendar, tareas, Gmail y resumen de Gemini |

Hay una cuenta por persona de Telegram. Cada una tiene sus tareas, notas, contactos, gastos, historial y forma de hablar. El calendario, Gmail y Cursor quedan en la cuenta principal hasta que la otra persona conecte los suyos.

`CURSOR_API_KEY` es opcional. Sin ella Jarvis arranca igual. Con la clave, podés registrar un repo (`alias` + URL https + rama) y pedir que lance un agente de Cursor. No lo lanza hasta que apretás **Lanzar en Cursor**. La clave se crea en el dashboard de Cursor, en Cloud Agents. Preguntar por últimos commits, cambios o el estado de un proyecto consulta GitHub en solo lectura (`GITHUB_TOKEN` también es opcional) y no lanza un agente.

En el chat libre podés decir, por ejemplo: "agendame dentista el martes que viene a las 10", "anotá que el módem es el de la caja azul #casa", "qué tengo mañana", "pasá la reunión de las 15 a las 17", "buscá la nota del libro", "guardá que el mail de Gustavo es gustavo@ejemplo.com", "pasame el teléfono de Gustavo", "gasté 4500 pesos en el super". Una nota de voz se manda tal cual a Gemini, sin otro servicio de transcripción. Una foto o un PDF (flyer, ticket, transferencia) también: si es un comprobante personal lo carga como gasto, si es una factura o un cheque de una obra lo manda a SimpleObra y queda en borrador, si es un evento lo agenda y si es un dato lo anota. Solo dice que algo quedó guardado en SimpleObra cuando la API responde ok y el id del registro. Si faltan datos, pregunta únicamente esos. Si hay varias obras, clientes o partidas, muestra la lista y espera cuál elegís.

En el radar, cada aviso trae **Listo**, **Posponer 1h** y **Pasar a mañana**. En un evento, "pasar a mañana" conserva la hora. En una tarea, la mueve a las 09:00.

Si una tarea es diaria, semanal o mensual, al marcarla hecha se crea sola la próxima. La hora se conserva. Si la fecha ya pasó, salta hasta la primera ocurrencia futura.

## Backup y restauración

Los domingos a las 03:00 queda un archivo `backups/jarvis-AAAAMMDD-HHMMSS.db.gz`. Para volver atrás:

```bash
sudo systemctl stop jarvis
cd /opt/jarvis
cp data/jarvis.db data/jarvis.db.roto
gunzip -c backups/jarvis-AAAAMMDD-HHMMSS.db.gz > data/jarvis.db
sudo chown jarvis:jarvis data/jarvis.db
sudo systemctl start jarvis
```

## Problemas frecuentes

**El bot no responde.** `systemctl status jarvis` y `journalctl -u jarvis -n 80`. Lo más común es un `.env` incompleto o dos procesos con el mismo token (Telegram responde 409).

**Google pide reautorizar.** Normal a los 7 días en modo Testing, o si revocaste el permiso. Corré de nuevo `python google_auth.py`.

**"Access blocked" al autorizar.** El Gmail no está en usuarios de prueba, o no habilitaste las tres APIs, o el cliente OAuth no es de escritorio.

**El briefing no llega.** Mirá si `/silencio` está activo (`/estado` lo dice). Si Gemini está limitado, igual tiene que llegar el resumen armado sin el modelo. Si Calendar falla, el texto del briefing incluye el error y las tareas locales siguen apareciendo.

**La base dice "locked".** No copies `jarvis.db` con el servicio corriendo sin pasar por el backup del domingo o por `sqlite3 .backup`. El modo WAL permite leer y escribir a la vez, pero una copia cruda a mano puede quedar a medias.

## Seguridad

- `.env`, `credentials.json` y `token.json` están en `.gitignore`. Permisos `600`.
- Solo responde al `ALLOWED_TELEGRAM_USER_ID`.
- Gmail es lectura. Las herramientas no tienen "enviar correo".
- Los logs registran el tipo de mensaje y el nombre de la herramienta, no el token ni la clave de Gemini.
- Las bajas destructivas quedan detrás de un botón. Un mensaje de texto que diga "sí, borralo" vuelve a pedir el botón: la confirmación es el tap, no la frase.
