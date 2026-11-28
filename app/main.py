from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import IncomingEvent, OutgoingResponse
from app.adapters.bolna import BolnaAdapter
from app.adapters.email import EmailAdapter
from app.adapters.sms import SMSAdapter
from app.adapters.web import WebAdapter
from app.adapters.whatsapp import WhatsAppAdapter
from app.auth import verify_upload_token
from app.config import get_settings
from app.db import AuditLog, ConversationMessage, DocumentRecord, DuplicateMatch, LLMJob, ListingDraft, PropertyCatalog, SessionLocal, get_db, init_db
from app.discovery import find_duplicate_candidates
from app.llm import extract_slots
from app.state import advance_draft, apply_updates, fee_consent_prompt, get_next_missing_fields, handle_fee_consent_message
from app.workflow import log_event

app = FastAPI(title="Beowned Seller Onboarding AI", version="0.1.0")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.on_event("startup")
async def on_startup() -> None:
    await init_db()


@app.get("/", response_class=HTMLResponse)
async def index() -> Any:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    settings = get_settings()
    return {"ok": True, "env": settings.app_env, "llm_provider": settings.llm_provider}


def _draft_to_dict(d: ListingDraft) -> dict[str, Any]:
    return {
        "id": d.id,
        "prop_id": d.prop_id,
        "seller_id": d.seller_id,
        "channel": d.channel,
        "property_type": d.property_type,
        "stage": d.stage,
        "sub_state": d.sub_state,
        "status": d.status,
        "completion_pct": d.completion_pct,
        "data": d.data or {},
        "admin_flags": d.admin_flags or [],
        "validation_errors": d.validation_errors or [],
        "duplicate_status": d.duplicate_status,
        "human_review_status": d.human_review_status,
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }


async def _get_or_create_draft(db: AsyncSession, sender_id: str, channel: str, draft_id: str | None = None, prop_id: str | None = None) -> ListingDraft:
    draft = None
    if draft_id:
        res = await db.execute(select(ListingDraft).where(ListingDraft.id == draft_id))
        draft = res.scalar_one_or_none()
    if not draft and prop_id:
        res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
        draft = res.scalar_one_or_none()
    if not draft:
        res = await db.execute(select(ListingDraft).where(ListingDraft.seller_id == sender_id).order_by(ListingDraft.updated_at.desc()).limit(1))
        draft = res.scalar_one_or_none()
    if not draft:
        draft = ListingDraft(seller_id=sender_id, channel=channel, data={}, admin_flags=[], validation_errors=[])
        db.add(draft)
        await db.flush()
        await log_event(db, draft_id=draft.id, event_type="draft_created", channel=channel, detail={"seller_id": sender_id})
    return draft


async def _run_duplicate_detection(db: AsyncSession, draft: ListingDraft) -> list[dict[str, Any]]:
    data = dict(draft.data or {})
    candidate = {
        "prop_id": draft.prop_id,
        "society": data.get("society"),
        "unit_number": data.get("unit_number"),
        "pincode": data.get("pincode"),
        "property_type": data.get("property_type") or draft.property_type,
        "bhk": data.get("bhk"),
        "carpet_area": data.get("carpet_area"),
        "expected_price": data.get("expected_price"),
    }
    # need minimum info to check
    if not candidate.get("society") and not candidate.get("pincode"):
        return []
    res = await db.execute(select(PropertyCatalog).where(PropertyCatalog.status == "active"))
    catalog = [ {
        "prop_id": p.prop_id, "society": p.society, "unit_number": p.unit_number, "pincode": p.pincode,
        "property_type": p.property_type, "bhk": p.bhk, "carpet_area": p.carpet_area, "price": p.price,
    } for p in res.scalars().all() ]
    matches = find_duplicate_candidates(candidate, catalog, threshold=55.0)
    # persist pending matches (simple: replace pending for draft)
    existing_res = await db.execute(select(DuplicateMatch).where(DuplicateMatch.draft_id == draft.id, DuplicateMatch.status == "pending"))
    for old in existing_res.scalars().all():
        old.status = "superseded"
    for m in matches:
        db.add(DuplicateMatch(draft_id=draft.id, matched_prop_id=str(m.get("matched_prop_id")), score=float(m.get("score", 0)), reasons=m.get("reasons", []), status="pending"))
    if matches:
        draft.duplicate_status = "review"
        await log_event(db, draft_id=draft.id, event_type="duplicate_review_flagged", channel="system", detail={"matches": matches})
    elif draft.duplicate_status == "review":
        # keep review until admin acts; don't auto-clear
        pass
    return matches


async def process_event(db: AsyncSession, event: IncomingEvent) -> dict[str, Any]:
    draft = await _get_or_create_draft(db, event.sender_id, event.channel, prop_id=event.prop_id)
    msg = ConversationMessage(draft_id=draft.id, channel=event.channel, direction="inbound", sender=event.sender_id, text=event.text, payload=event.metadata or {})
    db.add(msg)
    await log_event(db, draft_id=draft.id, event_type="message_inbound", channel=event.channel, detail={"text": event.text, "event_id": event.event_id})

    draft_dict = {
        "id": draft.id, "prop_id": draft.prop_id, "property_type": draft.property_type,
        "stage": draft.stage, "sub_state": draft.sub_state, "status": draft.status,
        "completion_pct": draft.completion_pct, "data": dict(draft.data or {}),
        "admin_flags": list(draft.admin_flags or []), "validation_errors": [],
        "fee_consent": draft.fee_consent, "tc_consent": draft.tc_consent,
        "duplicate_status": draft.duplicate_status,
    }

    assistant_reply = ""
    extraction: dict[str, Any] = {"extracted_slots": {}, "fallback_used": False, "provider": "none"}

    if draft_dict.get("sub_state") == "AWAITING_FEE_CONSENT":
        draft_dict = handle_fee_consent_message(draft_dict, event.text, event.channel)
        await log_event(db, draft_id=draft.id, event_type="fee_consent_response", channel=event.channel, detail=draft_dict.get("consent_event", {}))
        if draft_dict.get("data", {}).get("fee_consent"):
            assistant_reply = "Thanks for confirming the fees and terms. Let's continue with the remaining onboarding steps."
        else:
            assistant_reply = "I need an explicit YES to proceed with the Platform Fee (₹17,900) and Legal & Documentation Fee (₹27,900) and Terms & Conditions. Please reply YES or NO."
    else:
        extraction = await extract_slots(db, draft_id=draft.id, text=event.text, draft_data=draft_dict["data"], property_type=draft_dict.get("property_type"), db_session_factory=SessionLocal)
        slots = extraction.get("extracted_slots") or {}
        msg.extracted_slots = slots
        if slots:
            draft_dict = apply_updates(draft_dict, slots, source="llm")
            await log_event(db, draft_id=draft.id, event_type="slots_extracted", channel=event.channel, detail={"slots": slots, "provider": extraction.get("provider"), "fallback_used": extraction.get("fallback_used", False)})
        assistant_reply = extraction.get("assistant_reply") or ""

    draft_dict = advance_draft(draft_dict)
    if draft_dict.get("sub_state") == "AWAITING_FEE_CONSENT" and not draft_dict.get("data", {}).get("fee_consent"):
        assistant_reply = fee_consent_prompt()

    # Persist draft before duplicate detection
    _apply_draft_dict(draft, draft_dict)
    matches = await _run_duplicate_detection(db, draft)
    if matches and draft.duplicate_status == "review":
        draft.status = "duplicate_review"

    if not assistant_reply:
        missing = [f["label"] for f in get_next_missing_fields(_draft_to_dict(draft), max_questions=3)]
        if draft.status == "pending_human_review":
            assistant_reply = "All required details and legal docs are complete. Your listing is now pending human review."
        elif draft.status == "duplicate_review":
            assistant_reply = "Thanks. We found potential duplicate listings similar to your property. Our team will review it shortly. " + ("Please also share: " + ", ".join(missing) + "." if missing else "")
        elif missing:
            assistant_reply = "Got it. Please share: " + ", ".join(missing) + "."
        else:
            assistant_reply = "Thanks. I have updated your listing details."

    out_msg = ConversationMessage(draft_id=draft.id, channel=event.channel, direction="outbound", sender="assistant", text=assistant_reply, payload={"extraction": extraction})
    db.add(out_msg)
    await log_event(db, draft_id=draft.id, event_type="message_outbound", channel=event.channel, detail={"text": assistant_reply})
    await db.commit()
    await db.refresh(draft)
    return {"ok": True, "reply": assistant_reply, "draft": _draft_to_dict(draft), "extraction": extraction, "duplicate_matches": matches}


def _apply_draft_dict(draft: ListingDraft, draft_dict: dict[str, Any]) -> None:
    draft.prop_id = draft_dict.get("prop_id")
    draft.property_type = draft_dict.get("property_type") or draft_dict.get("data", {}).get("property_type")
    draft.stage = draft_dict.get("stage", draft.stage)
    draft.sub_state = draft_dict.get("sub_state")
    draft.status = draft_dict.get("status", draft.status)
    draft.completion_pct = float(draft_dict.get("completion_pct", 0.0))
    draft.data = draft_dict.get("data", {})
    draft.admin_flags = draft_dict.get("admin_flags", [])
    draft.validation_errors = draft_dict.get("validation_errors", [])
    draft.fee_consent = bool((draft.data or {}).get("fee_consent"))
    draft.tc_consent = bool((draft.data or {}).get("tc_consent"))
    if draft_dict.get("fee_consent_at"):
        try:
            draft.fee_consent_at = datetime.fromisoformat(str(draft_dict["fee_consent_at"]))
            draft.tc_consent_at = datetime.fromisoformat(str(draft_dict["tc_consent_at"]))
        except Exception:
            pass
    draft.fee_consent_channel = draft_dict.get("fee_consent_channel")
    draft.tc_consent_channel = draft_dict.get("tc_consent_channel")


@app.post("/api/chat")
async def chat(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    event = IncomingEvent(
        sender_id=str(payload.get("sender_id") or "web-anon"),
        channel=str(payload.get("channel") or "web"),
        text=str(payload.get("text") or "").strip(),
        prop_id=payload.get("prop_id"),
        metadata=payload.get("metadata") or {},
        event_id=payload.get("event_id"),
    )
    # if draft_id specified, attach to metadata for lookup helper via prop_id? easier: pass through
    if payload.get("draft_id"):
        res = await db.execute(select(ListingDraft).where(ListingDraft.id == payload["draft_id"]))
        d = res.scalar_one_or_none()
        if d:
            event.sender_id = d.seller_id
            event.prop_id = d.prop_id or event.prop_id
    return await process_event(db, event)


# --- Webhooks / channel adapters ---
@app.post("/webhooks/waakg")
async def webhook_waakg(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    event = await WhatsAppAdapter().receive(payload)
    return await process_event(db, event)


@app.post("/webhooks/textbee")
async def webhook_textbee(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    event = await SMSAdapter().receive(payload)
    return await process_event(db, event)


@app.post("/webhooks/email")
async def webhook_email(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    event = await EmailAdapter().receive(payload)
    return await process_event(db, event)


@app.post("/webhooks/bolna")
async def webhook_bolna(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    event = await BolnaAdapter().receive(payload)
    return await process_event(db, event)


@app.post("/api/bolna/dial")
async def bolna_dial(request: Request) -> dict[str, Any]:
    payload = await request.json()
    adapter = BolnaAdapter()
    to = str(payload.get("to") or "")
    resp = OutgoingResponse(text="Dial request", channel="bolna", to=to, metadata={"draft_id": payload.get("draft_id")})
    result = await adapter.send(resp)
    return {"ok": True, "result": result}


# --- LLM bridge ---
@app.get("/api/llm/pending")
async def llm_pending(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    res = await db.execute(select(LLMJob).where(LLMJob.status == "pending").order_by(LLMJob.created_at.asc()).limit(1))
    job = res.scalar_one_or_none()
    if not job:
        return {"ok": True, "job": None}
    return {"ok": True, "job": {"id": job.id, "draft_id": job.draft_id, "provider": job.provider, "request": job.request, "created_at": job.created_at.isoformat()}}


@app.post("/api/llm/respond/{job_id}")
async def llm_respond(job_id: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    res = await db.execute(select(LLMJob).where(LLMJob.id == job_id))
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="job_not_found")
    job.status = "completed"
    job.response = {"extracted_slots": payload.get("extracted_slots", {}), "assistant_reply": payload.get("assistant_reply", "")}
    await db.commit()
    return {"ok": True, "job_id": job.id, "status": job.status}


# --- Admin ---
@app.get("/api/admin/leads")
async def admin_leads(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    res = await db.execute(select(ListingDraft).order_by(ListingDraft.updated_at.desc()).limit(100))
    rows = res.scalars().all()
    return {"ok": True, "leads": [_draft_to_dict(d) for d in rows]}


@app.get("/api/admin/leads/{draft_id}")
async def admin_lead_detail(draft_id: str, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    res = await db.execute(select(ListingDraft).where(ListingDraft.id == draft_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found")
    msgs = (await db.execute(select(ConversationMessage).where(ConversationMessage.draft_id == draft_id).order_by(ConversationMessage.created_at.asc()))).scalars().all()
    audits = (await db.execute(select(AuditLog).where(AuditLog.draft_id == draft_id).order_by(AuditLog.created_at.desc()).limit(100))).scalars().all()
    dups = (await db.execute(select(DuplicateMatch).where(DuplicateMatch.draft_id == draft_id).order_by(DuplicateMatch.score.desc()))).scalars().all()
    docs = (await db.execute(select(DocumentRecord).where(DocumentRecord.draft_id == draft_id).order_by(DocumentRecord.created_at.desc()))).scalars().all()
    return {
        "ok": True,
        "draft": _draft_to_dict(draft),
        "messages": [{"id": m.id, "channel": m.channel, "direction": m.direction, "text": m.text, "extracted_slots": m.extracted_slots, "created_at": m.created_at.isoformat()} for m in msgs],
        "audit": [{"id": a.id, "event_type": a.event_type, "channel": a.channel, "status": a.status, "detail": a.detail, "created_at": a.created_at.isoformat()} for a in audits],
        "duplicates": [{"id": x.id, "matched_prop_id": x.matched_prop_id, "score": x.score, "reasons": x.reasons, "status": x.status} for x in dups],
        "documents": [{"id": doc.id, "doc_type": doc.doc_type, "file_name": doc.file_name, "status": doc.status, "created_at": doc.created_at.isoformat()} for doc in docs],
    }


@app.post("/api/admin/duplicates/{match_id}/action")
async def admin_duplicate_action(match_id: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    action = str(payload.get("action") or "").lower()  # confirm|merge|ignore
    if action not in {"confirm", "merge", "ignore"}:
        raise HTTPException(status_code=400, detail="invalid_action")
    res = await db.execute(select(DuplicateMatch).where(DuplicateMatch.id == match_id))
    match = res.scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="match_not_found")
    match.status = "confirmed" if action == "confirm" else ("merged" if action == "merge" else "ignored")
    draft_res = await db.execute(select(ListingDraft).where(ListingDraft.id == match.draft_id))
    draft = draft_res.scalar_one_or_none()
    if draft:
        if action in {"confirm", "merge"}:
            draft.duplicate_status = "confirmed" if action == "confirm" else "merged"
            draft.status = "duplicate_review"
        else:
            # ignore: if no other pending matches, clear review
            pend = await db.execute(select(DuplicateMatch).where(DuplicateMatch.draft_id == draft.id, DuplicateMatch.status == "pending"))
            if not pend.scalars().first():
                draft.duplicate_status = "ignored"
                draft.status = "pending_human_review" if draft.completion_pct >= 100 else "collecting_details"
        await log_event(db, draft_id=draft.id, event_type="duplicate_action", channel="admin", detail={"match_id": match_id, "action": action, "matched_prop_id": match.matched_prop_id})
    await db.commit()
    return {"ok": True, "match_id": match_id, "status": match.status}


@app.post("/api/admin/leads/{draft_id}/decision")
async def admin_hitl_decision(draft_id: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    decision = str(payload.get("decision") or "").lower()  # approve|reject|needs_info
    if decision not in {"approve", "reject", "needs_info"}:
        raise HTTPException(status_code=400, detail="invalid_decision")
    res = await db.execute(select(ListingDraft).where(ListingDraft.id == draft_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found")
    draft.human_review_status = "approved" if decision == "approve" else ("rejected" if decision == "reject" else "needs_info")
    if decision == "approve":
        draft.status = "approved"
    elif decision == "reject":
        draft.status = "rejected"
    else:
        draft.status = "needs_info"
    await log_event(db, draft_id=draft.id, event_type="human_review_decision", channel="admin", detail={"decision": decision, "note": payload.get("note", "")})
    await db.commit()
    return {"ok": True, "draft": _draft_to_dict(draft)}


# --- Upload magic link endpoint ---
@app.post("/upload/{token}")
async def upload_magic(token: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    try:
        payload = verify_upload_token(token)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    prop_id = payload["prop_id"]
    res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found_for_prop")
    form = await request.form()
    doc_type = str(form.get("doc_type") or "document")
    upload = form.get("file")
    filename = getattr(upload, "filename", "upload.bin") if upload else "upload.bin"
    content = await upload.read() if upload and hasattr(upload, "read") else b""
    size = len(content)
    storage_dir = Path(".runtime/uploads") / prop_id
    storage_dir.mkdir(parents=True, exist_ok=True)
    safe_name = filename.replace("/", "_").replace("\\", "_")
    out_path = storage_dir / safe_name
    out_path.write_bytes(content)
    rec = DocumentRecord(draft_id=draft.id, doc_type=doc_type, file_name=safe_name, content_type=getattr(upload, "content_type", "") or "", size_bytes=size, storage_path=str(out_path), status="uploaded")
    db.add(rec)
    # if legal doc type, mark in data
    if doc_type in (draft.data or {}):
        pass
    data = dict(draft.data or {})
    from app.schema import LEGAL_DOC_TYPES
    if doc_type in LEGAL_DOC_TYPES:
        data[doc_type] = str(out_path)
        draft.data = data
        draft_dict = _draft_to_dict(draft)
        draft_dict = advance_draft(draft_dict)
        _apply_draft_dict(draft, draft_dict)
    await log_event(db, draft_id=draft.id, event_type="document_uploaded", channel="magic_link", detail={"doc_type": doc_type, "file_name": safe_name, "size_bytes": size})
    await db.commit()
    return {"ok": True, "prop_id": prop_id, "doc_type": doc_type, "file_name": safe_name, "size_bytes": size}
