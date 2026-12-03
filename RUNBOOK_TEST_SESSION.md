# Test session runbook (Beowned + WA-AKG) — repeatable

Goal: start everything and run a WhatsApp E2E test without re-explaining steps each time.

## 0) Preconditions (current known-good state)
- Beowned: `/root/beowned-assignment` (uvicorn on `:8000`)
- WA-AKG: `/root/WA-AKG` (Next/API on `:3000`)
- **Active WA-AKG session (as of last setup):** `677d59ad-bd57-43c1-b15c-28ea05685b94` (name seen: Beownedwpbot, CONNECTED). If this changes, update steps below and set webhook for the new session.
- Allowed test numbers (Beowned `.env`): currently only `919930999935` (Jatin). Edit `ALLOWED_TEST_NUMBERS` if you change testers.

## 1) Start services
```bash
cd /root/beowned-assignment
bash run_all.sh start
```
Verify:
```bash
curl -s http://127.0.0.1:8000/api/health/channels
```
Expect: WA-AKG connected, agent_bridge live. If WA-AKG not connected, start session:
```bash
cd /root/beowned-assignment
KEY=$(grep -E '^WAAKG_API_KEY=' .env | head -1 | cut -d= -f2-)
curl -s -X POST "http://127.0.0.1:3000/api/sessions/677d59ad-bd57-43c1-b15c-28ea05685b94/start" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json"
```

## 2) Ensure WA-AKG webhook points to Beowned (required for inbound → Beowned)
Webhook must POST `message.received` to: `http://127.0.0.1:8000/webhooks/waakg`

If not set, add via WA-AKG DB (example, adjust internal session id if needed) or via WA-AKG UI/API. To find internal session id for the string id:
```bash
mysql -h127.0.0.1 -P3306 -uwaakg -pwaakg123 waakg -e "SELECT id, sessionId, name, status FROM Session WHERE sessionId='677d59ad-bd57-43c1-b15c-28ea05685b94';"
```
Then insert a webhook row (see prior setup) or configure in UI.

## 3) Reset Jatin flow + send greeting (example: 919930999935)
```bash
cd /root/beowned-assignment
curl -s -X POST http://127.0.0.1:8000/api/flow/restart -H 'Content-Type: application/json' \
  -d '{"sender_id":"919930999935@s.whatsapp.net","channel":"whatsapp","also_numbers":["919930999935","919930999935@s.whatsapp.net","+919930999935"]}'
curl -s -X POST http://127.0.0.1:8000/api/whatsapp/start -H 'Content-Type: application/json' \
  -d '{"to":"919930999935"}'
```

## 4) Watch inbound (foreground, 5 min) — logs to file
Use the script `/tmp/watch_jatin_newsession_5min.py` if it exists, or create it (polls WA-AKG MySQL for `919930999935`/`9930999935`). Run:
```bash
cd /root/beowned-assignment
nohup python3 /tmp/watch_jatin_newsession_5min.py > /tmp/watch_jatin_newsession_5min.log 2>&1 &
echo "PID:$!"
sleep 2
cat /tmp/watch_jatin_newsession_5min.log
```
Then ask tester to reply; watch log for `NEW:` lines. Watcher ends after ~5 minutes.

## 5) If inbound not captured
- Check `waakg.log`: `/root/beowned-assignment/.run/logs/waakg.log` for decrypt/Bad MAC/No session errors.
- Confirm WA-AKG session is CONNECTED in UI `http://127.0.0.1:3000/` and linked phone is online.
- Confirm messages appear on the **linked phone** (WhatsApp) — if they do but not in DB, restart session via API and re-test; if not on phone, sender/chat issue.

## Notes
- Agent bridge uses `OPENCODE_MODEL=opencode/iceman-free` (set in `scripts/watch_agent_jobs.py` default). Restart agent_bridge if needed.
- Do not use OmniRoute path; it is broken in this env.
