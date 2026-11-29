# Beowned Seller Onboarding AI — Architecture (Prototype)

## 1. Goal
Build a working prototype for an AI-powered property seller onboarding system: conversational intake, structured extraction, duplicate detection, staged workflow automation, admin HITL review, and demo-safe channel integrations.

This document is the source of truth for boundaries, data flow, and prototype-vs-enterprise decisions.

## 2. Runtime / Environment
- **Prototype runtime**: Termux Debian (proot) on Android, aarch64, Python 3.13.
- **App shape**: single FastAPI app + SQLite + static `index.html` (Tailwind CDN + vanilla JS).
- **Zero/low-cost demo**: local SQLite, deterministic fallback, mock-safe adapters, agent_bridge LLM mode.

## 3. Repository Layout
```text
beowned-seller-agent/
├── ARCHITECTURE.md
├── README.md
├── TODO.md
├── .env.example
├── requirements.txt
├── pytest.ini
├── app/
│   ├── main.py                 # FastAPI app, APIs, webhooks, static serving
│   ├── config.py               # env settings
│   ├── db.py                   # SQLite models/init
│   ├── schema.py               # 9-stage schema, field specs, normalizers
│   ├── state.py                # deterministic state machine/validators
│   ├── llm.py                  # agent_bridge/env_api/deterministic_fallback extraction
│   ├── auth.py                 # signed expiring magic upload tokens
│   ├── workflow.py             # audit/retry helpers
│   ├── discovery.py            # deterministic+fuzzy duplicate detection
│   ├── adapters/
│   │   ├── base.py             # IncomingEvent/OutgoingResponse/ChannelAdapter
│   │   ├── web.py
│   │   ├── whatsapp.py         # WA-AKG (mock-safe)
│   │   ├── sms.py              # textbee.dev (mock-safe)
│   │   ├── email.py            # IMAP/SMTP adapter (mock-safe)
│   │   ├── bolna.py            # Bolna call webhook/dial (mock-safe)
│   │   └── pipecat_gsm_adapter.py # Browser WS/WebRTC placeholder + Termux dial hook/sim
│   └── static/index.html       # Seller + Voice/Simulator + Admin Dashboard
├── scripts/seed_mock_data.py
├── tests/
└── docs/
```

## 4. Responsibility Matrix (Code vs LLM)

| Responsibility | Owner | Rule |
|---|---|---|
| Stage/field definitions | `schema.py` | 9 stages, field specs, enums, branching, `llm_writable`. |
| Relative date/price normalization | `schema.py` (code) | Python/dateutil/regex; LLM never computes dates/prices. |
| Cross-field validation | `state.py` (code) | `carpet_area <= built_up_area`, `floor_number <= total_floors`, tax inclusion required. |
| Fee/T&C consent | `state.py` (code) | `fee_consent`/`tc_consent` are `llm_writable=False`. Only explicit YES in `AWAITING_FEE_CONSENT` advances. Audit timestamp+channel. |
| Owner/POA flag | `state.py` (code) | If `is_owner == false`, add `NON_OWNER_POA_VERIFICATION`. |
| Progress % | `state.py` (code) | Deterministic 80% core required fields + 20% 5 legal docs. 100% => `pending_human_review`. |
| Stage 8 skip | `state.py` (code) | Auto-skip Included Furnishings if `furnishing == "Unfurnished"`. |
| Slot extraction | `llm.py` | LLM extracts only `llm_writable=True` fields. Agent bridge default; deterministic fallback on timeout/error. |
| Conversational phrasing | `llm.py` / templates | Assistant reply may be LLM-drafted; missing-field prompts can be deterministic. |
| Channel formatting | adapters | Unified `IncomingEvent`/`OutgoingResponse`; channel-specific send/receive. |
| Duplicate detection | `discovery.py` (code) | Deterministic+fuzzy scoring; near-duplicates go to admin review (Confirm/Merge/Ignore). |
| Final approval | Admin HITL | No auto-publish. Admin approves/rejects/needs info. |

## 5. 9-Stage State Machine

1. **Property Type & Location** - property type, city, locality, society, pincode, unit, owner flag. Mints `PROP-*` after completion.
2. **Core Specs (Batch A)** - BHK/bath/balconies for residential; carpet/built-up/floor/total; commercial unit/office fields.
3. **Core Specs (Batch B)** - furnishing, facing/age/availability; workstations for commercial.
4. **Utilities, Parking & Description** - parking, power backup, water/gas (res), optional description.
5. **Amenities** - residential/commercial enum sets.
6. **Seller Intent** - sell/rent/lease, timeline, negotiable, optional commercial additional info.
7. **Pricing & Fee Consent** - expected price, maintenance, tax inclusion, strict fee+T&C consent lock.
8. **Included Furnishings** - conditional; auto-skip if Unfurnished.
9. **Media & Legal Docs** - photos/video optional; 5 legal docs required for remaining 20%: index_2, agreement_for_sale, possession_letter, share_certificate, society_noc.

## 6. End-to-End Pipeline
1. **Ingest**: Web/API/webhook receives payload; adapter normalizes to `IncomingEvent`.
2. **Draft lookup/create**: by draft/prop/sender context in SQLite.
3. **Consent intercept**: if `AWAITING_FEE_CONSENT`, bypass LLM extraction; accept only explicit YES.
4. **Extract**: `llm.py` uses `agent_bridge` (default, 8s timeout) or `env_api`; falls back to deterministic extractor.
5. **Normalize/validate**: schema normalizers + state validators + cross-field checks; reject invalid/unknown/non-writable fields.
6. **Advance**: compute progress, mint PROP-ID, set stage/status, consent gate, duplicate review gate.
7. **Duplicate detection**: score against property catalog; persist matches; set `duplicate_review` if needed.
8. **Persist/respond**: save draft/messages/audit, return channel response; admin dashboard sees updates.

## 7. Duplicate Detection
- **Inputs**: society, unit, pincode, property type, BHK, carpet area, price.
- **Method**: deterministic equality/thresholds + fuzzy string similarity (`difflib.SequenceMatcher` fallback).
- **Output**: score, band, reasons, matched `prop_id`.
- **HITL**: Admin actions `Confirm | Merge | Ignore`. No silent auto-merge.

## 8. Error Handling / Retry / Audit
- Every inbound/outbound/extraction/validation/consent/duplicate/HITL action writes `AuditLog`.
- LLM has timeout + deterministic fallback. Channel sends are mock-safe when creds missing.
- Webhook handlers should be idempotent by event/call/message id (prototype baseline included in payload/event_id capture; production should enforce unique constraints).
- Admin can approve/reject/needs_info and review duplicates.

## 9. Channel & Voice Strategy
- **Web**: primary demo chat UI.
- **WA-AKG**: REST/webhook adapter, mock-safe if not configured.
- **Textbee.dev**: Android SMS gateway adapter, mock-safe if not configured.
- **IMAP/SMTP**: email adapter, mock-safe if not configured.
- **Bolna AI**: phone-call webhook/transcript ingestion + dial trigger endpoint; Bolna handles live Hinglish call, FastAPI remains brain.
- **Voice**: browser WebSocket/WebRTC simulator placeholder in UI; `pipecat_gsm_adapter.py` provides optional Termux dial hook and simulator interface.
- **Android limit**: non-rooted Android blocks direct VOICE_UPLINK injection/clean VOICE_DOWNLINK capture for cellular calls. Production path uses compliant telephony provider (Exotel/Twilio/CPaaS + Pipecat serializer).

## 10. Prototype vs Production Compliance Matrix

| Area | Prototype (this demo) | Enterprise/compliant target | Compliance driver |
|---|---|---|---|
| WhatsApp | WA-AKG/self-hosted webhook, allowlist, mock-safe | Meta Cloud API / approved BSP | WhatsApp Business policy, template/opt-in governance |
| SMS | textbee.dev Android gateway, allowlist | Twilio/approved SMS provider | TRAI DLT, sender identity, template/audit controls |
| Email | IMAP/SMTP with app password, mock-safe | Dedicated SMTP/transactional email (SES/SendGrid/Postmark/Twilio SendGrid) | SPF/DKIM/DMARC, deliverability, consent/unsubscribe |
| Voice/Phone | Bolna webhook + browser WS/RTC sim + Termux hook note | Twilio Voice/Exotel/CPaaS + Pipecat `ExotelFrameSerializer` or equivalent | Call consent/recording, DPDP, secure media handling |
| LLM | OpenCode-configured/env API/agent_bridge + deterministic fallback | Enterprise LLM gateway | PII redaction, evals, guardrails, observability, cost controls |
| Data store | Local SQLite | Managed Postgres + backups + encryption | DPDP retention/deletion, access control, reliability |
| Uploads | Local runtime storage + signed magic link | Object storage + AV scan + signed CDN URLs | Data security, malware protection |
| Admin access | Demo dashboard, no production auth hardening | RBAC/SSO/MFA/audit trails | Least privilege, compliance audits |
| Observability | AuditLog table + logs | Centralized logs/metrics/traces/alerts | Incident response, SLA, forensics |

## 11. Regulatory/Compliance Roadmap
- **DPDP**: explicit consent capture, purpose limitation, retention/deletion policies, PII minimization/encryption, access controls.
- **TRAI DLT (SMS India)**: registered headers/templates, consent trails, opt-out handling.
- **WhatsApp Business**: approved templates, opt-in, quality/rate monitoring.
- **Voice**: caller consent, recording disclosures, secure storage, lawful processing.
- **Security**: secrets manager, RBAC, audit exports, vulnerability management, backup/restore.

## 12. Future / Phase 2 Roadmap
- **Bot-assisted end-to-end submission (proposal):** once core draft handoff is live, expand the chatbot and voice agent to full end-to-end bot-assisted submission. This includes time-boxed 5-minute verified upload links, guided field completion, and automated OCR/vision document verification with human-review fallback for low-confidence or sensitive checks.
