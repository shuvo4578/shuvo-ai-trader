#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

VENV_DIR="$PROJECT_DIR/venv"
PYTHON_BIN="$VENV_DIR/bin/python"

if [ ! -x "$PYTHON_BIN" ]; then
  echo "[AI Trader] Creating virtual environment with --system-site-packages..."
  python3 -m venv --system-site-packages "$VENV_DIR"
fi

if ! "$PYTHON_BIN" -c "import requests, dotenv" >/dev/null 2>&1; then
  echo "[AI Trader] Installing pure-Python dependencies..."
  "$VENV_DIR/bin/pip" install --no-cache-dir -r "$PROJECT_DIR/requirements.txt"
fi

# pandas/numpy are Termux system packages; never compile them inside this venv.
if ! "$PYTHON_BIN" -c "import pandas, numpy" >/dev/null 2>&1; then
  echo "[AI Trader] ERROR: pandas/numpy are not importable."
  echo "  Install them as Termux system packages, then re-run:"
  echo "    pkg install python-numpy python-pandas"
  exit 1
fi

mkdir -p "$PROJECT_DIR/data" "$PROJECT_DIR/logs"

echo "[AI Trader] Starting server..."
exec "$PYTHON_BIN" -m app.main
