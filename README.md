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

## Architecture / workflow / schema
- Architecture: `ARCHITECTURE.md`
- Workflow: `docs/WORKFLOW.md`
- DB schema: `docs/DB_SCHEMA.md`
- API docs: `docs/API.md` and live FastAPI docs at `/docs` (Swagger UI) when server is running.

## Key API endpoints
- `POST /api/chat` - seller chat pipeline
- `POST /webhooks/waakg` | `/webhooks/textbee` | `/webhooks/email` | `/webhooks/bolna`
- `POST /api/bolna/dial` - Bolna dial trigger (mock-safe)
- `GET /api/llm/pending`, `POST /api/llm/respond/{job_id}` - agent bridge
- `GET /api/admin/leads`, `GET /api/admin/leads/{draft_id}`
- `POST /api/admin/duplicates/{match_id}/action`
- `POST /api/admin/leads/{draft_id}/decision`
- `POST /upload/{token}` - magic upload link

## Known limitations
- The bot LLM brain depends on `scripts/watch_agent_jobs.py` (agent bridge worker). For channel tests that need LLM replies, start it in foreground (or a managed process) alongside the app; if it is not running, jobs may timeout/fallback.
- Demo was run on Termux + Cloudflare quick tunnel; the live public URL is temporary and may not always be up.
- Prototype scope: WhatsApp via WA-AKG, SMS via TextBee, Email via IMAP/SMTP polling, Voice via Bolna/webhook; production migration path is documented in `ARCHITECTURE.md`.

## Scope (current assignment)

**In scope now**
- Seller onboarding bots across channels: **Web chat bot, WhatsApp (WA-AKG), SMS (TextBee), Email (IMAP/SMTP webhook/poller), Bolna/Ananya voice webhook**.
- Bots gather maximum possible property information from whichever channel the user chooses, run extraction/validation/duplicate checks, track completion %, missing fields, and push to a **Beowned-style draft card + existing manual completion flow**.
- Cross-channel same-seller draft reuse, duplicate/same-info detection, secure draft/resume links (token-scoped), and manual upload/edit/review handoff.

**Out of scope for now (future development)**
- End-to-end bot completion inside chat/call/email (collecting uploads, verifying docs/video, completing missing fields, and making listing live entirely through bots).
- 5-minute secured upload/completion links gated by production Beowned login/OTP.
- Full production identity/auth, RBAC, audit/compliance hardening.

**Production/commercial path (future)**
- **WhatsApp**: migrate WA-AKG prototype to **Meta WhatsApp Business Platform / Cloud API** (approved templates, opt-in, quality/rate governance).
- **SMS**: migrate TextBee to **Twilio** or approved SMS provider with **TRAI DLT** compliance.
- **Email**: migrate IMAP/SMTP app-password prototype to commercial/licensed email service (SES/SendGrid/Postmark or equivalent) with SPF/DKIM/DMARC and consent controls.
- **Voice**: Bolna/browser voice to compliant telephony/CPaaS.
- **Media/files**: move local uploads to **AWS S3 (or equivalent) with secured bucket policies and signed URL** upload/download for images, video, and legal docs.
- **Data/LLM/ops**: managed Postgres, enterprise LLM gateway, DPDP controls, observability, RBAC/SSO.

See `ARCHITECTURE.md` for the full prototype vs enterprise matrix.
