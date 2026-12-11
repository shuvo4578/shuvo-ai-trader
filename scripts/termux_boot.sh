#!/data/data/com.termux/files/usr/bin/bash
# AI Trader boot script — installed by scripts/setup_service.sh
set -euo pipefail

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
fi

if command -v sv-enable >/dev/null 2>&1; then
  sv-enable ai-trader || true
  sv up ai-trader || true
fi
