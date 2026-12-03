#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

SESSION_ID="${1:-${OPENCODE_SESSION_ID:-}}"
if [ -z "$SESSION_ID" ]; then
  if [ -f "$ROOT_DIR/.run/opencode_session_id" ]; then
    SESSION_ID="$(cat "$ROOT_DIR/.run/opencode_session_id")"
  fi
fi

if [ -z "$SESSION_ID" ]; then
  echo "ERROR: No session ID provided." >&2
  echo "Usage: OPENCODE_SESSION_ID=<ses_...> bash scripts/lock_agent_bridge_session.sh" >&2
  echo "   or: bash scripts/lock_agent_bridge_session.sh <ses_...>" >&2
  exit 1
fi

mkdir -p "$ROOT_DIR/.run/logs" "$ROOT_DIR/.run/pids"
printf '%s\n' "$SESSION_ID" > "$ROOT_DIR/.run/opencode_session_id"

# Update .env OPENCODE_SESSION_ID (create or replace)
if [ -f "$ROOT_DIR/.env" ]; then
  if grep -q '^OPENCODE_SESSION_ID=' "$ROOT_DIR/.env"; then
    sed -i "s/^OPENCODE_SESSION_ID=.*/OPENCODE_SESSION_ID=${SESSION_ID}/" "$ROOT_DIR/.env"
  else
    printf '\nOPENCODE_SESSION_ID=%s\n' "$SESSION_ID" >> "$ROOT_DIR/.env"
  fi
else
  printf 'OPENCODE_SESSION_ID=%s\n' "$SESSION_ID" > "$ROOT_DIR/.env"
fi

# Restart agent bridge watcher
OLD_PID="$(cat "$ROOT_DIR/.run/pids/agent_bridge.pid" 2>/dev/null || true)"
if [ -n "$OLD_PID" ]; then
  kill "$OLD_PID" 2>/dev/null || true
  sleep 1
fi

# shellcheck disable=SC1091
source "$ROOT_DIR/.venv/bin/activate" 2>/dev/null || true
nohup env OPENCODE_SESSION_ID="$SESSION_ID" "$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/scripts/watch_agent_jobs.py" >> "$ROOT_DIR/.run/logs/agent_bridge.log" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$ROOT_DIR/.run/pids/agent_bridge.pid"
sleep 1

echo "Locked agent bridge to session: $SESSION_ID"
echo "Watcher PID: $NEW_PID"
if ps -p "$NEW_PID" >/dev/null 2>&1; then
  echo "Watcher status: running"
else
  echo "Watcher status: not running (check $ROOT_DIR/.run/logs/agent_bridge.log)" >&2
  exit 1
fi
echo "Session file: $ROOT_DIR/.run/opencode_session_id"
echo "Log: $ROOT_DIR/.run/logs/agent_bridge.log"
