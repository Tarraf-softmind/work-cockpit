#!/bin/sh
# Install Work Cockpit as a login agent on this Mac: it starts when you log in and restarts if it stops.
# Safe to run again (after editing config.json, moving the folder, or upgrading Python).
set -eu

DIR=$(cd "$(dirname "$0")" && pwd)
LABEL=local.work-cockpit
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/work-cockpit.log"
PY=${PYTHON:-$(command -v python3 || true)}

[ -n "$PY" ] || { echo "python3 not found. Install it with: brew install python"; exit 1; }
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9 or newer is needed ($PY is older)."; exit 1; }

if [ ! -f "$DIR/config.json" ]; then
  cp "$DIR/config.example.json" "$DIR/config.json"
  echo "Created config.json from the example."
  echo "Open it, fill in your repos, Jira site and Gmail labels, then run ./install.sh again."
  exit 1
fi

for tool in git gh; do
  command -v "$tool" >/dev/null || echo "warning: '$tool' not found. The code panel needs it (brew install $tool)."
done

"$PY" "$DIR/work_cockpit.py" --check

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/work_cockpit.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>$PATH</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
EOF
plutil -lint "$PLIST" >/dev/null

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

# wait for it to answer on port 80 (or the 8765 fallback)
URL=""
i=0
while [ $i -lt 40 ] && [ -z "$URL" ]; do
  for u in http://cockpit.localhost http://cockpit.localhost:8765; do
    if curl -s -o /dev/null "$u/api/config" 2>/dev/null; then URL=$u; break; fi
  done
  i=$((i + 1)); sleep 0.5
done

REAL=$("$PY" -c 'import os, sys; print(os.path.realpath(sys.executable))')
if [ -z "$URL" ] || curl -s "$URL/api/calendar" | grep -q "macOS blocked"; then
  echo
  echo "One more step: macOS must let Python read your Calendar, Mail and Desktop."
  echo "  System Settings > Privacy & Security > Full Disk Access > + , press Cmd+Shift+G and paste:"
  echo "  $REAL"
  echo "  Make sure its switch is ON, then run: launchctl kickstart -k gui/$(id -u)/$LABEL"
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" 2>/dev/null || true
  [ -n "$URL" ] || { echo "(The server is not answering yet. Log: $LOG)"; exit 1; }
fi

echo
echo "Work Cockpit is running at $URL"
echo "It starts by itself every time you log in. Log: $LOG"
open "$URL"
