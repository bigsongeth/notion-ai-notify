#!/bin/bash
# Remove the notion-ai-notify launchd agent. Logs and config are left in place.
set -euo pipefail

LABEL="com.notion-ai-notify"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ -f "$PLIST" ]]; then
  launchctl unload -w "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Agent removed."
else
  echo "No agent installed at $PLIST"
fi

pkill -f notion_ai_notify.py 2>/dev/null || true
echo "Done. Logs and config.json were left untouched."
