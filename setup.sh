#!/usr/bin/env bash
# Crea el entorno virtual e instala Jarvis en un paso.
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "No encuentro python3. En Ubuntu: sudo apt install python3 python3-venv python3-pip"
  exit 1
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 12):
    raise SystemExit(
        f"Necesitás Python 3.12 o superior. Este sistema tiene {sys.version.split()[0]}."
    )
print(f"Python {sys.version.split()[0]} ok")
PY

python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "Creé .env a partir de .env.example. Completalo antes de arrancar."
fi

mkdir -p data backups logs
chmod 700 data backups logs || true

echo
echo "Listo."
echo "Activá el entorno con: source .venv/bin/activate"
echo "Después completá .env, poné credentials.json y corré: python google_auth.py"
