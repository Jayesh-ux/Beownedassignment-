# beowned Seller Onboarding AI - TODO

## Block 1 - Scaffold & Core Engine
- [x] Repo scaffold, venv, deps, .env.example, pytest config
- [x] Config/settings module
- [x] DB models + SQLite init (drafts, messages, audit, duplicates, docs, llm jobs)
- [x] 9-stage schema (fields, enums, normalizers, llm_writable, branching)
- [x] State machine (validators, PROP-ID, Stage 8 skip, consent lock, 80/20 progress, owner flag)
- [x] Auth (signed expiring prop_id-scoped magic upload tokens)
- [x] Workflow/audit/retry primitives
- [x] ChannelAdapter base + adapter stubs
- [x] FastAPI skeleton + static index.html scaffold
- [x] Pytest: schema/state/auth passing

## Block 2 - Dedup, LLM & Pipeline
- [x] discovery.py deterministic+fuzzy duplicate scoring + seed mock data
- [x] llm.py agent_bridge + env_api + deterministic_fallback
- [x] Chat/webhook pipeline, idempotency baseline, audit logging
- [x] Adapters: Web, WA-AKG, Textbee, IMAP/SMTP, Bolna, browser voice/WS + pipecat_gsm_adapter
- [x] Pytest: discovery/flows passing

## Block 3 - Admin Dashboard & HITL
- [x] Admin APIs: leads, detail, duplicates action, approve/reject/needs_info
- [x] Static Admin tab UI: leads, flags, detail/audit, duplicate review, HITL controls
- [x] Seller UI: chat, progress, extracted fields, voice simulator, Bolna dial button
- [x] Magic upload endpoint (`POST /upload/{token}`)

## Block 4 - Docs, Compliance & Demo
- [x] ARCHITECTURE.md + prototype->enterprise compliance matrix
- [x] README 3-min demo checklist
- [x] docs/DB_SCHEMA.md, API.md, WORKFLOW.md
- [x] Seed script and pytest passing
- [ ] Record short demo video (manual)
- [ ] Push to GitHub / package submission (manual)
