from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx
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
from app.schema import LEGAL_DOC_TYPES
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
    first_allowed = (settings.allowed_test_numbers or "").split(",")[0].strip()
    return {
        "ok": True,
        "env": settings.app_env,
        "llm_provider": settings.llm_provider,
        "default_dial_number": first_allowed,
    }


_WAAKG_HEALTH_CACHE: dict[str, Any] = {"ts": 0.0, "value": None}
_WAAKG_HEALTH_TTL_SECONDS = 15.0


@app.get("/api/health/channels")
async def health_channels() -> dict[str, Any]:
    settings = get_settings()

    async def _waakg_status() -> dict[str, Any]:
        if not settings.waakg_base_url:
            return {"channel": "WA-AKG", "configured": False, "live": False, "detail": "not_configured"}
        now = time.monotonic()
        cached = _WAAKG_HEALTH_CACHE.get("value")
        if cached and (now - float(_WAAKG_HEALTH_CACHE.get("ts", 0.0))) < _WAAKG_HEALTH_TTL_SECONDS:
            return cached
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(
                    f"{settings.waakg_base_url.rstrip('/')}/api/sessions",
                    headers={"X-API-Key": settings.waakg_api_key} if settings.waakg_api_key else {},
                )
            if not r.is_success:
                value = {"channel": "WA-AKG", "configured": True, "live": False, "detail": f"http_{r.status_code}"}
            else:
                data = r.json()
                sessions = data.get("data", data) if isinstance(data, dict) else data
                connected = any(str(s.get("status", "")).upper() == "CONNECTED" for s in sessions if isinstance(s, dict))
                value = {"channel": "WA-AKG", "configured": True, "live": bool(connected), "detail": "connected" if connected else "reachable_not_connected"}
        except Exception:
            value = {"channel": "WA-AKG", "configured": True, "live": False, "detail": "unreachable"}
        _WAAKG_HEALTH_CACHE["ts"] = now
        _WAAKG_HEALTH_CACHE["value"] = value
        return value

    waakg = await _waakg_status()
    channels = [
        {"channel": "Web", "configured": True, "live": True, "detail": "app_running"},
        waakg,
        {"channel": "TextBee", "configured": bool(settings.textbee_api_key and settings.textbee_device_id), "live": bool(settings.textbee_api_key and settings.textbee_device_id), "detail": "configured" if settings.textbee_api_key and settings.textbee_device_id else "not_configured"},
        {"channel": "Gmail", "configured": bool(settings.smtp_host and settings.email_address and settings.email_app_password), "live": bool(settings.smtp_host and settings.email_address and settings.email_app_password), "detail": "smtp_imap_configured" if settings.smtp_host and settings.email_address and settings.email_app_password else "not_configured"},
        {"channel": "Bolna", "configured": bool(settings.bolna_api_key and settings.bolna_agent_id), "live": bool(settings.bolna_api_key and settings.bolna_agent_id), "detail": "configured" if settings.bolna_api_key and settings.bolna_agent_id else "not_configured"},
        {"channel": "agent_bridge LLM", "configured": True, "live": settings.llm_provider in {"agent_bridge", "deterministic_fallback", "env_api"}, "detail": settings.llm_provider},
    ]
    return {"ok": True, "channels": channels}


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
    prop = draft.get("prop_id") or "Draft"
    pct = summary.get("completion_pct", 0)
    status = str(summary.get("status") or draft.get("status") or "in_progress").replace("_", " ").title()
    stage = str(summary.get("stage") or "Onboarding").strip()
    missing = summary.get("missing_items") or []
    missing_labels = [m.get("label") for m in missing if m.get("label")]
    link = links.get("draft_url") or links.get("upload_url") or ""

    if channel == "sms":
        tail = f" Continue: {link}" if link else ""
        base = f"Beowned {prop}: {pct}% complete. "
        budget = 320 - len(base) - len(tail)
        if budget < 15:
            missing_txt = "Complete your draft."
        elif missing_labels:
            picked: list[str] = []
            for label in missing_labels:
                candidate = ", ".join(picked + [label])
                remaining_after = len(missing_labels) - (len(picked) + 1)
                suffix = f" +{remaining_after} more" if remaining_after > 0 else ""
                candidate_txt = f"Missing: {candidate}{suffix}. "
                if len(candidate_txt) <= budget:
                    picked.append(label)
                else:
                    break
            if picked:
                remaining = len(missing_labels) - len(picked)
                missing_txt = "Missing: " + ", ".join(picked)
                if remaining > 0:
                    missing_txt += f" +{remaining} more"
                missing_txt += ". "
            else:
                missing_txt = f"Missing {len(missing_labels)} details. "
        else:
            missing_txt = "All key details received. "
        # Ensure full link is preserved: shrink missing text if needed.
        text = f"{base}{missing_txt}{tail}".strip()
        if len(text) > 320 and tail:
            allowed_missing = max(0, 320 - len(base) - len(tail))
            missing_txt = (missing_txt[: max(0, allowed_missing - 1)].rstrip() + "…") if allowed_missing > 0 else ""
            text = f"{base}{missing_txt}{tail}".strip()
        return text[:320]

    missing_txt = ", ".join(missing_labels[:8]) if missing_labels else "None - all key details received"
    if len(missing_labels) > 8:
        missing_txt += f" (+{len(missing_labels) - 8} more)"
    lines = [
        f"Beowned Property Draft ({prop})",
        f"Completion: {pct}% | Stage: {stage} | Status: {status}",
        f"Missing details: {missing_txt}",
    ]
    if link:
        lines.append(f"Continue your draft (secure link): {link}")
    lines.append("Reply on this channel if you need help completing your listing.")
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
        # Isolate sessions per channel so WA-AKG/TextBee/Gmail/Bolna/web don't share buffers
        res = await db.execute(
            select(ListingDraft)
            .where(ListingDraft.seller_id == sender_id, ListingDraft.channel == channel)
            .order_by(ListingDraft.updated_at.desc())
            .limit(1)
        )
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
    settings = get_settings()
    bypass = bool(settings.bypass_duplicate_review)
    # persist pending matches (simple: replace pending for draft)
    existing_res = await db.execute(select(DuplicateMatch).where(DuplicateMatch.draft_id == draft.id, DuplicateMatch.status == "pending"))
    for old in existing_res.scalars().all():
        old.status = "superseded"
    for m in matches:
        db.add(DuplicateMatch(
            draft_id=draft.id,
            matched_prop_id=str(m.get("matched_prop_id")),
            score=float(m.get("score", 0)),
            reasons=m.get("reasons", []),
            status="ignored" if bypass else "pending",
        ))
    if matches:
        if bypass:
            draft.duplicate_status = "ignored"
            if draft.status == "duplicate_review":
                draft.status = "collecting_details"
            await log_event(db, draft_id=draft.id, event_type="duplicate_review_bypassed", channel="system", detail={"matches": matches, "bypass": True})
        else:
            draft.duplicate_status = "review"
            await log_event(db, draft_id=draft.id, event_type="duplicate_review_flagged", channel="system", detail={"matches": matches})
    elif draft.duplicate_status == "review":
        # keep review until admin acts; don't auto-clear
        pass
    return matches


def _detect_handoff_channel(text: str) -> str | None:
    low = (text or "").lower()
    if any(k in low for k in ["whatsapp", "wa-akg", "wa akg", "whats app"]):
        return "whatsapp"
    if any(k in low for k in ["sms", "textbee", "text message"]):
        return "sms"
    if any(k in low for k in ["email", "gmail", "mail"]):
        return "email"
    if any(k in low for k in ["web app", "webapp", "website", "web link", "web"]):
        # avoid false positive on generic "web" alone; require switch intent
        if any(k in low for k in ["send", "switch", "share", "link", "prefer", "on web", "web app"]):
            return "web"
    return None


async def _dispatch_handoff(db: AsyncSession, draft: ListingDraft, channel: str, to: str) -> dict[str, Any]:
    draft_dict = _draft_to_dict(draft)
    text = _draft_summary_text(draft_dict, channel="whatsapp" if channel in {"whatsapp","web","email"} else "sms")
    links = _resume_links(draft.prop_id)
    payload = {"draft_summary": build_completion_summary(draft_dict), "links": links}
    result = {"channel": channel, "ok": False}
    try:
        if channel == "whatsapp":
            result = await WhatsAppAdapter().send(OutgoingResponse(text=text, channel="whatsapp", to=to, metadata=payload))
        elif channel == "sms":
            result = await SMSAdapter().send(OutgoingResponse(text=_draft_summary_text(draft_dict, channel="sms"), channel="sms", to=to, metadata=payload))
        elif channel == "email":
            prop = (draft_dict.get("prop_id") or "draft")
            result = await EmailAdapter().send(OutgoingResponse(text=text, channel="email", to=to, metadata={"subject": f"Beowned: Complete your property draft ({prop})", **payload}))
        else:
            result = {"ok": True, "channel": "web", "message": "Web in-app notification/link ready", "links": links}
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "channel": channel, "error": str(e)}
    await log_event(db, draft_id=draft.id, event_type="handoff_dispatched", channel=channel, detail={"to": to, "result": result})
    return result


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

    # Channel switch / handoff request
    requested_channel = _detect_handoff_channel(event.text)
    handoff_result = None
    assistant_reply_locked = False
    locked_reply = ""
    if requested_channel:
        data = dict(draft.data or {})
        data["preferred_handoff_channel"] = requested_channel
        draft.data = data
        draft_dict["data"] = data
        await log_event(db, draft_id=draft.id, event_type="preferred_handoff_channel_set", channel=event.channel, detail={"preferred_handoff_channel": requested_channel})
        if draft.prop_id:
            handoff_result = await _dispatch_handoff(db, draft, requested_channel, event.sender_id)
            assistant_reply = f"Got it — I’ll send your Draft Summary, Completion Score ({build_completion_summary(_draft_to_dict(draft))['completion_pct']}%), missing items, and secure 5-minute upload/resume link via {requested_channel.title()}. You can continue here anytime."
            assistant_reply_locked = True
            locked_reply = assistant_reply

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
        # never accept voice fee consent from transcript
        if event.channel in {"bolna", "voice"}:
            slots.pop("fee_consent", None)
            slots.pop("tc_consent", None)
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
        bypass_dup = bool(get_settings().bypass_duplicate_review)
        if bypass_dup and draft.status == "duplicate_review":
            draft.status = "collecting_details"
        if matches and draft.duplicate_status == "review" and not bypass_dup:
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
        if event.channel in {"whatsapp", "sms"} and draft.prop_id and not (event.metadata or {}).get("skip_auto_followup"):
            text = _draft_summary_text(draft_dict_out, channel=event.channel)
            adapter = WhatsAppAdapter() if event.channel == "whatsapp" else SMSAdapter()
            followups[event.channel] = await adapter.send(OutgoingResponse(text=text, channel=event.channel, to=event.sender_id))
        # Bolna post-call: preferred channel, default WA-AKG + TextBee SMS fallback
        if event.channel == "bolna" and draft.prop_id:
            pref = (draft_dict_out.get("data") or {}).get("preferred_handoff_channel")
            targets = [pref] if pref in {"whatsapp","sms","email","web"} else ["whatsapp","sms"]
            for ch in targets:
                followups[f"bolna_{ch}"] = await _dispatch_handoff(db, draft, ch, event.sender_id)
            await log_event(db, draft_id=draft.id, event_type="bolna_post_call_followup", channel="bolna", detail={"to": event.sender_id, "preferred": pref, "targets": targets, "followups": followups})
            await db.commit()
    except Exception as e:  # noqa: BLE001
        followups["error"] = str(e)
        await log_event(db, draft_id=draft.id, event_type="followup_error", channel=event.channel, status="error", detail={"error": str(e)})
        await db.commit()

    if assistant_reply_locked and locked_reply:
        assistant_reply = locked_reply
    return {
        "ok": True,
        "reply": assistant_reply,
        "draft": draft_dict_out,
        "extraction": extraction,
        "duplicate_matches": matches,
        "draft_summary": summary,
        "resume_links": links,
        "followups": followups,
        "handoff_result": handoff_result,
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
    wa = WhatsAppAdapter()
    event = await wa.receive(payload)

    meta = (event.metadata or {}).get("_waakg", {})
    from_me = bool(meta.get("fromMe"))
    is_group = bool(meta.get("isGroup")) or str(event.sender_id).endswith("@g.us")
    event_type = str(meta.get("event") or payload.get("event") or "")

    # Ignore self messages, groups, and non-incoming message events
    if from_me or is_group:
        return {"ok": True, "ignored": True, "reason": "from_me_or_group"}
    if event_type and event_type != "message.received":
        return {"ok": True, "ignored": True, "reason": f"event_{event_type}"}
    if not (event.text or "").strip():
        return {"ok": True, "ignored": True, "reason": "empty_text"}

    settings = get_settings()
    sender = event.sender_id
    if not settings.is_test_number_allowed(sender):
        return {"ok": True, "ignored": True, "reason": "test_number_not_allowed", "sender": sender}

    # Prevent auto summary follow-up; we send conversational reply below.
    event.metadata = {**(event.metadata or {}), "skip_auto_followup": True}
    result = await process_event(db, event)

    reply = str(result.get("reply") or "").strip() or "Thanks! Please share your property details to continue."
    draft = result.get("draft") or {}
    links = result.get("resume_links") or {}
    summary = result.get("draft_summary") or {}
    prop_id = draft.get("prop_id")
    draft_url = links.get("draft_url")
    completion = summary.get("completion_pct")
    if prop_id and draft_url:
        reply = (
            f"{reply}\n\n"
            f"Draft: {prop_id} | Completion: {completion}%\n"
            f"Continue here: {draft_url}"
        )

    send_result = await wa.send(OutgoingResponse(text=reply, channel="whatsapp", to=sender, metadata={"draft_id": draft.get("id"), "prop_id": prop_id}))
    result["whatsapp_reply"] = send_result
    return result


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


@app.post("/api/whatsapp/start")
async def whatsapp_start(request: Request) -> dict[str, Any]:
    payload = await request.json()
    settings = get_settings()
    to = str(payload.get("to") or settings.allowed_test_numbers_list[0] if settings.allowed_test_numbers_list else "").strip()
    if not to:
        return {"ok": False, "error": "missing_to"}
    greeting = (
        "Hi! I'm Beowned's WhatsApp onboarding assistant. "
        "I can help you list your property in minutes. "
        "Please share your property type, city, locality, society/project, pincode, unit number, and whether you are the owner."
    )
    wa = WhatsAppAdapter()
    result = await wa.send(OutgoingResponse(text=greeting, channel="whatsapp", to=to, metadata={"source": "web_tile"}))
    return {"ok": bool(result.get("ok")), "to": to, "result": result}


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
def _upload_page_html(token: str, prop_id: str, remaining_seconds: int, draft: dict, summary: dict) -> str:
    remaining_seconds = max(0, int(remaining_seconds))
    data = draft.get("data", {})
    missing = summary.get("missing_items", [])
    missing_labels = [m["label"] for m in missing]
    # prefilled read-only rows
    rows = "".join([f"<tr><td class='p-2 border-b border-white/10 text-xs font-mono'>{k}</td><td class='p-2 border-b border-white/10 text-sm'>{v}</td></tr>" for k,v in data.items() if k not in {'uploaded_media'}])
    missing_inputs = ""
    # map pin
    if any(m['name']=='map_pin' for m in missing) or not data.get('map_pin'):
        missing_inputs += """<label class='block text-sm'>Map Pin (lat,lng or Google Maps URL)<input name='map_pin' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2' placeholder='18.5204,73.8567'></label>"""
    # amenities
    if any(m['stage']=='Amenities' for m in missing) or not data.get('amenities'):
        missing_inputs += """<label class='block text-sm'>Amenities (comma-separated)<input name='amenities' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2' placeholder='Lift, Security, Parking'></label>"""
    # written fee consent
    if not data.get('fee_consent') or not data.get('tc_consent'):
        missing_inputs += """
        <div class='p-3 rounded border border-yellow-500/30 bg-yellow-500/10 text-sm'>
          <div class='font-medium'>Written Fee & T&C Consent (required)</div>
          <label class='block mt-2'><input type='checkbox' name='fee_consent' value='yes'> I agree to Platform Fee ₹17,900</label>
          <label class='block mt-1'><input type='checkbox' name='tc_consent' value='yes'> I agree to Legal & Documentation Fee ₹27,900 and Terms & Conditions</label>
        </div>"""
    # remaining simple fields
    for m in missing:
        if m['name'] in {'map_pin','amenities','fee_consent','tc_consent'} or m['name'] in LEGAL_DOC_TYPES:
            continue
        if m['name'] in {'photos','video','included_furnishings'}:
            continue
        missing_inputs += f"<label class='block text-sm'>{m['label']} ({m['stage']})<input name='field__{m['name']}' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2'></label>"

    legal_inputs = "".join([f"<label class='block text-sm'>{doc.replace('_',' ').title()}<input type='file' name='doc__{doc}' class='mt-1 w-full'></label>" for doc in LEGAL_DOC_TYPES])
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Beowned Completion</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-slate-950 text-slate-100 min-h-screen'><div class='max-w-6xl mx-auto p-6 space-y-4'>
  <div class='flex justify-between items-start gap-4'><div><h1 class='text-2xl font-semibold'>Complete Your Beowned Listing</h1>
  <p class='text-slate-400 mt-1'>Property: <span class='font-mono'>{prop_id}</span>. Pre-filled from Bolna/LLM. Complete missing details before link expires.</p></div>
  <div class='p-4 rounded-xl bg-white/5 border border-white/10 text-center'><div class='text-sm text-slate-400'>Time remaining</div><div id='timer' class='text-3xl font-mono mt-1'>05:00</div><div id='expired' class='hidden mt-2 text-red-400 text-sm'>Link expired. Request a new 5-min link.</div></div></div>

  <div class='grid md:grid-cols-2 gap-4'>
    <div class='bg-white/5 border border-white/10 rounded-xl p-4'><h2 class='font-medium mb-2'>Read-only Gathered Fields</h2><div class='overflow-auto max-h-96'><table class='w-full'>{rows or '<tr><td class="p-2 text-slate-400">No data yet</td></tr>'}</table></div></div>
    <div class='bg-white/5 border border-white/10 rounded-xl p-4'><h2 class='font-medium mb-2'>Completion Status</h2>
      <div class='text-sm'>Score: <span class='font-semibold'>{summary.get('completion_pct',0)}%</span></div>
      <div class='text-sm text-slate-400 mt-1'>Missing: {', '.join(missing_labels) if missing_labels else 'None'}</div>
      <div class='mt-3 text-xs text-slate-400'>Upload rules: room-tagged photos ≤ 5 MB, video ≤ 30 MB, legal docs ≤ 5 MB.</div>
    </div>
  </div>

  <form id='completeForm' class='bg-white/5 border border-white/10 rounded-xl p-4 space-y-3' enctype='multipart/form-data'>
    <h2 class='font-medium'>Complete Missing Details</h2>
    {missing_inputs}
    <div class='grid md:grid-cols-2 gap-3'>
      <label class='block text-sm'>Room-tagged Photos (Hero/Living/Bedroom/Kitchen/Bathroom/Floor Plans)<input type='file' name='photos' multiple accept='image/*' class='mt-1 w-full'></label>
      <label class='block text-sm'>Room Tag for uploaded photos<input name='room_tag' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2' placeholder='Living Room'></label>
      <label class='block text-sm'>Walkthrough Video (≤30MB)<input type='file' name='video' accept='video/*' class='mt-1 w-full'></label>
    </div>
    <div class='grid md:grid-cols-2 gap-3'><div class='md:col-span-2 font-medium'>5 Legal Documents</div>{legal_inputs}</div>
    <button id='submitBtn' class='px-4 py-2 rounded bg-blue-600 hover:bg-blue-500'>Submit & Track Listing</button>
  </form>
  <pre id='out' class='text-xs bg-black/30 p-3 rounded border border-white/10'></pre>
</div>
<script>
let remaining={remaining_seconds};
function renderTimer(){{const m=String(Math.floor(Math.max(0,remaining)/60)).padStart(2,'0');const s=String(Math.max(0,remaining)%60).padStart(2,'0');document.getElementById('timer').textContent=`${{m}}:${{s}}`;if(remaining<=0){{document.getElementById('expired').classList.remove('hidden');document.getElementById('submitBtn').disabled=true;document.getElementById('submitBtn').classList.add('opacity-50');}}}}
renderTimer(); setInterval(()=>{{remaining--;renderTimer();}},1000);
document.getElementById('completeForm').addEventListener('submit', async (e)=>{{
  e.preventDefault(); if(remaining<=0) return; const fd=new FormData(e.target);
  const res=await fetch('/upload/{token}/complete', {{method:'POST', body:fd}}); const data=await res.json();
  document.getElementById('out').textContent=JSON.stringify(data,null,2);
  if(data.ok && data.redirect) location.href=data.redirect;
}});
</script></body></html>"""


async def upload_magic_page(token: str, db: AsyncSession = Depends(get_db)) -> Any:
    try:
        payload = verify_upload_token(token)
    except ValueError as e:
        return HTMLResponse(f"<html><body style='font-family:sans-serif;padding:2rem'><h2>Upload link invalid or expired</h2><p>{e}</p><p>Please request a new 5-minute resume/upload link.</p></body></html>", status_code=400)
    prop_id = payload["prop_id"]
    res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found")
    try:
        iat = datetime.fromisoformat(payload.get("iat"))
        ttl = int(payload.get("ttl_minutes") or get_settings().upload_token_ttl_minutes)
        remaining = int((iat.timestamp() + ttl*60) - datetime.now(timezone.utc).timestamp())
    except Exception:
        remaining = get_settings().upload_token_ttl_minutes * 60
    draft_dict = _draft_to_dict(draft)
    summary = build_completion_summary(draft_dict)
    return HTMLResponse(_upload_page_html(token, prop_id, remaining, draft_dict, summary))


async def _save_upload_file(prop_id: str, draft: ListingDraft, doc_type: str, upload, room_tag: str = "") -> dict[str, Any]:
    filename = getattr(upload, "filename", "upload.bin") if upload else "upload.bin"
    content = await upload.read() if upload and hasattr(upload, "read") else b""
    size = len(content)
    content_type = getattr(upload, "content_type", "") or ""
    # size rules
    if doc_type == "video" and size > 30 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="video_too_large_max_30mb")
    if doc_type != "video" and size > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="file_too_large_max_5mb")
    storage_dir = Path(".runtime/uploads") / prop_id
    storage_dir.mkdir(parents=True, exist_ok=True)
    safe_name = filename.replace("/", "_").replace("\\", "_")
    out_path = storage_dir / safe_name
    out_path.write_bytes(content)
    rec = DocumentRecord(draft_id=draft.id, doc_type=doc_type, file_name=safe_name, content_type=content_type, size_bytes=size, storage_path=str(out_path), status="uploaded")
    # verification
    try:
        from app.verification import get_verification_provider
        provider = get_verification_provider()
        if content_type.startswith("image/"):
            vr = await provider.verify_room_photo(room_tag=room_tag or doc_type, file_path=str(out_path), metadata={"doc_type": doc_type})
        elif content_type.startswith("video/") or doc_type == "video":
            vr = await provider.verify_video(file_path=str(out_path), metadata={"doc_type": doc_type})
        else:
            vr = await provider.verify_document(doc_type=doc_type, file_path=str(out_path), metadata={})
        rec.status = vr.status
    except Exception:
        rec.status = "uploaded"
    return {"record": rec, "file_name": safe_name, "size_bytes": size, "content_type": content_type, "path": str(out_path)}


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
    room_tag = str(form.get("room_tag") or doc_type)
    upload = form.get("file")
    saved = await _save_upload_file(prop_id, draft, doc_type, upload, room_tag=room_tag)
    rec = saved["record"]
    db.add(rec)
    data = dict(draft.data or {})
    if doc_type in LEGAL_DOC_TYPES:
        data[doc_type] = saved["path"]
    media = list(data.get("uploaded_media") or [])
    media.append({"doc_type": doc_type, "room_tag": room_tag, "file_name": saved["file_name"], "path": saved["path"], "content_type": saved["content_type"], "size_bytes": saved["size_bytes"], "verification_status": rec.status})
    data["uploaded_media"] = media
    draft.data = data
    draft_dict = advance_draft(_draft_to_dict(draft))
    _apply_draft_dict(draft, draft_dict)
    await log_event(db, draft_id=draft.id, event_type="document_uploaded", channel="magic_link", detail={"doc_type": doc_type, "file_name": saved["file_name"], "size_bytes": saved["size_bytes"], "verification_status": rec.status})
    await db.commit()
    return {"ok": True, "prop_id": prop_id, "doc_type": doc_type, "file_name": saved["file_name"], "size_bytes": saved["size_bytes"], "verification_status": rec.status, "draft_completion_pct": draft.completion_pct}


@app.post("/upload/{token}/complete")
async def upload_complete(token: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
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
    draft_dict = _draft_to_dict(draft)
    updates: dict[str, Any] = {}

    # simple fields
    for k, v in form.multi_items():
        if k.startswith("field__") and v:
            updates[k.replace("field__", "", 1)] = v
    if form.get("map_pin"):
        updates["map_pin"] = str(form.get("map_pin"))
    if form.get("amenities"):
        updates["amenities"] = str(form.get("amenities"))
    room_tag = str(form.get("room_tag") or "Room")

    # written fee consent (explicit checkboxes)
    if form.get("fee_consent") == "yes" and form.get("tc_consent") == "yes":
        draft_dict = handle_fee_consent_message(draft_dict, "YES", "web_upload")
        await log_event(db, draft_id=draft.id, event_type="fee_consent_response", channel="web_upload", detail=draft_dict.get("consent_event", {}))

    if updates:
        draft_dict = apply_updates(draft_dict, updates, source="user_upload")
        await log_event(db, draft_id=draft.id, event_type="upload_form_updates", channel="web_upload", detail={"updates": updates})

    # files: photos multiple, video, legal docs
    # photos
    photos = form.getlist("photos") if hasattr(form, 'getlist') else []
    data = dict(draft_dict.get("data") or {})
    media = list(data.get("uploaded_media") or [])
    for ph in photos:
        if not getattr(ph, 'filename', ''):
            continue
        saved = await _save_upload_file(prop_id, draft, "photo", ph, room_tag=room_tag)
        rec = saved["record"]; db.add(rec)
        media.append({"doc_type": "photo", "room_tag": room_tag, "file_name": saved["file_name"], "path": saved["path"], "content_type": saved["content_type"], "size_bytes": saved["size_bytes"], "verification_status": rec.status})
    # video
    video = form.get("video")
    if video and getattr(video, 'filename', ''):
        saved = await _save_upload_file(prop_id, draft, "video", video, room_tag="Video")
        rec = saved["record"]; db.add(rec)
        media.append({"doc_type": "video", "room_tag": "Video", "file_name": saved["file_name"], "path": saved["path"], "content_type": saved["content_type"], "size_bytes": saved["size_bytes"], "verification_status": rec.status})
        data["video"] = saved["path"]
    # legal docs
    for doc in LEGAL_DOC_TYPES:
        f = form.get(f"doc__{doc}")
        if f and getattr(f, 'filename', ''):
            saved = await _save_upload_file(prop_id, draft, doc, f, room_tag=doc)
            rec = saved["record"]; db.add(rec)
            data[doc] = saved["path"]
            media.append({"doc_type": doc, "room_tag": doc, "file_name": saved["file_name"], "path": saved["path"], "content_type": saved["content_type"], "size_bytes": saved["size_bytes"], "verification_status": rec.status})
    data["uploaded_media"] = media
    draft_dict["data"] = data
    draft_dict = advance_draft(draft_dict)
    _apply_draft_dict(draft, draft_dict)
    await log_event(db, draft_id=draft.id, event_type="upload_complete_submitted", channel="web_upload", detail={"completion_pct": draft.completion_pct, "status": draft.status})
    await db.commit()
    redirect = f"/draft/{prop_id}?token={token}"
    return {"ok": True, "prop_id": prop_id, "completion_pct": draft.completion_pct, "status": draft.status, "redirect": redirect}


@app.get("/api/files/{doc_id}")
async def get_file(doc_id: str, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(DocumentRecord).where(DocumentRecord.id == doc_id))
    doc = res.scalar_one_or_none()
    if not doc or not Path(doc.storage_path).exists():
        raise HTTPException(status_code=404, detail="file_not_found")
    return FileResponse(doc.storage_path, filename=doc.file_name, media_type=doc.content_type or "application/octet-stream")
@app.get("/draft/{prop_id}", response_class=HTMLResponse)
async def draft_view(prop_id: str, token: str = "", db: AsyncSession = Depends(get_db)):
    if token:
        try:
            verify_upload_token(token, prop_id=prop_id)
        except ValueError as e:
            return HTMLResponse(f"<html><body style='font-family:sans-serif;padding:2rem'><h2>Draft link invalid/expired</h2><p>{e}</p><p>Please request a new 5-minute secure link from WhatsApp/SMS/Email.</p></body></html>", status_code=400)
    res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
    draft = res.scalar_one_or_none()
    if not draft:
        raise HTTPException(status_code=404, detail="draft_not_found")
    docs = (await db.execute(select(DocumentRecord).where(DocumentRecord.draft_id == draft.id).order_by(DocumentRecord.created_at.desc()))).scalars().all()
    draft_dict = _draft_to_dict(draft)
    summary = build_completion_summary(draft_dict)
    data = draft_dict.get("data", {})
    missing = summary.get("missing_items", [])
    missing_labels = ", ".join([m["label"] for m in missing]) or "None"

    hero = next((f"/api/files/{d.id}" for d in docs if (d.content_type or '').startswith('image/')), "")
    hero_html = f"<img src='{hero}' class='w-full h-56 object-cover rounded-xl'/>" if hero else "<div class='w-full h-56 rounded-xl bg-slate-800 flex items-center justify-center text-slate-400'>No hero photo yet</div>"
    price = data.get('expected_price')
    price_txt = f"₹ {price:,.0f}" if isinstance(price,(int,float)) else (f"₹ {price}" if price else "₹ —")
    name = data.get('society') or data.get('project_name') or data.get('locality') or 'Property Draft'
    loc = ", ".join([str(x) for x in [data.get('locality'), data.get('city')] if x])
    bhk = data.get('bhk')
    bhk_txt = f"{bhk} BHK" if bhk else (data.get('property_type') or '—')
    carpet = data.get('carpet_area')
    sqft = f"{carpet} sqft" if carpet else "— sqft"
    status_txt = 'Pending Review' if draft.status in {'pending_human_review','duplicate_review'} else ('Approved' if draft.status=='approved' else 'Draft')
    pct = int(draft.completion_pct or 0)

    # inline edit inputs for missing fields
    missing_inputs = ""
    if not data.get('map_pin'):
        missing_inputs += "<label class='block text-sm'>Map Pin<input name='map_pin' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2' placeholder='lat,lng or map URL'></label>"
    if not data.get('amenities'):
        missing_inputs += "<label class='block text-sm'>16 Amenities (comma-separated)<input name='amenities' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2' placeholder='Lift, Security, Parking...'></label>"
    for m in missing:
        if m['name'] in {'map_pin','amenities','fee_consent','tc_consent','photos','video'} or m['name'] in LEGAL_DOC_TYPES:
            continue
        missing_inputs += f"<label class='block text-sm'>{m['label']}<input name='field__{m['name']}' value='{str(data.get(m['name'],'') or '')}' class='mt-1 w-full bg-black/30 border border-white/10 rounded p-2'></label>"
    if not data.get('fee_consent') or not data.get('tc_consent'):
        missing_inputs += """<div class='p-3 rounded border border-yellow-500/30 bg-yellow-500/10 text-sm'><div class='font-medium'>Written Fee & T&C Consent</div>
        <label class='block mt-2'><input type='checkbox' name='fee_consent' value='yes'> I agree to Platform Fee ₹17,900</label>
        <label class='block mt-1'><input type='checkbox' name='tc_consent' value='yes'> I agree to Legal & Documentation ₹27,900 and Terms & Conditions</label></div>"""
    legal_inputs = "".join([f"<label class='block text-sm'>{doc.replace('_',' ').title()} {'✅' if data.get(doc) else ''}<input type='file' name='doc__{doc}' class='mt-1 w-full'></label>" for doc in LEGAL_DOC_TYPES])
    img_items = "".join([f"<div class='border border-white/10 rounded p-2'><div class='text-xs text-slate-400'>{d.doc_type} - {d.file_name} <span class='text-emerald-300'>[{d.status}]</span></div>{'<img src=\'/api/files/'+d.id+'\' class=\'mt-2 max-h-40 rounded\'/>' if (d.content_type or '').startswith('image/') else ''}</div>" for d in docs])
    data_rows = "".join([f"<tr><td class='p-2 border-b border-white/10 font-mono text-xs'>{k}</td><td class='p-2 border-b border-white/10 text-sm'>{v}</td></tr>" for k,v in data.items() if k!='uploaded_media'])

    return HTMLResponse(f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Beowned Draft {prop_id}</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-slate-100 text-slate-900 min-h-screen'><div class='max-w-5xl mx-auto p-4 md:p-6 space-y-4'>
  <div class='text-sm text-slate-500'>Drafts in progress</div>
  <div class='bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden'>
    {hero_html}
    <div class='p-5 space-y-3'>
      <div class='flex items-start justify-between gap-3'>
        <div><div class='text-2xl font-semibold'>{name}</div><div class='text-xl text-slate-700'>{price_txt}</div></div>
        <button onclick="document.getElementById('editor').scrollIntoView({{behavior:'smooth'}})" class='px-3 py-2 rounded-lg border border-slate-300'>Edit ✎</button>
      </div>
      <div class='text-sm text-slate-500 font-mono'>PROP ID: {prop_id}</div>
      <div class='text-sm text-slate-600'>{loc or '—'} · {bhk_txt} · {sqft}</div>
      <div class='flex items-center gap-2'><span class='text-sm text-slate-500'>Status:</span><span class='px-2 py-1 rounded bg-amber-100 text-amber-800 text-sm'>{status_txt}</span></div>
      <div><div class='flex justify-between text-sm'><span>Listing completion {pct}%</span><button onclick="document.getElementById('editor').scrollIntoView({{behavior:'smooth'}})" class='text-blue-600 font-medium'>Complete &gt;</button></div>
      <div class='w-full bg-slate-200 rounded-full h-2 mt-2'><div class='bg-amber-400 h-2 rounded-full' style='width:{pct}%'></div></div></div>
      <div class='bg-slate-50 border border-slate-200 rounded-lg p-3 text-sm text-slate-600'>Complete your listing to submit it for review</div>
    </div>
  </div>

  <div id='editor' class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5 space-y-4'>
    <h2 class='text-lg font-semibold'>Edit / Complete Draft</h2>
    <div class='text-sm text-slate-500'>Secure 5-minute deep link token protected when opened from WhatsApp/SMS/Email. Missing: {missing_labels}</div>
    <form id='completeForm' class='space-y-3' enctype='multipart/form-data'>
      {missing_inputs}
      <div class='grid md:grid-cols-2 gap-3'>
        <label class='block text-sm'>Room-tagged Photos (≤5MB each)<input type='file' name='photos' multiple accept='image/*' class='mt-1 w-full'><input name='room_tag' class='mt-2 w-full bg-slate-50 border border-slate-300 rounded p-2' placeholder='Room tag (Hero/Living/Bedroom/Kitchen/Bathroom/Floor Plan)'></label>
        <label class='block text-sm'>Walkthrough Video (≤30MB)<input type='file' name='video' accept='video/*' class='mt-1 w-full'></label>
      </div>
      <div class='grid md:grid-cols-2 gap-3'><div class='md:col-span-2 font-medium'>5 Legal Documents (≤5MB)</div>{legal_inputs}</div>
      <button class='px-4 py-2 rounded bg-blue-600 text-white'>Save & Submit for Review</button>
    </form>
    <pre id='out' class='text-xs bg-slate-900 text-slate-100 p-3 rounded'></pre>
  </div>

  <div class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5'>
    <h2 class='font-medium mb-2'>Gathered Fields</h2>
    <div class='overflow-auto'><table class='w-full'>{data_rows or '<tr><td class="p-2 text-slate-400">No data yet</td></tr>'}</table></div>
  </div>
  <div class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5'>
    <h2 class='font-medium mb-2'>Uploaded Docs/Media & Verification</h2>
    <div class='grid md:grid-cols-2 gap-2'>{img_items or '<div class="text-slate-400 text-sm">No uploads yet</div>'}</div>
  </div>
</div>
<script>
document.getElementById('completeForm').addEventListener('submit', async (e)=>{{
  e.preventDefault(); const fd=new FormData(e.target);
  const res=await fetch('/upload/{token}/complete', {{method:'POST', body:fd}});
  const data=await res.json(); document.getElementById('out').textContent=JSON.stringify(data,null,2);
  if(data.ok) setTimeout(()=>location.reload(), 700);
}});
</script></body></html>""")
