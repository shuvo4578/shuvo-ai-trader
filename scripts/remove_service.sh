#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

PREFIX_DIR="${PREFIX:-/data/data/com.termux/files/usr}"
SERVICE_DEST="$PREFIX_DIR/var/service/ai-trader"
BOOT_SCRIPT="$HOME/.termux/boot/ai-trader.sh"

if command -v sv >/dev/null 2>&1; then
  sv down ai-trader || true
fi
if command -v sv-disable >/dev/null 2>&1; then
  sv-disable ai-trader || true
fi

rm -rf "$SERVICE_DEST"
rm -f "$BOOT_SCRIPT"

if command -v termux-wake-unlock >/dev/null 2>&1; then
  termux-wake-unlock || true
fi

echo "AI Trader service and boot script removed."
