#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

SESSION_ID="${1:-${OPENCODE_SESSION_ID:-}}"
WATCH="${WATCH:-1}"

if [ -z "$SESSION_ID" ]; then
  if [ -f "$ROOT_DIR/.run/opencode_session_id" ]; then
    SESSION_ID="$(cat "$ROOT_DIR/.run/opencode_session_id")"
  fi
fi

if [ -z "$SESSION_ID" ]; then
  echo "ERROR: No session ID. Pass it as arg or set OPENCODE_SESSION_ID." >&2
  exit 1
fi

echo "== Locking current OpenCode session as LLM brain =="
bash "$ROOT_DIR/scripts/lock_agent_bridge_session.sh" "$SESSION_ID"

echo ""
echo "== Starting all Beowned/WA-AKG services =="
# run_all.sh is idempotent-ish; it starts missing services
OPENCODE_SESSION_ID="$SESSION_ID" bash "$ROOT_DIR/run_all.sh"

echo ""
echo "== Ensuring agent bridge uses locked session =="
bash "$ROOT_DIR/scripts/lock_agent_bridge_session.sh" "$SESSION_ID"

echo ""
echo "== Service status =="
curl -s -o /dev/null -w "Beowned: %{http_code}\n" http://127.0.0.1:8000/api/health || true
curl -s -o /dev/null -w "WA-AKG:  %{http_code}\n" http://127.0.0.1:3000/ || true
echo "AgentBridge watcher: $(cat "$ROOT_DIR/.run/pids/agent_bridge.pid" 2>/dev/null || echo none)"
echo "Session: $SESSION_ID"
echo "Agent bridge log: $ROOT_DIR/.run/logs/agent_bridge.log"

echo ""
echo "== Ready. Send WhatsApp test message to Jatin (919930999935) =="
echo "Tip: reset Jatin draft before test if needed."

if [ "$WATCH" = "1" ]; then
  echo ""
  echo "== Watching incoming messages/jobs/replies (Ctrl+C to stop) =="
  tail -n 20 -f \
    "$ROOT_DIR/.run/logs/agent_bridge.log" \
    "$ROOT_DIR/.run/logs/beowned.log" \
    "$ROOT_DIR/.run/logs/watcher.log"
fi
