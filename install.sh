#!/bin/bash
# Install or update bahmni-monitoring on this Mac. Safe to re-run (e.g. after git pull).
#
#  1. Node.js (Homebrew) and Uptime Kuma at the version pinned in versions.env, under runtime/
#  2. config.env with generated admin password and push secret (kept if it already exists)
#  3. LaunchAgents: Kuma (always on), checks (every minute)
#  4. Kuma admin user, settings, monitors and the status page
#  5. A "Clinic System Status" shortcut on the Desktop
#
# Runs as the logged-in clinic user; no sudo needed. Needs internet only when Kuma is installed or upgraded.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
# shellcheck source=versions.env
source "$DIR/versions.env"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

say() { printf '\n==> %s\n' "$*"; }
val() { grep -E "^$1=" "$DIR/config.env" | tail -1 | cut -d= -f2-; }
setval() {  # setval KEY VALUE  (replace the line in config.env)
  local tmp; tmp="$(mktemp)"
  awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k{$0=k"="v; done=1} {print} END{if(!done) print k"="v}' \
    "$DIR/config.env" > "$tmp" && cat "$tmp" > "$DIR/config.env" && rm -f "$tmp"
}

[[ "$(uname)" == "Darwin" ]] || { echo "macOS only"; exit 1; }
[[ $EUID -ne 0 ]] || { echo "Run as the clinic user, not root."; exit 1; }

# ---------------------------------------------------------------- config ----
if [[ ! -f config.env ]]; then
  say "Creating config.env"
  cp config.env.example config.env
fi
chmod 600 config.env
[[ -n "$(val KUMA_ADMIN_PASSWORD)" ]] || setval KUMA_ADMIN_PASSWORD "$(openssl rand -base64 30 | tr -d '/+=\n' | cut -c1-24)"
[[ -n "$(val KUMA_PUSH_SECRET)" ]]    || setval KUMA_PUSH_SECRET "$(openssl rand -hex 32)"
# The clinic installer (task 095) passes its clinic folder.
[[ -z "${BAHMNI_CLINIC_DIR:-}" ]] || setval CLINIC_DIR "$BAHMNI_CLINIC_DIR"
CLINIC_DIR="$(val CLINIC_DIR)"; CLINIC_DIR="${CLINIC_DIR:-$HOME/bahmni-local/clinic}"
# On a clinic Mac, Kuma serves https with the clinic's certificate on the clinic network: https://<LAN_NAME>:<port>.
if [[ -n "${BAHMNI_CLINIC_DIR:-}" && -f "$CLINIC_DIR/certs/cert.pem" && -f "$CLINIC_DIR/certs/key.pem" ]]; then
  setval KUMA_HOST 0.0.0.0
  setval KUMA_TLS_CERT "$CLINIC_DIR/certs/cert.pem"
  setval KUMA_TLS_KEY "$CLINIC_DIR/certs/key.pem"
  setval KUMA_TLS_CA "$CLINIC_DIR/certs/clinic-ca.pem"
fi
[[ -f "$CLINIC_DIR/.env" ]] || echo "WARNING: $CLINIC_DIR/.env not found - database checks will fail. Set CLINIC_DIR in config.env."

# ------------------------------------------------------------------ node ----
NODE_BIN="$(val NODE_BIN)"; NODE_BIN="${NODE_BIN:-/opt/homebrew/opt/$NODE_FORMULA/bin/node}"
if [[ ! -x "$NODE_BIN" ]]; then
  say "Installing $NODE_FORMULA"
  brew install "$NODE_FORMULA"
fi
NPM="$(dirname "$NODE_BIN")/npm"
export PATH="$(dirname "$NODE_BIN"):$PATH"

# ------------------------------------------------------------ uptime kuma ----
KUMA_DIR="$DIR/runtime/uptime-kuma"
have=""
[[ -f "$KUMA_DIR/package.json" ]] && have="$("$NODE_BIN" -p "require('$KUMA_DIR/package.json').version")"
if [[ "$have" != "$KUMA_VERSION" || ! -f "$KUMA_DIR/dist/index.html" ]]; then
  say "Installing Uptime Kuma $KUMA_VERSION (was: ${have:-none})"
  rm -rf "$KUMA_DIR.new"
  git -c advice.detachedHead=false clone -q --depth 1 -b "$KUMA_VERSION" https://github.com/louislam/uptime-kuma.git "$KUMA_DIR.new"
  (cd "$KUMA_DIR.new" && "$NPM" ci --omit dev --no-audit --no-fund && "$NPM" run download-dist)
  rm -rf "$KUMA_DIR.old"; [[ -d "$KUMA_DIR" ]] && mv "$KUMA_DIR" "$KUMA_DIR.old"
  mv "$KUMA_DIR.new" "$KUMA_DIR"
  rm -rf "$KUMA_DIR.old"
else
  say "Uptime Kuma $KUMA_VERSION already installed"
fi
mkdir -p runtime/data runtime/state runtime/logs
say "Patching Uptime Kuma (status page refreshes its banner by itself)"
"$NODE_BIN" "$DIR/bin/patch-kuma.mjs" "$KUMA_DIR" || echo "WARNING: patch did not apply; the banner will need a manual page reload to update."
chmod +x bin/bahmni-check bin/bahmni-heal bin/run-kuma.sh bin/kuma-provision.mjs bin/patch-kuma.mjs

# ------------------------------------------------------------ launchd ----
AGENTS="$HOME/Library/LaunchAgents"
mkdir -p "$AGENTS"
render() {  # render NAME PROGRAM SCHEDULE_XML
  local label="org.bahmni.monitoring.$1"
  python3 - "$DIR/launchd/agent.plist.template" "$AGENTS/$label.plist" "$label" "$2" "$3" "$DIR" "$1" <<'PY'
import sys
src, dst, label, program, schedule, project, name = sys.argv[1:]
text = open(src).read()
for k, v in (("__LABEL__", label), ("__PROGRAM__", program), ("__SCHEDULE__", schedule),
             ("__PROJECT_DIR__", project), ("__NAME__", name)):
    text = text.replace(k, v)
open(dst, "w").write(text)
PY
  # bootout returns before the agent is gone; loading it again too soon fails with "5: Input/output error".
  launchctl bootout "gui/$UID/$label" 2>/dev/null || true
  for _ in $(seq 1 20); do launchctl print "gui/$UID/$label" >/dev/null 2>&1 || break; sleep 0.5; done
  local n
  for n in 1 2 3 4 5; do
    launchctl bootstrap "gui/$UID" "$AGENTS/$label.plist" 2>/dev/null && break
    [[ $n -lt 5 ]] || { echo "could not load $label"; return 1; }
    sleep 2
  done
  echo "   loaded $label"
}
say "Installing LaunchAgents"
render kuma   "$DIR/bin/run-kuma.sh"   $'\t<key>KeepAlive</key>\n\t<true/>'
# Backups belong to the clinic (bahmni-local: scripts/backup-databases.sh, LaunchDaemon com.bahmni.backup).
launchctl bootout "gui/$UID/org.bahmni.monitoring.backup" 2>/dev/null || true
rm -f "$AGENTS/org.bahmni.monitoring.backup.plist"

# ------------------------------------------------------------ provision ----
KUMA_LOCAL_HOST="$(val KUMA_HOST)"; case "$KUMA_LOCAL_HOST" in ""|0.0.0.0|::) KUMA_LOCAL_HOST=127.0.0.1 ;; esac
CURL_CA=()
if [[ -n "$(val KUMA_TLS_CERT)" ]]; then
  SCHEME=https; [[ -z "$(val KUMA_TLS_CA)" ]] || CURL_CA=(--cacert "$(val KUMA_TLS_CA)")
else
  SCHEME=http
fi
URL="$SCHEME://$KUMA_LOCAL_HOST:$(val KUMA_PORT)"
say "Waiting for Uptime Kuma at $URL"
for _ in $(seq 1 90); do
  curl -sf ${CURL_CA[@]+"${CURL_CA[@]}"} -o /dev/null "$URL/api/entry-page" && break
  sleep 2
done
curl -sf ${CURL_CA[@]+"${CURL_CA[@]}"} -o /dev/null "$URL/api/entry-page" || { echo "Kuma did not start; see runtime/logs/kuma.err.log"; exit 1; }
say "Configuring Uptime Kuma"
"$NODE_BIN" "$DIR/bin/kuma-provision.mjs"

# Start the checker only after its monitors exist.
render check "$DIR/bin/bahmni-check" $'\t<key>StartInterval</key>\n\t<integer>60</integer>'

# --------------------------------------------------------------- shortcut ----
STATUS_URL="$SCHEME://$([[ $SCHEME == https ]] && echo localhost || echo 127.0.0.1):$(val KUMA_PORT)/status/$(val KUMA_STATUS_SLUG)"
cat > "$HOME/Desktop/Clinic System Status.webloc" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>URL</key><string>$STATUS_URL</string></dict></plist>
EOF

say "Done"
echo "   Status page:  $STATUS_URL   (shortcut on the Desktop)"
[[ $SCHEME == http || "$(val KUMA_HOST)" != 0.0.0.0 ]] || echo "   On the clinic network: https://$(grep -E '^LAN_NAME=' "$CLINIC_DIR/.env" | tail -1 | cut -d= -f2- || true):$(val KUMA_PORT)/status/$(val KUMA_STATUS_SLUG)"
echo "   Admin UI:     $URL/dashboard   user '$(val KUMA_ADMIN_USER)', password in $DIR/config.env"
echo "   Run checks by hand:  $DIR/bin/bahmni-check --print"
