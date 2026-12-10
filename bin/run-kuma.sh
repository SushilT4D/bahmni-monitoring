#!/bin/bash
# Start Uptime Kuma natively on macOS (launchd: org.bahmni.monitoring.kuma). SQLite data in runtime/data.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"

val() { grep -E "^$1=" "$DIR/config.env" 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }

export DATA_DIR="$DIR/runtime/data/"
export UPTIME_KUMA_HOST="$(val KUMA_HOST)"; UPTIME_KUMA_HOST="${UPTIME_KUMA_HOST:-127.0.0.1}"
export UPTIME_KUMA_PORT="$(val KUMA_PORT)"; UPTIME_KUMA_PORT="${UPTIME_KUMA_PORT:-3001}"
# Kuma serves https itself when it has a certificate (the clinic's, set by install.sh).
if [[ -n "$(val KUMA_TLS_CERT)" ]]; then
  export UPTIME_KUMA_SSL_CERT="$(val KUMA_TLS_CERT)" UPTIME_KUMA_SSL_KEY="$(val KUMA_TLS_KEY)"
fi
NODE_BIN="$(val NODE_BIN)"; NODE_BIN="${NODE_BIN:-/opt/homebrew/opt/node@22/bin/node}"

mkdir -p "$DATA_DIR"
[[ -f "$DATA_DIR/db-config.json" ]] || echo '{ "type": "sqlite" }' > "$DATA_DIR/db-config.json"

cd "$DIR/runtime/uptime-kuma"
exec "$NODE_BIN" server/server.js
