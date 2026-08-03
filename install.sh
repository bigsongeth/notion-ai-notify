#!/bin/bash
# Install notion-ai-notify as a launchd user agent (starts at login).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="com.notion-ai-notify"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PYTHON="/usr/bin/python3"

if [[ "$(uname)" != "Darwin" ]]; then
  echo "This tool is macOS-only (it uses nettop and the macOS notification centre)." >&2
  exit 1
fi

if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3 || true)"
  [[ -n "$PYTHON" ]] || { echo "python3 not found." >&2; exit 1; }
fi
echo "Using python: $PYTHON"

mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"

if launchctl list | grep -q "$LABEL"; then
  echo "Existing agent found, unloading first."
  launchctl unload -w "$PLIST" 2>/dev/null || true
fi

cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>$DIR/notion_ai_notify.py</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>StandardOutPath</key>
    <string>$DIR/logs/stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$DIR/logs/stderr.log</string>
    <key>WorkingDirectory</key>
    <string>$DIR</string>
    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
PLISTEOF

launchctl load -w "$PLIST"
sleep 3

if launchctl list | grep -q "$LABEL"; then
  echo "Installed and running."
  echo
  sed -n '1,12p' "$DIR/logs/watcher.log" 2>/dev/null | tail -4
  echo
  echo "Logs:   tail -f $DIR/logs/watcher.log"
  echo "Status: cat $DIR/logs/state.json"
  echo
  echo "If you never see notifications, check System Settings > Notifications"
  echo "and allow them for 'terminal-notifier' (or 'Script Editor' if you do"
  echo "not have terminal-notifier installed)."
else
  echo "Agent failed to start. See $DIR/logs/stderr.log" >&2
  exit 1
fi
