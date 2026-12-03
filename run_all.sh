#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="$ROOT_DIR/.run/logs"
PID_DIR="$ROOT_DIR/.run/pids"
mkdir -p "$LOG_DIR" "$PID_DIR"

BEOWNED_PORT="${BEOWNED_PORT:-8000}"
BEOWNED_HOST="${BEOWNED_HOST:-0.0.0.0}"
WAAKG_DIR="${WAAKG_DIR:-/root/WA-AKG}"
WAAKG_PORT="${WAAKG_PORT:-3000}"
MARIADB_PORT="${MARIADB_PORT:-3306}"
NODE_BIN="${NODE_BIN:-/root/.nvm/versions/node/v24.22.2/bin/node}"
CLOUDFLARED_BIN="${CLOUDFLARED_BIN:-$(command -v cloudflared || echo /usr/local/bin/cloudflared)}"
CLOUDFLARED_LOG="$LOG_DIR/cloudflared.log"
WATCHER_LOG="$LOG_DIR/watcher.log"
AGENT_BRIDGE_LOG="$LOG_DIR/agent_bridge.log"

info() { printf '\033[1;34m[INFO]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[OK]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[ERR]\033[0m %s\n' "$*" >&2; }

is_listening() {
  local port="$1"
  (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null || true) | grep -q ":${port} "
}

wait_http() {
  local url="$1" name="$2" tries="${3:-40}" delay="${4:-2}"
  local i code
  for i in $(seq 1 "$tries"); do
    code="$(curl -s -o /dev/null -w '%{http_code}' "$url" || true)"
    if [ "$code" != "000" ] && [ -n "$code" ]; then
      ok "$name is responding ($code) at $url"
      return 0
    fi
    sleep "$delay"
  done
  warn "$name did not respond at $url after $((tries*delay))s (check logs)"
  return 1
}

start_mariadb() {
  if mysqladmin ping --socket=/run/mysqld/mysqld.sock -uroot --silent >/dev/null 2>&1 || mysqladmin ping -h127.0.0.1 -P"$MARIADB_PORT" -uroot --silent >/dev/null 2>&1; then
    ok "MariaDB already running"
    return 0
  fi
  if ! command -v mariadbd >/dev/null 2>&1 && ! command -v mysqld >/dev/null 2>&1; then
    warn "MariaDB/MySQL not installed; skipping (Beowned uses SQLite, WA-AKG needs MySQL)"
    return 0
  fi
  info "Starting MariaDB..."
  mkdir -p /run/mysqld /var/run/mysqld
  chown -R mysql:mysql /var/lib/mysql /run/mysqld /var/run/mysqld 2>/dev/null || true
  local MDBIN
  MDBIN="$(command -v mariadbd || command -v mysqld)"
  nohup "$MDBIN" --user=mysql --datadir=/var/lib/mysql --socket=/run/mysqld/mysqld.sock \
    --pid-file=/run/mysqld/mysqld.pid --bind-address=127.0.0.1 --port="$MARIADB_PORT" \
    > "$LOG_DIR/mariadb.log" 2>&1 &
  echo $! > "$PID_DIR/mariadb.pid"
  for i in $(seq 1 30); do
    if mysqladmin ping --socket=/run/mysqld/mysqld.sock -uroot --silent >/dev/null 2>&1; then
      ok "MariaDB started"
      return 0
    fi
    sleep 1
  done
  warn "MariaDB did not become ready; see $LOG_DIR/mariadb.log"
}

start_waakg() {
  if [ ! -d "$WAAKG_DIR" ]; then
    warn "WA-AKG dir not found at $WAAKG_DIR; skipping"
    return 0
  fi
  if curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${WAAKG_PORT}/" | grep -qv '^000$'; then
    ok "WA-AKG already responding on :$WAAKG_PORT"
    return 0
  fi
  if [ ! -x "$NODE_BIN" ]; then
    if command -v node >/dev/null 2>&1; then NODE_BIN="$(command -v node)"; else warn "Node not found; skipping WA-AKG"; return 0; fi
  fi
  info "Starting WA-AKG on :$WAAKG_PORT..."
  # ensure local webhook validation is enabled for local dev
  if [ -f "$WAAKG_DIR/.env" ] && ! grep -q '^WEBHOOK_ALLOW_LOCAL=' "$WAAKG_DIR/.env"; then
    printf '\nWEBHOOK_ALLOW_LOCAL=true\n' >> "$WAAKG_DIR/.env"
  fi
  (
    cd "$WAAKG_DIR"
    WEBHOOK_ALLOW_LOCAL="${WEBHOOK_ALLOW_LOCAL:-true}" \
    nohup "$NODE_BIN" --require "$WAAKG_DIR/node_modules/tsx/dist/preflight.cjs" \
      --import "file://$WAAKG_DIR/node_modules/tsx/dist/loader.mjs" \
      src/server/index.ts > "$LOG_DIR/waakg.log" 2>&1 &
    echo $! > "$PID_DIR/waakg.pid"
  )
  wait_http "http://127.0.0.1:${WAAKG_PORT}/" "WA-AKG" 60 2 || true
}

setup_beowned() {
  info "Setting up Beowned app..."
  cd "$ROOT_DIR"
  if [ ! -d .venv ]; then
    python3 -m venv .venv
  fi
  # shellcheck disable=SC1091
  . .venv/bin/activate
  pip install -q -r requirements.txt
  if [ ! -f .env ]; then
    cp .env.example .env
    ok "Created .env from .env.example"
  fi
  # Ensure DB has schema/seed
  python - <<'PY'
import asyncio
from app.db import init_db, SessionLocal, PropertyCatalog
from sqlalchemy import select
async def main():
    await init_db()
    async with SessionLocal() as db:
        res = await db.execute(select(PropertyCatalog).limit(1))
        if not res.scalar_one_or_none():
            import scripts.seed_mock_data  # noqa
PY
  # seed only if catalog empty
  python - <<'PY'
import asyncio
from app.db import init_db, SessionLocal, PropertyCatalog
from sqlalchemy import select
async def main():
    await init_db()
    async with SessionLocal() as db:
        res = await db.execute(select(PropertyCatalog).limit(1))
        if not res.scalar_one_or_none():
            print('SEED')
        else:
            print('OK')
asyncio.run(main())
PY
  local seed_status
  seed_status="$(python - <<'PY'
import asyncio
from app.db import init_db, SessionLocal, PropertyCatalog
from sqlalchemy import select
async def main():
    await init_db()
    async with SessionLocal() as db:
        res = await db.execute(select(PropertyCatalog).limit(1))
        print('SEED' if not res.scalar_one_or_none() else 'OK')
asyncio.run(main())
PY
)"
  if [ "$seed_status" = "SEED" ]; then
    info "Seeding mock data..."
    python scripts/seed_mock_data.py || warn "Seed failed (may already be seeded)"
  fi
  ok "Beowned setup complete"
}

start_beowned() {
  if curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${BEOWNED_PORT}/api/health" | grep -qv '^000$'; then
    ok "Beowned already responding on :$BEOWNED_PORT"
    return 0
  fi
  info "Starting Beowned (FastAPI/uvicorn) on :$BEOWNED_PORT..."
  cd "$ROOT_DIR"
  # shellcheck disable=SC1091
  . .venv/bin/activate
  nohup .venv/bin/uvicorn app.main:app --host "$BEOWNED_HOST" --port "$BEOWNED_PORT" \
    > "$LOG_DIR/beowned.log" 2>&1 &
  echo $! > "$PID_DIR/beowned.pid"
  wait_http "http://127.0.0.1:${BEOWNED_PORT}/api/health" "Beowned" 40 2 || true
}

tunnel_url() {
  grep -ho "https://[-a-z0-9]*\.trycloudflare.com" "$CLOUDFLARED_LOG" /tmp/cloudflared-beowned.log 2>/dev/null | head -1 || true
}

start_cloudflared() {
  if [ ! -x "$CLOUDFLARED_BIN" ] && ! command -v "$CLOUDFLARED_BIN" >/dev/null 2>&1; then
    warn "cloudflared not found; skipping tunnel (install cloudflared for Bolna public webhook)"
    return 0
  fi
  local existing
  existing="$(tunnel_url)"
  if [ -n "$existing" ] && pgrep -af "cloudflared tunnel --url http://127.0.0.1:${BEOWNED_PORT}" >/dev/null 2>&1; then
    ok "Cloudflared tunnel already running: $existing"
    return 0
  fi
  info "Starting Cloudflared quick tunnel -> http://127.0.0.1:${BEOWNED_PORT}..."
  : > "$CLOUDFLARED_LOG"
  nohup "$CLOUDFLARED_BIN" tunnel --url "http://127.0.0.1:${BEOWNED_PORT}" --no-autoupdate > "$CLOUDFLARED_LOG" 2>&1 &
  echo $! > "$PID_DIR/cloudflared.pid"
  local url=""
  for i in $(seq 1 30); do
    sleep 1
    url="$(tunnel_url)"
    if [ -n "$url" ]; then
      ok "Cloudflared tunnel: $url"
      echo "$url" > "$PID_DIR/cloudflared.url"
      return 0
    fi
  done
  warn "Cloudflared tunnel URL not found yet; see $CLOUDFLARED_LOG"
}

start_watcher() {
  if pgrep -af "scripts/watch_test_start.py" >/dev/null 2>&1; then
    ok "Test watcher already running"
    return 0
  fi
  if [ ! -f "$ROOT_DIR/scripts/watch_test_start.py" ]; then
    warn "Watcher script not found; skipping"
    return 0
  fi
  info "Starting inbound test watcher..."
  cd "$ROOT_DIR"
  # shellcheck disable=SC1091
  . .venv/bin/activate
  nohup .venv/bin/python scripts/watch_test_start.py > "$WATCHER_LOG" 2>&1 &
  echo $! > "$PID_DIR/watcher.pid"
  ok "Watcher started (log: $WATCHER_LOG)"
}

start_agent_bridge_worker() {
  if pgrep -af "scripts/watch_agent_jobs.py" >/dev/null 2>&1; then
    ok "Agent bridge worker already running"
    return 0
  fi
  if [ ! -f "$ROOT_DIR/scripts/watch_agent_jobs.py" ]; then
    warn "Agent bridge worker script not found; skipping"
    return 0
  fi
  info "Starting OpenCode agent bridge worker..."
  cd "$ROOT_DIR"
  # shellcheck disable=SC1091
  . .venv/bin/activate
  if [ -z "${OPENCODE_SESSION_ID:-}" ] && [ -f "$ROOT_DIR/.run/opencode_session_id" ]; then
    export OPENCODE_SESSION_ID="$(cat "$ROOT_DIR/.run/opencode_session_id")"
  fi
  nohup env OPENCODE_SESSION_ID="${OPENCODE_SESSION_ID:-}" .venv/bin/python scripts/watch_agent_jobs.py > "$AGENT_BRIDGE_LOG" 2>&1 &
  echo $! > "$PID_DIR/agent_bridge.pid"
  ok "Agent bridge worker started (log: $AGENT_BRIDGE_LOG, session: ${OPENCODE_SESSION_ID:-default})"
}

status() {
  echo "== Service status =="
  local bcode wcode mcode url wstatus abstatus
  bcode="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${BEOWNED_PORT}/api/health" || true)"
  wcode="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${WAAKG_PORT}/" || true)"
  if mysqladmin ping --socket=/run/mysqld/mysqld.sock -uroot --silent >/dev/null 2>&1; then mcode="up"; else mcode="down"; fi
  if pgrep -af "scripts/watch_test_start.py" >/dev/null 2>&1; then wstatus="running"; else wstatus="down"; fi
  if pgrep -af "scripts/watch_agent_jobs.py" >/dev/null 2>&1; then abstatus="running"; else abstatus="down"; fi
  url="$(tunnel_url)"
  echo "MariaDB:      $mcode"
  echo "WA-AKG:       ${wcode} http://127.0.0.1:${WAAKG_PORT}/"
  echo "Beowned:      ${bcode} http://127.0.0.1:${BEOWNED_PORT}/"
  echo "Watcher:      $wstatus ($WATCHER_LOG)"
  echo "AgentBridge:  $abstatus ($AGENT_BRIDGE_LOG)"
  echo "Tunnel:       ${url:-not running}"
  if [ -n "$url" ]; then echo "Bolna hook:   ${url}/webhooks/bolna"; fi
  echo "Logs:         $LOG_DIR"
}

case "${1:-start}" in
  start)
    start_mariadb
    start_waakg
    setup_beowned
    start_beowned
    start_watcher
    start_agent_bridge_worker
    start_cloudflared
    echo
    status
    echo
    ok "All available services started."
    echo "Beowned: http://127.0.0.1:${BEOWNED_PORT}/"
    echo "WA-AKG:  http://127.0.0.1:${WAAKG_PORT}/"
    echo "Watcher: $WATCHER_LOG"
    echo "AgentBridge: $AGENT_BRIDGE_LOG"
    url="$(tunnel_url)"; [ -n "$url" ] && echo "Bolna webhook: ${url}/webhooks/bolna"
    echo "Logs:    $LOG_DIR"
    ;;
  status) status ;;
  *)
    echo "Usage: $0 [start|status]" >&2
    exit 1
    ;;
esac
