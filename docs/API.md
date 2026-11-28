# API Documentation (Prototype)

Base URL: `http://127.0.0.1:8000`
Interactive docs: `/docs` (FastAPI Swagger)

## Health
### `GET /api/health`
Returns app/env/llm provider.

## Seller / Pipeline
### `POST /api/chat`
Main seller chat endpoint. Normalizes message, runs extraction/state/duplicate pipeline.
```json
{
  "sender_id": "web-demo-seller",
  "channel": "web",
  "text": "2BHK in Pune...",
  "draft_id": "optional",
  "prop_id": "optional",
  "metadata": {}
}
```
Response: `{ ok, reply, draft, extraction, duplicate_matches }`

## Channel Webhooks
All webhooks normalize payload into `IncomingEvent` and run same pipeline.
- `POST /webhooks/waakg` - WA-AKG payload
- `POST /webhooks/textbee` - textbee.dev payload
- `POST /webhooks/email` - email payload
- `POST /webhooks/bolna` - Bolna call/transcript payload (`phone_number`, `transcript`, `call_id`)

## Voice/Bolna
### `POST /api/bolna/dial`
Mock-safe dial trigger. Uses `BOLNA_API_KEY` + `BOLNA_AGENT_ID` if configured.
```json
{"to":"+911234567890","draft_id":"draft_..."}
```

## Agent Bridge (LLM)
### `GET /api/llm/pending`
Returns oldest pending agent_bridge job or `job:null`.

### `POST /api/llm/respond/{job_id}`
```json
{
  "extracted_slots": {"city":"Pune"},
  "assistant_reply": "Got it. What is the society name?"
}
```
Only `llm_writable=True` fields should be returned; state layer rejects non-writable/unknown fields.

## Admin
### `GET /api/admin/leads`
List latest leads.

### `GET /api/admin/leads/{draft_id}`
Detail: draft, messages, audit logs, duplicate matches, documents.

### `POST /api/admin/duplicates/{match_id}/action`
```json
{"action":"confirm|merge|ignore"}
```

### `POST /api/admin/leads/{draft_id}/decision`
```json
{"decision":"approve|reject|needs_info","note":"optional"}
```

## Magic Upload
### `POST /upload/{token}`
Multipart form upload: `file`, `doc_type`.
Token is signed, expiring, and scoped to `prop_id`. For legal doc types, document path is written into draft data and progress recalculated.
