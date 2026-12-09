#!/bin/bash
# Stop and remove the bahmni-monitoring LaunchAgents. Keeps runtime/ (Kuma + its history) and backups
# unless --purge is given (backups in BACKUP_DIR are never deleted by this script).
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
for name in check backup kuma; do
  label="org.bahmni.monitoring.$name"
  launchctl bootout "gui/$UID/$label" 2>/dev/null && echo "stopped $label"
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
rm -f "$HOME/Desktop/Clinic System Status.webloc"
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf "$DIR/runtime"
  echo "removed $DIR/runtime"
fi
