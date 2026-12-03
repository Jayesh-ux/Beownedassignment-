#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
pkill -f "uvicorn app.main:app" 2>/dev/null || true
sleep 1
# Start in background (adjust as needed)
nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 > /tmp/beowned_uvicorn.log 2>&1 &
echo "Started uvicorn (pid $!). Logs: /tmp/beowned_uvicorn.log"
sleep 2
curl -sS http://127.0.0.1:8000/health || true
echo
