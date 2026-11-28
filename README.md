# Beowned Seller Onboarding AI (Prototype)

Working prototype for the beowned.com coding assignment: AI-powered property seller onboarding with LLM extraction, 9-stage deterministic state machine, duplicate detection, channel adapters, and admin HITL dashboard.

## What this demonstrates
- LLM-powered conversational seller interaction (`agent_bridge` default + deterministic fallback).
- Structured property extraction into a 9-stage Beowned schema.
- Property discovery/duplicate detection with admin Confirm/Merge/Ignore.
- Automated onboarding workflow with stage/status progression and consent gate.
- Admin dashboard for leads, flags, duplicates, audit, HITL decisions.
- Error handling, retries/fallback, audit logs, and human approval.

## Stack (Termux/ARM64 friendly)
- FastAPI + SQLite (`aiosqlite`/SQLAlchemy)
- Static frontend: `app/static/index.html` (Tailwind CDN + vanilla JS)
- Tests: `pytest`, `pytest-asyncio`, `httpx`

## Quick start
```bash
cd /root/beowned-assignment
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python scripts/seed_mock_data.py
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```
Open: `http://127.0.0.1:8000`

## Environment
See `.env.example`. Key defaults:
- `LLM_PROVIDER=agent_bridge`
- `LLM_BRIDGE_TIMEOUT_SECONDS=8` (auto deterministic fallback on timeout)
- `DEMO_MODE=true`
- `ALLOWED_TEST_NUMBERS=+911234567890`
- Bolna: `BOLNA_API_KEY`, `BOLNA_AGENT_ID`, `BOLNA_WEBHOOK_SECRET`, `BOLNA_BASE_URL`

## Agent Bridge mode (current OpenCode session as LLM brain)
When `LLM_PROVIDER=agent_bridge`, chat extraction creates pending LLM jobs.
- List pending: `GET /api/llm/pending`
- Respond: `POST /api/llm/respond/{job_id}` with JSON:
```json
{
  "extracted_slots": {"property_type":"Apartment/Flat","city":"Pune"},
  "assistant_reply": "Thanks! What's the locality and society name?"
}
```
If no response within 8s, deterministic fallback extracts basic slots and the UI continues.

## 3-minute demo checklist
1. **Start app**: seed DB, run uvicorn, open UI. Confirm `/api/health` shows `agent_bridge`.
2. **Seller chat (Web)**: enter "I want to sell my 2BHK Apartment/Flat in Pune Baner ABC Heights 411045 unit A-101 I am owner". Show extracted fields, stage, progress, PROP-ID.
3. **State machine guardrails**: provide carpet 1200, built-up 1000 (validation error), then correct. Show Unfurnished path skipping Stage 8. Show consent lock: app asks for explicit YES to `₹17,900 + ₹27,900 + T&C`; non-YES does not advance.
4. **Channel adapters**: click Simulate WA-AKG/Textbee/Email; post Bolna webhook transcript (`/webhooks/bolna`) or use Dial via Bolna button. Show all events in same pipeline/admin.
5. **Duplicate detection**: seed creates PROP-000001 near-duplicate; enter similar society/unit/pincode. Show draft flagged `duplicate_review` and admin Confirm/Merge/Ignore.
6. **HITL/Admin**: open Admin tab, refresh leads, inspect audit/timeline, mark approve/reject/needs_info. Show pending human review gate at 100%.
7. **Docs**: show `ARCHITECTURE.md`, `docs/DB_SCHEMA.md`, `docs/API.md`, `docs/WORKFLOW.md`, compliance matrix.

## Tests
```bash
. .venv/bin/activate
pytest
```

## Key API endpoints
- `POST /api/chat` - seller chat pipeline
- `POST /webhooks/waakg` | `/webhooks/textbee` | `/webhooks/email` | `/webhooks/bolna`
- `POST /api/bolna/dial` - Bolna dial trigger (mock-safe)
- `GET /api/llm/pending`, `POST /api/llm/respond/{job_id}` - agent bridge
- `GET /api/admin/leads`, `GET /api/admin/leads/{draft_id}`
- `POST /api/admin/duplicates/{match_id}/action`
- `POST /api/admin/leads/{draft_id}/decision`
- `POST /upload/{token}` - magic upload link

## Prototype vs Enterprise roadmap
See `ARCHITECTURE.md` for the full matrix: WA-AKG -> Meta Cloud API, Textbee -> Twilio/approved SMS+TRAI DLT, IMAP/SMTP -> dedicated SMTP, Bolna/browser voice -> compliant telephony/CPaaS, local SQLite -> managed Postgres, demo LLM -> enterprise LLM gateway, DPDP controls.
