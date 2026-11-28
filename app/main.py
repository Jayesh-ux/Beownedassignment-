from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.bolna import BolnaAdapter
from app.config import get_settings
from app.db import LLMJob, ListingDraft, init_db, get_db, SessionLocal
from app.llm import extract_slots
from app.state import advance_draft, apply_updates, fee_consent_prompt, handle_fee_consent_message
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
    job.response = {
        "extracted_slots": payload.get("extracted_slots", {}),
        "assistant_reply": payload.get("assistant_reply", ""),
    }
    await db.commit()
    return {"ok": True, "job_id": job.id, "status": job.status}


@app.get("/api/admin/leads")
async def admin_leads(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    res = await db.execute(select(ListingDraft).order_by(ListingDraft.updated_at.desc()).limit(100))
    rows = res.scalars().all()
    return {
        "ok": True,
        "leads": [
            {
                "id": d.id,
                "prop_id": d.prop_id,
                "seller_id": d.seller_id,
                "channel": d.channel,
                "property_type": d.property_type,
                "stage": d.stage,
                "sub_state": d.sub_state,
                "status": d.status,
                "completion_pct": d.completion_pct,
                "admin_flags": d.admin_flags,
                "duplicate_status": d.duplicate_status,
                "human_review_status": d.human_review_status,
                "updated_at": d.updated_at.isoformat() if d.updated_at else None,
            }
            for d in rows
        ],
    }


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
    return draft


@app.post("/api/chat")
async def chat(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    sender_id = str(payload.get("sender_id") or "web-anon")
    channel = str(payload.get("channel") or "web")
    text = str(payload.get("text") or "").strip()
    draft = await _get_or_create_draft(db, sender_id, channel, payload.get("draft_id"), payload.get("prop_id"))

    await log_event(db, draft_id=draft.id, event_type="message_inbound", channel=channel, detail={"text": text})

    draft_dict = {
        "id": draft.id, "prop_id": draft.prop_id, "property_type": draft.property_type,
        "stage": draft.stage, "sub_state": draft.sub_state, "status": draft.status,
        "completion_pct": draft.completion_pct, "data": dict(draft.data or {}),
        "admin_flags": list(draft.admin_flags or []), "validation_errors": [],
        "fee_consent": draft.fee_consent, "tc_consent": draft.tc_consent,
    }

    assistant_reply = ""
    extraction = {"extracted_slots": {}, "fallback_used": False, "provider": "none"}

    if draft_dict.get("sub_state") == "AWAITING_FEE_CONSENT":
        draft_dict = handle_fee_consent_message(draft_dict, text, channel)
        await log_event(db, draft_id=draft.id, event_type="fee_consent_response", channel=channel, detail=draft_dict.get("consent_event", {}))
        if draft_dict.get("data", {}).get("fee_consent"):
            assistant_reply = "Thanks for confirming the fees and terms. Let's continue with the remaining onboarding steps."
        else:
            assistant_reply = "I need an explicit YES to proceed with the Platform Fee (₹17,900) and Legal & Documentation Fee (₹27,900) and Terms & Conditions. Please reply YES or NO."
    else:
        extraction = await extract_slots(db, draft_id=draft.id, text=text, draft_data=draft_dict["data"], property_type=draft_dict.get("property_type"), db_session_factory=SessionLocal)
        slots = extraction.get("extracted_slots") or {}
        if slots:
            draft_dict = apply_updates(draft_dict, slots, source="llm")
            await log_event(db, draft_id=draft.id, event_type="slots_extracted", channel=channel, detail={"slots": slots, "provider": extraction.get("provider"), "fallback_used": extraction.get("fallback_used", False)})
        assistant_reply = extraction.get("assistant_reply") or ""

    draft_dict = advance_draft(draft_dict)
    if draft_dict.get("sub_state") == "AWAITING_FEE_CONSENT" and not draft_dict.get("data", {}).get("fee_consent"):
        assistant_reply = fee_consent_prompt()

    # Persist
    draft.prop_id = draft_dict.get("prop_id")
    draft.property_type = draft_dict.get("property_type") or draft_dict.get("data", {}).get("property_type")
    draft.stage = draft_dict.get("stage", draft.stage)
    draft.sub_state = draft_dict.get("sub_state")
    draft.status = draft_dict.get("status", draft.status)
    draft.completion_pct = float(draft_dict.get("completion_pct", 0.0))
    draft.data = draft_dict.get("data", {})
    draft.admin_flags = draft_dict.get("admin_flags", [])
    draft.validation_errors = draft_dict.get("validation_errors", [])
    draft.fee_consent = bool(draft.data.get("fee_consent"))
    draft.tc_consent = bool(draft.data.get("tc_consent"))
    if draft_dict.get("fee_consent_at"):
        from datetime import datetime
        try:
            draft.fee_consent_at = datetime.fromisoformat(draft_dict["fee_consent_at"])
            draft.tc_consent_at = datetime.fromisoformat(draft_dict["tc_consent_at"])
        except Exception:
            pass
    draft.fee_consent_channel = draft_dict.get("fee_consent_channel")
    draft.tc_consent_channel = draft_dict.get("tc_consent_channel")

    if not assistant_reply:
        missing = [f["label"] for f in __import__("app.state", fromlist=["get_next_missing_fields"]).get_next_missing_fields(draft_dict, max_questions=3)]
        if draft.status == "pending_human_review":
            assistant_reply = "All required details and legal docs are complete. Your listing is now pending human review."
        elif missing:
            assistant_reply = "Got it. Please share: " + ", ".join(missing) + "."
        else:
            assistant_reply = "Thanks. I have updated your listing details."

    await log_event(db, draft_id=draft.id, event_type="message_outbound", channel=channel, detail={"text": assistant_reply})
    await db.commit()
    await db.refresh(draft)
    return {"ok": True, "reply": assistant_reply, "draft": _draft_to_dict(draft), "extraction": extraction}


@app.post("/api/bolna/dial")
async def bolna_dial(request: Request) -> dict[str, Any]:
    payload = await request.json()
    adapter = BolnaAdapter()
    from app.adapters.base import OutgoingResponse
    to = str(payload.get("to") or "")
    resp = OutgoingResponse(text="Dial request", channel="bolna", to=to, metadata={"draft_id": payload.get("draft_id")})
    result = await adapter.send(resp)
    return {"ok": True, "result": result}
