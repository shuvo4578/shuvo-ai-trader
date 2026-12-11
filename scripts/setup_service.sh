#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX_DIR="${PREFIX:-/data/data/com.termux/files/usr}"
SERVICE_DEST="$PREFIX_DIR/var/service/ai-trader"
BOOT_DIR="$HOME/.termux/boot"

chmod +x "$PROJECT_DIR/start.sh"
chmod +x "$PROJECT_DIR/service/ai-trader/run"
chmod +x "$PROJECT_DIR/service/ai-trader/log/run"
chmod +x "$PROJECT_DIR/scripts/termux_boot.sh"

mkdir -p "$PREFIX_DIR/var/service"

# Refuse to clobber anything that is not our own symlink.
if [ -L "$SERVICE_DEST" ]; then
  CURRENT_TARGET="$(readlink "$SERVICE_DEST")"
  if [ "$CURRENT_TARGET" != "$PROJECT_DIR/service/ai-trader" ]; then
    echo "ERROR: $SERVICE_DEST already points to '$CURRENT_TARGET'."
    echo "Remove it manually if you really want to replace that service."
    exit 1
  fi
  rm -f "$SERVICE_DEST"
elif [ -e "$SERVICE_DEST" ]; then
  echo "ERROR: $SERVICE_DEST already exists and is not a symlink. Refusing to delete it."
  exit 1
fi

ln -s "$PROJECT_DIR/service/ai-trader" "$SERVICE_DEST"

mkdir -p "$BOOT_DIR"
if [ -e "$BOOT_DIR/ai-trader.sh" ] && ! grep -q "AI Trader boot script" "$BOOT_DIR/ai-trader.sh" 2>/dev/null; then
  echo "WARNING: $BOOT_DIR/ai-trader.sh exists and was not created by this project; leaving it untouched."
else
  cp "$PROJECT_DIR/scripts/termux_boot.sh" "$BOOT_DIR/ai-trader.sh"
  chmod +x "$BOOT_DIR/ai-trader.sh"
fi

if command -v sv-enable >/dev/null 2>&1; then
  sv-enable ai-trader
  sv up ai-trader || true
  echo "Service 'ai-trader' installed and enabled."
else
  echo "Note: 'termux-services' (sv-enable) not found. Install with: pkg install termux-services"
  echo "Service symlink and Termux:Boot script have been prepared."
fi
