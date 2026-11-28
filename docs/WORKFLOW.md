# Workflow Architecture

## Statuses
- `collecting_details` - active onboarding intake.
- `awaiting_fee_consent` - strict consent gate; only explicit YES advances.
- `duplicate_review` - near-duplicate detected; admin review required.
- `pending_human_review` - 100% complete (80% core + 20% legal docs), awaiting HITL.
- `approved` - admin approved.
- `rejected` - admin rejected.
- `needs_info` - admin requested more info.

## 9-Stage Flow
1. Property Type & Location
2. Core Specs (Batch A)
3. Core Specs (Batch B)
4. Utilities, Parking & Description
5. Amenities
6. Seller Intent
7. Pricing & Fee Consent
8. Included Furnishings (auto-skip if Unfurnished)
9. Media & Legal Docs (5 legal docs = 20%)

## Key Gates
- **PROP-ID** minted after Stage 1 complete.
- **Owner flag**: `is_owner == false` => `NON_OWNER_POA_VERIFICATION`.
- **Consent gate**: at Stage 7, enter `AWAITING_FEE_CONSENT`; only explicit YES sets `fee_consent`+`tc_consent` with timestamp+channel.
- **Duplicate gate**: score >= 55 => match recorded; draft flagged for review.
- **HITL gate**: 100% completion => `pending_human_review`; no auto-publish.

## Event/Audit Types
`draft_created`, `message_inbound`, `slots_extracted`, `fee_consent_response`, `duplicate_review_flagged`, `duplicate_action`, `human_review_decision`, `message_outbound`, `document_uploaded`, LLM fallback/error events.

## Retry/Error Strategy
- LLM: agent_bridge timeout 8s -> deterministic fallback.
- Channel adapters: mock-safe when creds missing; real send wrapped by adapter; failures should be audit logged and retryable.
- Webhooks: accept payload, normalize, process idempotently by event id where available.
