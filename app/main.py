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
from app.auth import build_magic_upload_url, verify_upload_token
from app.config import get_settings
import app.db as dbmod
from app.db import AuditLog, ConversationMessage, DocumentRecord, DuplicateMatch, LLMJob, ListingDraft, PropertyCatalog, SessionLocal, get_db, init_db
from app.discovery import find_duplicate_candidates
from app.llm import extract_slots
from app.state import (
    INTEREST_DECLINE_REPLY,
    INTEREST_PROMPT,
    advance_draft,
    apply_updates,
    build_completion_summary,
    fee_consent_prompt,
    get_missing_items,
    get_next_missing_fields,
    handle_fee_consent_message,
    handle_interest_message,
)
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


def _resume_links(prop_id: str | None) -> dict[str, str | None]:
    if not prop_id:
        return {"draft_url": None, "upload_url": None}
    settings = get_settings()
    upload_url = build_magic_upload_url(prop_id)
    # draft view uses same token for prototype convenience
    token = upload_url.rsplit("/", 1)[-1]
    draft_url = f"{settings.base_url.rstrip('/')}/draft/{prop_id}?token={token}"
    return {"draft_url": draft_url, "upload_url": upload_url}


def _draft_summary_text(draft: dict, channel: str = "whatsapp") -> str:
    summary = build_completion_summary(draft)
    links = _resume_links(draft.get("prop_id"))
    missing = summary["missing_items"]
    missing_labels = [m["label"] for m in missing[:8]]
    missing_txt = ", ".join(missing_labels) if missing_labels else "None"
    if channel == "sms":
        text = f"Beowned listing {draft.get('prop_id') or 'draft'}: {summary['completion_pct']}% complete. Missing: {missing_txt}. Upload/resume: {links['upload_url']}"
        return text[:320]
    lines = [
        f"Beowned Draft Summary ({draft.get('prop_id') or 'Draft pending PROP-ID'})",
        f"Completion Score: {summary['completion_pct']}%",
        f"Stage: {summary['stage']} | Status: {summary['status']}",
        f"Missing items: {missing_txt}",
        f"Draft view: {links['draft_url']}",
        f"5-min secure upload/resume link: {links['upload_url']}",
        "Please complete missing details to move your listing forward.",
    ]
    return "\n".join(lines)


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

    if draft_dict.get("sub_state") == "AWAITING_INTEREST" or draft_dict.get("status") == "awaiting_interest":
        draft_dict = handle_interest_message(draft_dict, event.text, event.channel)
        await log_event(db, draft_id=draft.id, event_type="interest_response", channel=event.channel, detail=draft_dict.get("interest_event", {}))
        if draft_dict.get("status") == "declined":
            assistant_reply = INTEREST_DECLINE_REPLY
        elif draft_dict.get("sub_state") == "AWAITING_INTEREST":
            assistant_reply = INTEREST_PROMPT
        else:
            # accepted - continue to extraction in same turn
            pass

    if draft_dict.get("status") != "declined" and draft_dict.get("sub_state") == "AWAITING_FEE_CONSENT":
        draft_dict = handle_fee_consent_message(draft_dict, event.text, event.channel)
        await log_event(db, draft_id=draft.id, event_type="fee_consent_response", channel=event.channel, detail=draft_dict.get("consent_event", {}))
        if draft_dict.get("data", {}).get("fee_consent"):
            assistant_reply = "Thanks for confirming the fees and terms. Let's continue with the remaining onboarding steps."
        else:
            assistant_reply = "I need an explicit YES to proceed with the Platform Fee (₹17,900) and Legal & Documentation Fee (₹27,900) and Terms & Conditions. Please reply YES or NO."
    elif draft_dict.get("status") != "declined" and draft_dict.get("sub_state") != "AWAITING_INTEREST":
        extraction = await extract_slots(db, draft_id=draft.id, text=event.text, draft_data=draft_dict["data"], property_type=draft_dict.get("property_type"), db_session_factory=dbmod.SessionLocal)
        slots = extraction.get("extracted_slots") or {}
        msg.extracted_slots = slots
        if slots:
            draft_dict = apply_updates(draft_dict, slots, source="llm")
            await log_event(db, draft_id=draft.id, event_type="slots_extracted", channel=event.channel, detail={"slots": slots, "provider": extraction.get("provider"), "fallback_used": extraction.get("fallback_used", False)})
        assistant_reply = extraction.get("assistant_reply") or ""

    if draft_dict.get("status") == "declined":
        draft_dict = advance_draft(draft_dict)
        _apply_draft_dict(draft, draft_dict)
        matches = []
        assistant_reply = INTEREST_DECLINE_REPLY
    else:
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

    draft_dict_out = _draft_to_dict(draft)
    summary = build_completion_summary(draft_dict_out)
    links = _resume_links(draft.prop_id)

    # Channel follow-ups: WhatsApp/SMS get summary + score + resume/upload link
    followups = {}
    try:
        if event.channel in {"whatsapp", "sms"} and draft.prop_id:
            text = _draft_summary_text(draft_dict_out, channel=event.channel)
            adapter = WhatsAppAdapter() if event.channel == "whatsapp" else SMSAdapter()
            followups[event.channel] = await adapter.send(OutgoingResponse(text=text, channel=event.channel, to=event.sender_id))
        # Bolna post-call: trigger WhatsApp/SMS follow-up (respect allowlist)
        if event.channel == "bolna" and draft.prop_id:
            wa_text = _draft_summary_text(draft_dict_out, channel="whatsapp")
            sms_text = _draft_summary_text(draft_dict_out, channel="sms")
            followups["bolna_whatsapp"] = await WhatsAppAdapter().send(OutgoingResponse(text=wa_text, channel="whatsapp", to=event.sender_id))
            followups["bolna_sms"] = await SMSAdapter().send(OutgoingResponse(text=sms_text, channel="sms", to=event.sender_id))
            await log_event(db, draft_id=draft.id, event_type="bolna_post_call_followup", channel="bolna", detail={"to": event.sender_id, "followups": followups})
            await db.commit()
    except Exception as e:  # noqa: BLE001
        followups["error"] = str(e)
        await log_event(db, draft_id=draft.id, event_type="followup_error", channel=event.channel, status="error", detail={"error": str(e)})
        await db.commit()

    return {
        "ok": True,
        "reply": assistant_reply,
        "draft": draft_dict_out,
        "extraction": extraction,
        "duplicate_matches": matches,
        "draft_summary": summary,
        "resume_links": links,
        "followups": followups,
    }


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
def _upload_page_html(token: str, prop_id: str, remaining_seconds: int) -> str:
    remaining_seconds = max(0, int(remaining_seconds))
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Beowned Secure Upload</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-slate-950 text-slate-100 min-h-screen'><div class='max-w-3xl mx-auto p-6'>
  <h1 class='text-2xl font-semibold'>Beowned Secure Upload</h1>
  <p class='text-slate-400 mt-1'>Property: <span class='font-mono'>{prop_id}</span>. Upload property pictures and legal docs. Link expires in 5 minutes.</p>
  <div class='mt-4 p-4 rounded-xl bg-white/5 border border-white/10'>
    <div class='text-sm text-slate-400'>Time remaining</div>
    <div id='timer' class='text-3xl font-mono mt-1'>05:00</div>
    <div id='expired' class='hidden mt-2 text-red-400'>This upload link has expired. Please request a new resume/upload link.</div>
  </div>
  <form id='upForm' class='mt-6 space-y-3 p-4 rounded-xl bg-white/5 border border-white/10' enctype='multipart/form-data'>
    <label class='block text-sm'>Document/Image Type
      <select name='doc_type' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2'>
        <option value='hero'>Hero Image</option><option value='living_room'>Living Room</option><option value='bedroom'>Bedroom</option>
        <option value='kitchen'>Kitchen</option><option value='bathroom'>Bathroom</option><option value='floor_plan'>Floor Plan</option>
        <option value='index_2'>Index-2</option><option value='agreement_for_sale'>Agreement For Sale</option>
        <option value='possession_letter'>Possession Letter</option><option value='share_certificate'>Share Certificate</option>
        <option value='society_noc'>Society NOC</option><option value='video'>Property Video</option>
      </select>
    </label>
    <label class='block text-sm'>File <input type='file' name='file' required class='mt-1 w-full'/></label>
    <button id='submitBtn' class='px-4 py-2 rounded bg-blue-600 hover:bg-blue-500'>Upload</button>
  </form>
  <pre id='out' class='mt-4 text-xs bg-black/30 p-3 rounded border border-white/10'></pre>
  <a class='inline-block mt-4 text-blue-300 underline' href='/draft/{prop_id}?token={token}'>View Live Draft</a>
</div>
<script>
let remaining = {remaining_seconds};
function renderTimer(){{
  const m = String(Math.floor(Math.max(0,remaining)/60)).padStart(2,'0');
  const s = String(Math.max(0,remaining)%60).padStart(2,'0');
  document.getElementById('timer').textContent = `${{m}}:${{s}}`;
  if(remaining <= 0){{ document.getElementById('expired').classList.remove('hidden'); document.getElementById('submitBtn').disabled=true; document.getElementById('submitBtn').classList.add('opacity-50'); }}
}}
renderTimer(); setInterval(()=>{{ remaining--; renderTimer(); }},1000);
document.getElementById('upForm').addEventListener('submit', async (e)=>{{
  e.preventDefault(); if(remaining<=0) return; const fd=new FormData(e.target);
  const res=await fetch('/upload/{token}', {{method:'POST', body:fd}}); const data=await res.json();
  document.getElementById('out').textContent = JSON.stringify(data, null, 2);
  if(data.ok){{ setTimeout(()=>location.href='/draft/{prop_id}?token={token}', 600); }}
}});
</script></body></html>"""


@app.get("/upload/{token}", response_class=HTMLResponse)
async def upload_magic_page(token: str) -> Any:
    try:
        payload = verify_upload_token(token)
    except ValueError as e:
        return HTMLResponse(f"<html><body style='font-family:sans-serif;padding:2rem'><h2>Upload link invalid or expired</h2><p>{e}</p><p>Please request a new 5-minute resume/upload link.</p></body></html>", status_code=400)
    prop_id = payload["prop_id"]
    # compute remaining seconds from token age
    from datetime import datetime, timezone
    try:
        iat = datetime.fromisoformat(payload.get("iat"))
        ttl = int(payload.get("ttl_minutes") or get_settings().upload_token_ttl_minutes)
        remaining = int((iat.timestamp() + ttl*60) - datetime.now(timezone.utc).timestamp())
    except Exception:
        remaining = get_settings().upload_token_ttl_minutes * 60
    return HTMLResponse(_upload_page_html(token, prop_id, remaining))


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
    data = dict(draft.data or {})
    from app.schema import LEGAL_DOC_TYPES
    if doc_type in LEGAL_DOC_TYPES:
        data[doc_type] = str(out_path)
    # store image/media refs in data for draft view
    media_key = "uploaded_media"
    media = list(data.get(media_key) or [])
    media.append({"doc_type": doc_type, "file_name": safe_name, "path": str(out_path), "content_type": rec.content_type, "size_bytes": size})
    data[media_key] = media
    draft.data = data
    draft_dict = _draft_to_dict(draft)
    draft_dict = advance_draft(draft_dict)
    _apply_draft_dict(draft, draft_dict)
    await log_event(db, draft_id=draft.id, event_type="document_uploaded", channel="magic_link", detail={"doc_type": doc_type, "file_name": safe_name, "size_bytes": size})
    await db.commit()
    return {"ok": True, "prop_id": prop_id, "doc_type": doc_type, "file_name": safe_name, "size_bytes": size, "draft_completion_pct": draft.completion_pct}


@app.get("/api/files/{doc_id}")
async def get_file(doc_id: str, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(DocumentRecord).where(DocumentRecord.id == doc_id))
    doc = res.scalar_one_or_none()
    if not doc or not Path(doc.storage_path).exists():
        raise HTTPException(status_code=404, detail="file_not_found")
    return FileResponse(doc.storage_path, filename=doc.file_name, media_type=doc.content_type or "application/octet-stream")


@app.get("/draft/{prop_id}", response_class=HTMLResponse)
async def draft_view(prop_id: str, token: str = "", db: AsyncSession = Depends(get_db)):
    # token can be an upload token scoped to same prop; for prototype this is sufficient
    if token:
        try:
            verify_upload_token(token, prop_id=prop_id)
        except ValueError as e:
            return HTMLResponse(f"<html><body style='font-family:sans-serif;padding:2rem'><h2>Draft link invalid/expired</h2><p>{e}</p></body></html>", status_code=400)
    res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found")
    docs = (await db.execute(select(DocumentRecord).where(DocumentRecord.draft_id == draft.id).order_by(DocumentRecord.created_at.desc()))).scalars().all()
    imgs = []
    for d in docs:
        if (d.content_type or "").startswith("image/"):
            imgs.append(f"<div class='border border-white/10 rounded p-2'><div class='text-xs text-slate-400'>{d.doc_type} - {d.file_name}</div><img src='/api/files/{d.id}' class='mt-2 max-h-48 rounded'/></div>")
    docs_html = "".join([f"<li class='text-sm'><span class='font-mono'>{d.doc_type}</span> - {d.file_name} ({d.size_bytes} bytes)</li>" for d in docs])
    data_rows = "".join([f"<tr><td class='p-2 border-b border-white/10 font-mono text-xs'>{k}</td><td class='p-2 border-b border-white/10 text-sm'>{v}</td></tr>" for k,v in (draft.data or {}).items() if k != 'uploaded_media'])
    return HTMLResponse(f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Draft {prop_id}</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-slate-950 text-slate-100 min-h-screen'><div class='max-w-6xl mx-auto p-6 space-y-4'>
  <div class='flex items-center justify-between'><div><h1 class='text-2xl font-semibold'>Draft {prop_id}</h1><p class='text-slate-400'>{draft.stage} / {draft.status} / {draft.completion_pct}%</p></div>
  <a class='px-4 py-2 rounded bg-blue-600' href='/upload/{token}'>Upload Files</a></div>
  <div class='grid md:grid-cols-2 gap-4'>
    <div class='bg-white/5 border border-white/10 rounded-xl p-4'><h2 class='font-medium mb-2'>Gathered Fields</h2><div class='overflow-auto'><table class='w-full'>{data_rows or '<tr><td class="p-2 text-slate-400">No data yet</td></tr>'}</table></div></div>
    <div class='bg-white/5 border border-white/10 rounded-xl p-4'><h2 class='font-medium mb-2'>Uploaded Docs/Media</h2><ul class='list-disc pl-5'>{docs_html or '<li class="text-slate-400">No uploads yet</li>'}</ul><div class='grid grid-cols-2 gap-2 mt-4'>{''.join(imgs) or '<div class="text-slate-400 text-sm">No image previews yet</div>'}</div></div>
  </div>
</div></body></html>""")
