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
- [ ] discovery.py deterministic+fuzzy duplicate scoring + seed mock data
- [ ] llm.py agent_bridge + env_api + deterministic_fallback
- [ ] Chat/webhook pipeline, idempotency, retries
- [ ] Adapters: Web, WA-AKG, Textbee, IMAP/SMTP, Bolna, browser voice/WS + pipecat_gsm_adapter
- [ ] Pytest: discovery/flows passing

## Block 3 - Admin Dashboard & HITL
- [ ] Admin APIs: leads, timeline, duplicates, approve/reject/retry
- [ ] Static Admin tab UI: leads, flags, duplicate review, audit, HITL controls
- [ ] Seller UI: chat, progress, extracted fields, voice simulator, Bolna dial button, upload flow
- [ ] Magic upload endpoint/UI flow

## Block 4 - Docs, Compliance & Demo
- [ ] ARCHITECTURE.md final + prototype->enterprise compliance matrix
- [ ] README 3-min demo checklist
- [ ] docs/DB_SCHEMA.md, API.md, WORKFLOW.md
- [ ] Seed script and final smoke demo
- [ ] Full pytest passing
