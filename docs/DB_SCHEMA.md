# DB Schema (SQLite Prototype)

## listing_drafts
Primary seller onboarding draft/lead.
- `id` TEXT PK (`draft_*`)
- `prop_id` TEXT UNIQUE NULL (`PROP-000123`, minted after Stage 1)
- `seller_id` TEXT indexed (phone/email/session)
- `channel` TEXT (web/whatsapp/sms/email/bolna/voice)
- `property_type` TEXT NULL
- `stage` TEXT (one of 9 stages)
- `sub_state` TEXT NULL (`AWAITING_FEE_CONSENT`)
- `status` TEXT (`collecting_details|awaiting_fee_consent|duplicate_review|pending_human_review|approved|rejected|needs_info`)
- `completion_pct` REAL (0-100, deterministic 80/20)
- `data` JSON (extracted/validated fields)
- `admin_flags` JSON (e.g. `NON_OWNER_POA_VERIFICATION`)
- `validation_errors` JSON
- `fee_consent`, `tc_consent` BOOL
- `fee_consent_at`, `tc_consent_at` DATETIME
- `fee_consent_channel`, `tc_consent_channel` TEXT
- `duplicate_status` TEXT (`clear|review|confirmed|merged|ignored`)
- `human_review_status` TEXT (`pending|approved|rejected|needs_info`)
- timestamps

## conversation_messages
- `id` PK, `draft_id` FK
- `channel`, `direction` (inbound/outbound/system), `sender`
- `text`, `payload` JSON, `extracted_slots` JSON
- `created_at`

## audit_logs
- `id` PK, `draft_id` FK NULL
- `event_type` (message_inbound, slots_extracted, fee_consent_response, duplicate_review_flagged, human_review_decision, document_uploaded, etc.)
- `channel`, `status` (ok/error/retry/pending)
- `detail` JSON, `created_at`

## property_catalog
Mock/existing property inventory for duplicate detection.
- `id` PK, `prop_id` unique
- seller/contact/location/unit fields
- `property_type`, `bhk`, `carpet_area`, `price`
- `status`, `raw` JSON, `created_at`

## duplicate_matches
- `id` PK, `draft_id` FK
- `matched_prop_id`, `score`, `reasons` JSON
- `status` (`pending|confirmed|merged|ignored|superseded`)
- `created_at`

## document_records
- `id` PK, `draft_id` FK
- `doc_type`, `file_name`, `content_type`, `size_bytes`, `storage_path`
- `status` (uploaded/verified/rejected)
- `created_at`

## llm_jobs
Agent bridge / LLM request queue.
- `id` PK, `draft_id` NULL
- `provider` (`agent_bridge|env_api|deterministic_fallback`)
- `status` (`pending|completed|failed|fallback`)
- `request` JSON, `response` JSON, `error`
- timestamps
