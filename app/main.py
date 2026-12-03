from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone

import httpx
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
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
from app.schema import LEGAL_DOC_TYPES, get_field_specs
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
from app.validators import merge_validated, validate_slots
from app.workflow import log_event

_SENDER_LOCKS: dict[str, asyncio.Lock] = {}
_SENDER_LOCKS_GUARD = asyncio.Lock()


async def _sender_lock(sender: str) -> asyncio.Lock:
    async with _SENDER_LOCKS_GUARD:
        lock = _SENDER_LOCKS.get(sender)
        if lock is None:
            lock = asyncio.Lock()
            _SENDER_LOCKS[sender] = lock
        return lock


async def _ensure_processed_messages_table() -> None:
    async with dbmod.engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS processed_messages (
                message_id TEXT PRIMARY KEY,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """))


async def _claim_message_id(message_id: str) -> bool:
    if not message_id:
        return True
    async with dbmod.engine.begin() as conn:
        result = await conn.execute(
            text("INSERT OR IGNORE INTO processed_messages (message_id) VALUES (:mid)"),
            {"mid": message_id},
        )
        # sqlite: rowcount 1 inserted, 0 ignored
        return bool(getattr(result, "rowcount", 0))

app = FastAPI(title="Beowned Seller Onboarding AI", version="0.1.0")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


async def _imap_poll_loop() -> None:
    settings = get_settings()
    if not (settings.imap_host and settings.email_address and settings.email_app_password):
        return
    import imaplib
    import email as pyemail
    import email.utils as email_utils
    allowed_test_email = "hsinghjatin@gmail.com"
    seen: set[str] = set()
    while True:
        try:
            def _poll():
                msgs = []
                M = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
                M.login(settings.email_address, settings.email_app_password)
                M.select("INBOX")
                typ, data = M.search(None, "UNSEEN")
                for num in (data[0].split() if data and data[0] else [])[-10:]:
                    typ, msg_data = M.fetch(num, "(RFC822)")
                    if typ != "OK" or not msg_data:
                        continue
                    raw = msg_data[0][1]
                    em = pyemail.message_from_bytes(raw)
                    msg_id = str(em.get("Message-ID") or num.decode())
                    if msg_id in seen:
                        continue
                    seen.add(msg_id)
                    frm = str(email_utils.parseaddr(em.get("From", ""))[1] or em.get("From", ""))
                    subj = str(em.get("Subject", ""))
                    body = ""
                    if em.is_multipart():
                        for part in em.walk():
                            if part.get_content_type() == "text/plain":
                                body = (part.get_payload(decode=True) or b"").decode(errors="ignore")
                                break
                    else:
                        body = (em.get_payload(decode=True) or b"").decode(errors="ignore")
                    msgs.append({"from": frm, "subject": subj, "text": (body or subj)[:2000], "message_id": msg_id})
                M.logout()
                return msgs
            msgs = await asyncio.to_thread(_poll)
            for m in msgs:
                try:
                    frm = str(m.get("from") or "").strip().lower()
                    if frm != allowed_test_email:
                        continue
                    async with dbmod.SessionLocal() as db:
                        event = await EmailAdapter().receive(m)
                        event.metadata = {**(event.metadata or {}), "skip_auto_followup": True}
                        result = await process_event(db, event)
                        reply = str(result.get("reply") or "").strip()
                        if reply:
                            await EmailAdapter().send(OutgoingResponse(
                                text=reply,
                                channel="email",
                                to=allowed_test_email,
                                metadata={"subject": f"Re: {m.get('subject') or 'Beowned Property Listing'}"},
                            ))
                except Exception as e:
                    print(f"[imap] msg error: {e}")
        except Exception as e:
            print(f"[imap] poll error: {e}")
        await asyncio.sleep(max(15, int(get_settings().email_poll_seconds or 60)))


@app.on_event("startup")
async def on_startup() -> None:
    await init_db()
    await _ensure_processed_messages_table()
    try:
        asyncio.create_task(_imap_poll_loop())
    except Exception:
        pass


@app.get("/", response_class=HTMLResponse)
async def index() -> Any:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/health", include_in_schema=False)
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


def _resume_links(prop_id: str | None, seller_id: str | None = None, channel: str | None = None) -> dict[str, str | None]:
    if not prop_id:
        return {"draft_url": None, "upload_url": None}
    settings = get_settings()
    upload_url = build_magic_upload_url(prop_id, seller_id=seller_id, channel=channel)
    # draft view uses same token for prototype convenience
    token = upload_url.rsplit("/", 1)[-1]
    draft_url = f"{settings.base_url.rstrip('/')}/draft/{prop_id}?token={token}"
    return {"draft_url": draft_url, "upload_url": upload_url}


def _normalize_contact(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if "@" in raw:
        local = raw.split("@", 1)[0]
        # WhatsApp JID like 911234567890@s.whatsapp.net - treat as phone if numeric
        digits = "".join(ch for ch in local if ch.isdigit())
        if digits:
            return digits[-10:] if len(digits) >= 10 else digits
        return raw
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else raw


def _resolve_seller_identity(event: IncomingEvent) -> dict[str, Any]:
    settings = get_settings()
    raw_sender = str(event.sender_id or "").strip()
    norm = _normalize_contact(raw_sender)
    email_norm = raw_sender.lower() if "@" in raw_sender else ""
    demo_phone = _normalize_contact(settings.demo_seller_phone)
    demo_email = (settings.demo_seller_email or "").strip().lower()
    is_demo = bool(settings.demo_seller_mode) and (
        (demo_phone and norm == demo_phone)
        or (demo_email and email_norm == demo_email)
        or (event.channel == "web")
    )
    if is_demo:
        return {
            "seller_id": settings.demo_seller_id,
            "seller_name": settings.demo_seller_name,
            "seller_phone": settings.demo_seller_phone,
            "seller_email": settings.demo_seller_email,
            "is_demo": True,
        }
    return {
        "seller_id": raw_sender or f"anon-{event.channel}",
        "seller_name": "",
        "seller_phone": raw_sender if norm else "",
        "seller_email": raw_sender if email_norm else "",
        "is_demo": False,
    }


def _draft_summary_text(draft: dict, channel: str = "whatsapp") -> str:
    summary = build_completion_summary(draft)
    links = _resume_links(draft.get("prop_id"), seller_id=draft.get("seller_id"), channel=draft.get("channel"))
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


async def _get_or_create_draft(db: AsyncSession, sender_id: str, channel: str, draft_id: str | None = None, prop_id: str | None = None, identity: dict[str, Any] | None = None) -> tuple[ListingDraft, bool]:
    identity = identity or {"seller_id": sender_id}
    canonical_seller = str(identity.get("seller_id") or sender_id)
    draft = None
    if draft_id:
        res = await db.execute(select(ListingDraft).where(ListingDraft.id == draft_id))
        draft = res.scalar_one_or_none()
    if not draft and prop_id:
        res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
        draft = res.scalar_one_or_none()
    if not draft:
        # Demo/logged-in seller: reuse active draft across channels for same identity
        res = await db.execute(
            select(ListingDraft)
            .where(ListingDraft.seller_id == canonical_seller)
            .order_by(ListingDraft.updated_at.desc())
            .limit(5)
        )
        candidates = res.scalars().all()
        for c in candidates:
            if c.status not in {"declined", "abandoned"}:
                draft = c
                break
        # do not reuse abandoned/declined drafts; start fresh instead
    created = False
    if not draft:
        data = {
            "seller_identity": canonical_seller,
            "seller_name": identity.get("seller_name", ""),
            "seller_phone": identity.get("seller_phone", ""),
            "seller_email": identity.get("seller_email", ""),
            "intake_channels": [channel],
            "source_channel": channel,
        }
        draft = ListingDraft(owner_user_id=canonical_seller, seller_id=canonical_seller, channel=channel, data=data, admin_flags=[], validation_errors=[], visibility="PRIVATE")
        db.add(draft)
        await db.flush()
        created = True
        await log_event(db, draft_id=draft.id, event_type="draft_created", channel=channel, detail={"seller_id": canonical_seller, "source_channel": channel, "owner_user_id": canonical_seller})
        try:
            db.add(dbmod.OnboardingEvent(user_id=canonical_seller, prop_id=draft.prop_id, draft_id=draft.id, channel=channel, event_type="session_started", detail={"source_channel": channel}))
        except Exception:
            pass
    else:
        # track cross-channel intake
        data = dict(draft.data or {})
        channels = list(data.get("intake_channels") or [])
        if channel not in channels:
            channels.append(channel)
        data["intake_channels"] = channels
        data["last_intake_channel"] = channel
        data.setdefault("source_channel", draft.channel)
        data["seller_identity"] = canonical_seller
        if identity.get("seller_name"): data["seller_name"] = identity.get("seller_name")
        if identity.get("seller_phone"): data["seller_phone"] = identity.get("seller_phone")
        if identity.get("seller_email"): data["seller_email"] = identity.get("seller_email")
        draft.data = data
    return draft, created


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
    raw = (text or "")
    # ignore quoted reply lines to avoid false positives from email threads
    raw = "\n".join([ln for ln in raw.splitlines() if not ln.strip().startswith(">")])
    low = raw.lower()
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
    settings = get_settings()
    if channel in {"whatsapp", "sms"} and not settings.is_test_number_allowed(to):
        result = {"ok": False, "skipped": True, "reason": "test_number_not_allowed", "channel": channel, "to": to}
        await log_event(db, draft_id=draft.id, event_type="handoff_blocked", channel=channel, detail=result)
        return result
    draft_dict = _draft_to_dict(draft)
    text = _draft_summary_text(draft_dict, channel="whatsapp" if channel in {"whatsapp","web","email"} else "sms")
    links = _resume_links(draft.prop_id, seller_id=draft.seller_id, channel=draft.channel)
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
  async with dbmod.db_write_lock():
      identity = _resolve_seller_identity(event)
      canonical_seller = identity["seller_id"]
      # snapshot before any mutation (Req 3: greeting must not change any field)
      _pre = await db.execute(select(ListingDraft).where(ListingDraft.seller_id == canonical_seller, ListingDraft.channel == event.channel).order_by(ListingDraft.updated_at.desc()).limit(1))
      _pre_draft = _pre.scalars().first()
      _pre_snapshot = None
      if _pre_draft:
          _pre_snapshot = {
              "data": json.loads(json.dumps(_pre_draft.data or {})),
              "property_type": _pre_draft.property_type,
              "stage": _pre_draft.stage,
              "sub_state": _pre_draft.sub_state,
              "status": _pre_draft.status,
              "completion_pct": _pre_draft.completion_pct,
          }
      draft, draft_created = await _get_or_create_draft(db, event.sender_id, event.channel, prop_id=event.prop_id, identity=identity)
      if draft_created or _pre_snapshot is None:
          _draft_snapshot = {
              "data": json.loads(json.dumps(draft.data or {})),
              "property_type": draft.property_type,
              "stage": draft.stage,
              "sub_state": draft.sub_state,
              "status": draft.status,
              "completion_pct": draft.completion_pct,
          }
      else:
          _draft_snapshot = _pre_snapshot
      # Mint PROP-ID on turn 1 so magic link is always available immediately
      if not draft.prop_id:
          import random as _random
          for _ in range(10):
              candidate = f"PROP-{_random.randint(100000, 999999)}"
              exists = (await db.execute(select(ListingDraft).where(ListingDraft.prop_id == candidate))).scalar_one_or_none()
              if not exists:
                  draft.prop_id = candidate
                  break
          if draft.prop_id:
              await log_event(db, draft_id=draft.id, event_type="prop_id_minted", channel=event.channel, detail={"prop_id": draft.prop_id, "turn": "first"})
      # For demo/logged-in seller, keep sender as canonical identity but preserve raw in metadata
      raw_sender = event.sender_id
      event.metadata = {**(event.metadata or {}), "raw_sender": raw_sender, "seller_identity": canonical_seller}
      msg = ConversationMessage(draft_id=draft.id, channel=event.channel, direction="inbound", sender=raw_sender, text=event.text, payload=event.metadata or {})
      db.add(msg)
      await log_event(db, draft_id=draft.id, event_type="message_inbound", channel=event.channel, detail={"text": event.text, "event_id": event.event_id, "seller_identity": canonical_seller})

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
      no_new_info = False
      assistant_reply_locked = False
      locked_reply = ""
      _llm_reply = ""
      _llm_fallback = True

      # Explicit link request (only when user asks)
      link_req = (event.text or "").strip().lower()
      wants_link = any(k in link_req for k in ["send link", "share link", "draft link", "give me the link", "send me the link", "give the link", "give link", "give me", "link please", "share the draft", "link do", "link bhejo", "send me link", "send the link"])
      if wants_link and draft.prop_id:
          summary_now_req = build_completion_summary(draft_dict)
          chat_missing_req = summary_now_req.get("chat_missing") or []
          link_now = (_resume_links(draft.prop_id, seller_id=draft.seller_id, channel=draft.channel) or {}).get("draft_url")
          if chat_missing_req:
              nxt = (chat_missing_req[0].get("label") or chat_missing_req[0].get("name") or "a detail").strip()
              assistant_reply = f"I’ll share your draft link once we’ve got the key details in place. For now, could you share your {nxt.lower()}?"
          elif link_now:
              assistant_reply = "Here’s your Beowned draft link. You can review/edit everything there and complete the remaining steps (photos, 5 required legal docs, and any final details) before going live.\n\nDraft link: " + link_now
          else:
              assistant_reply = "I’m getting your draft link ready - just one more detail and I’ll send it over."
          assistant_reply_locked = True
          locked_reply = assistant_reply

      # Channel switch / handoff request
      requested_channel = _detect_handoff_channel(event.text)
      handoff_result = None
      if requested_channel:
          data = dict(draft.data or {})
          data["preferred_handoff_channel"] = requested_channel
          draft.data = data
          draft_dict["data"] = data
          await log_event(db, draft_id=draft.id, event_type="preferred_handoff_channel_set", channel=event.channel, detail={"preferred_handoff_channel": requested_channel})
          _s = build_completion_summary(_draft_to_dict(draft))
          chat_missing_req = _s.get("chat_missing") or []
          consent_ok = bool(getattr(draft, "fee_consent", False)) and bool(getattr(draft, "tc_consent", False))
          if chat_missing_req or not consent_ok:
              if chat_missing_req:
                  nxt = (chat_missing_req[0].get("label") or chat_missing_req[0].get("name") or "a detail").strip()
                  assistant_reply = f"I can send your draft link via {requested_channel.title()} once we’ve collected the key details and you’ve confirmed the fees and Terms & Conditions. Right now, could you share your {nxt.lower()}?"
              else:
                  assistant_reply = f"I can send your draft link via {requested_channel.title()} once you explicitly confirm the Beowned fees and Terms & Conditions with a clear YES. Do you agree to proceed?"
              handoff_result = {"ok": False, "skipped": True, "reason": "gated_missing_or_consent", "channel": requested_channel}
          elif draft.prop_id:
              handoff_result = await _dispatch_handoff(db, draft, requested_channel, event.sender_id)
              assistant_reply = f"Got it — I’ll send your draft summary and secure upload/resume link via {requested_channel.title()}. You can continue here anytime."
          else:
              assistant_reply = f"I can send it via {requested_channel.title()} as soon as your draft is ready."
          assistant_reply_locked = True
          locked_reply = assistant_reply

      # Draft meta query - bypass LLM
      if not assistant_reply_locked:
          ql_meta = (event.text or "").strip().lower()
          if any(k in ql_meta for k in ["what is missing", "missing items", "what's missing", "what is remaining", "what's remaining", "what is left", "what's left", "kitna baki", "show my details", "draft status"]):
              missing = get_next_missing_fields(_draft_to_dict(draft), max_questions=10)
              missing_txt = ", ".join([m.get("label", m.get("name", "")) for m in missing]) if missing else "nothing required right now"
              _s = build_completion_summary(_draft_to_dict(draft))
              pct = _s.get("chat_pct", _s.get("completion_pct", 0))
              assistant_reply = f"Draft {draft.prop_id or 'in progress'} is {pct}% complete.\nStill needed: {missing_txt}."
              assistant_reply_locked = True
              locked_reply = assistant_reply

      pure_greeting = False
      if draft_dict.get("sub_state") == "AWAITING_INTEREST" or draft_dict.get("status") == "awaiting_interest":
          draft_dict = handle_interest_message(draft_dict, event.text, event.channel)
          await log_event(db, draft_id=draft.id, event_type="interest_response", channel=event.channel, detail=draft_dict.get("interest_event", {}))
          if draft_dict.get("status") == "declined":
              assistant_reply = INTEREST_DECLINE_REPLY
          elif draft_dict.get("sub_state") == "AWAITING_INTEREST":
              q = (event.text or "").strip().lower()
              basic = None
              if any(k in q for k in ["what is beowned", "who are you", "what do you do", "how does this work", "how it works"]):
                  basic = "Beowned helps sellers list properties easily. I can collect your property details, create a draft listing, and guide you to complete it."
              elif any(k in q for k in ["fee", "charge", "cost", "price to list", "commission"]):
                  basic = "Beowned's listing process includes a Platform Fee (₹17,900) and a Legal & Documentation Fee (₹27,900), disclosed before final consent."
              elif any(k in q for k in ["safe", "secure", "privacy", "data"]):
                  basic = "Your details are used only to create and manage your property listing draft. You can continue securely via your draft link."
              elif any(k in q for k in ["help", "what can you", "assist", "support"]):
                  basic = "I can help you list your property on Beowned by collecting details like property type, location, specs, pricing, and documents."
              if basic:
                  assistant_reply = f"{basic}\n\nTo get started quickly, share your property type, city, locality/society, and BHK/config — or reply NO if you're not interested."
              else:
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
          prev_q = ""
          try:
              prev = (await db.execute(select(ConversationMessage).where(ConversationMessage.draft_id == draft.id, ConversationMessage.direction == "outbound").order_by(ConversationMessage.created_at.desc()).limit(1))).scalar_one_or_none()
              prev_q = (prev.text or "") if prev else ""
          except Exception:
              prev_q = ""
          tnorm = (event.text or "").strip().lower()
          prev_low = (prev_q or "").lower()
          # Req 3: pure greetings never change any field and never reset draft
          pure_greeting = tnorm in {"hi","hello","hey","hii","hiii","namaste","good morning","good afternoon","good evening","yo"} or bool(re.fullmatch(r"(hi+|hello+|hey+)[!. ,]*", tnorm))
          if pure_greeting:
              extraction = {"extracted_slots": {}, "assistant_reply": "", "provider": "greeting_guard", "fallback_used": False}
              pre_slots = {}
              llm_slots = {}
              slots = {}
              msg.extracted_slots = {}
              no_new_info = True
          else:
              pre_slots = {}
              data_now = dict(draft_dict.get("data") or {})
              last_asked = str(data_now.get("_last_asked_field") or "")
              # frustration / loop-breaker signals
              frustration_kw = any(k in tnorm for k in ["wtf", "same question", "again and again", "you already asked", "stop asking", "asked this", "why again"])
              ask_counts = dict(data_now.get("_ask_counts") or {})
              if last_asked:
                  ask_counts[last_asked] = int(ask_counts.get(last_asked, 0)) + 1
              data_now["_ask_counts"] = ask_counts
              data_now["_frustration_detected"] = bool(frustration_kw)
              draft_dict["data"] = data_now

              # Context-aware short replies bound to last asked field
              yn_yes = tnorm in {"yes","y","yeah","yep","yup","haan","ha","ji","han","sure","of course","ok","okay"}
              yn_no = tnorm in {"no","n","nope","nah","nahi","not me","none"}
              if "are you the owner" in prev_low or last_asked == "is_owner":
                  if yn_yes or tnorm.startswith("yes"):
                      pre_slots["is_owner"] = True
                  elif yn_no or tnorm.startswith("no"):
                      pre_slots["is_owner"] = False
              if last_asked == "negotiable":
                  if yn_yes or tnorm in {"negotiable"}:
                      pre_slots["negotiable"] = True
                  elif yn_no or any(k in tnorm for k in ["non negotiable","non-negotiable","fixed","not negotiable"]):
                      pre_slots["negotiable"] = False
              if last_asked == "power_backup":
                  pb = tnorm.replace("powe","power").strip()
                  if pb in {"yes","y","full","available","full backup","haan","ha"}:
                      pre_slots["power_backup"] = "Available" if (draft_dict.get("property_type") in {"Shop","Office"}) else "Full"
                  elif pb in {"partial","inverter","partial backup"}:
                      pre_slots["power_backup"] = "Partial"
                  elif pb in {"no","n","none","not available","no backup"}:
                      pre_slots["power_backup"] = "Not Available" if (draft_dict.get("property_type") in {"Shop","Office"}) else "None"
              if last_asked == "gas_pipeline":
                  if yn_yes: pre_slots["gas_pipeline"] = True
                  elif yn_no: pre_slots["gas_pipeline"] = False
              if last_asked == "parking":
                  if yn_no or "no parking" in tnorm: pre_slots["parking"] = "None"
                  elif yn_yes: pre_slots["parking"] = "1"
                  elif tnorm in {"1","2","3","3+"}: pre_slots["parking"] = "3+" if tnorm in {"3","3+"} else tnorm
              if last_asked == "included_furnishings":
                  if any(k in tnorm for k in ["fully furnished","full furnished","all furnished","standard full furnishing","everything"]):
                      pre_slots["included_furnishings"] = ["Beds","Wardrobes","Sofa","Dining Table","AC","Fridge","Washing Machine","TV","Modular Kitchen","Geyser"]
              if last_asked == "property_type":
                  pt_map = {"flat":"Apartment/Flat","apartment":"Apartment/Flat","apartment/flat":"Apartment/Flat","villa":"Villa/Bungalow","bungalow":"Villa/Bungalow","row house":"Row House","shop":"Shop","office":"Office"}
                  if tnorm in pt_map: pre_slots["property_type"] = pt_map[tnorm]

              extraction = await extract_slots(db, draft_id=draft.id, text=event.text, draft_data=draft_dict["data"], property_type=draft_dict.get("property_type"), previous_question=prev_q, channel=event.channel, db_session_factory=dbmod.SessionLocal)
          llm_slots = dict(extraction.get("extracted_slots") or {})
          # never accept voice fee consent from transcript
          if event.channel in {"bolna", "voice"}:
              llm_slots.pop("fee_consent", None)
              llm_slots.pop("tc_consent", None)
          slots = {**llm_slots, **pre_slots}
          msg.extracted_slots = slots
          if slots:
              if event.channel in {"bolna", "voice"}:
                  draft_dict = apply_updates(draft_dict, slots, source="llm")
                  applied = draft_dict.get("applied_updates") or {}
                  await log_event(db, draft_id=draft.id, event_type="slots_extracted", channel=event.channel, detail={"slots": slots, "applied": applied, "provider": extraction.get("provider"), "fallback_used": extraction.get("fallback_used", False)})
                  if not applied and not draft_created and draft.prop_id:
                      no_new_info = True
              else:
                  ev_map = extraction.get("evidence") or extraction.get("slot_evidence") or {}
                  conf_map = extraction.get("confidence") or extraction.get("slot_confidence") or {}
                  v_llm = validate_slots(slots=llm_slots, message=event.text, property_type=draft_dict.get("property_type"), evidence=ev_map, confidence=conf_map, source="llm")
                  v_pre = validate_slots(slots=pre_slots, message=event.text, property_type=draft_dict.get("property_type"), evidence={k: event.text for k in pre_slots}, source="system")
                  accepted = {**v_llm.accepted, **v_pre.accepted}
                  rejected = {**v_llm.rejected, **v_pre.rejected}
                  needs_confirm = {**v_llm.needs_confirm, **v_pre.needs_confirm}
                  if rejected:
                      await log_event(db, draft_id=draft.id, event_type="slots_rejected", channel=event.channel, detail={"rejected": {k: {"value": d.value, "reason": d.reason, "confidence": d.confidence} for k, d in rejected.items()}})
                  if needs_confirm:
                      await log_event(db, draft_id=draft.id, event_type="slots_needs_confirm", channel=event.channel, detail={"needs_confirm": {k: {"value": d.value, "reason": d.reason, "confidence": d.confidence} for k, d in needs_confirm.items()}})

                  dd = draft_dict
                  merged_data, applied = merge_validated(dict(dd.get("data") or {}), accepted)
                  if accepted:
                      dd["data"] = merged_data
                      if dd["data"].get("property_type"):
                          dd["property_type"] = dd["data"]["property_type"]
                  else:
                      applied = {}
                  dd["applied_updates"] = applied
                  dd["rejected_updates"] = {k: d.reason for k, d in rejected.items()}
                  dd["needs_confirm_updates"] = {k: {"value": d.value, "reason": d.reason} for k, d in needs_confirm.items()}
                  draft_dict = dd

                  await log_event(db, draft_id=draft.id, event_type="slots_extracted", channel=event.channel, detail={"slots": slots, "accepted": list(accepted.keys()), "rejected": list(rejected.keys()), "applied": applied, "provider": extraction.get("provider"), "fallback_used": extraction.get("fallback_used", False)})
                  if accepted and applied:
                      await log_event(db, draft_id=draft.id, event_type="slots_applied", channel=event.channel, detail={"applied": applied})
                  if not applied and not draft_created and draft.prop_id:
                      no_new_info = True
          elif not draft_created and draft.prop_id:
              # no slots extracted from message; if it's just a repeat/greeting on existing draft
              if (event.text or "").strip():
                  no_new_info = True
          # Capture LLM reply for agent_bridge; deterministic builder is fallback/safety net.
          _llm_reply = (extraction.get("assistant_reply") or "").strip() if isinstance(extraction, dict) else ""
          _llm_fallback = bool(extraction.get("fallback_used")) if isinstance(extraction, dict) else True
          assistant_reply = ""

      if pure_greeting:
          # Req 3: never change any field and never reset the draft
          draft_dict["data"] = json.loads(json.dumps(_draft_snapshot["data"]))
          draft_dict["property_type"] = _draft_snapshot["property_type"]
          draft_dict["stage"] = _draft_snapshot["stage"]
          draft_dict["sub_state"] = _draft_snapshot["sub_state"]
          draft_dict["status"] = _draft_snapshot["status"]
          draft_dict["completion_pct"] = _draft_snapshot["completion_pct"]
          draft_dict["applied_updates"] = {}
          draft_dict["rejected_updates"] = {}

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
              missing_fields = get_next_missing_fields(_draft_to_dict(draft), max_questions=3)
              missing = [f["label"] for f in missing_fields]
              if missing_fields:
                  draft_dict.setdefault("data", {})["_last_asked_field"] = missing_fields[0].get("name")
              summary_now = build_completion_summary(_draft_to_dict(draft))
              link_now = (_resume_links(draft.prop_id, seller_id=draft.seller_id, channel=draft.channel) or {}).get("draft_url")
              link_text = f" You can manually edit/update your draft here to go live: {link_now}" if link_now else ""
              ql = (event.text or "").strip().lower()

              def _fmt_missing(items: list[str]) -> str:
                  hints = {
                      "Property Type": "Property Type (Apartment/Flat, Villa/Bungalow, Row House, Shop, or Office)",
                      "City": "City",
                      "Locality/Area": "Locality/Area",
                      "Society/Project Name": "Society/Project Name",
                      "Unit/Flat/Office Number": "Unit/Flat/Office Number",
                      "Pincode": "Pincode",
                      "BHK/Configuration": "BHK/Configuration (1BHK, 2BHK, 3BHK, etc.)",
                      "Bedrooms": "Bedrooms",
                      "Bathrooms": "Bathrooms",
                      "Balconies": "Balconies",
                      "Carpet Area (sq ft)": "Carpet Area in sq ft",
                      "Built-up Area (sq ft)": "Built-up Area in sq ft",
                      "Furnishing": "Furnishing (Furnished, Semi-furnished, or Unfurnished)",
                      "Parking Available": "Parking Available (Yes/No)",
                      "Asking Price": "Asking Price",
                      "Price Negotiable": "Price Negotiable (Yes/No)",
                      "Are you the owner?": "Are you the owner? (Yes/No)",
                  }
                  return ", ".join(hints.get(x, x) for x in items)

              is_greeting = ql in {"hi", "hello", "hey", "hii", "hiii", "namaste", "good morning", "good afternoon", "good evening", "yo"} or ql.startswith("hi ") or ql.startswith("hello ")
              if is_greeting and draft.status not in {"declined"}:
                  nxt = missing[0] if missing else "property details"
                  assistant_reply = f"Hey! I’m here to help you list your property on Beowned. What’s the {nxt.lower()}?"
                  # skip the rest of fallback construction below by setting a flag-like flow; handled by assistant_reply being set

              if not assistant_reply or pure_greeting:
                  # Req 1,3,4,6: deterministic reply construction
                  summary_now = build_completion_summary(_draft_to_dict(draft))
                  chat_missing = summary_now.get("chat_missing") or []
                  manual_remaining = summary_now.get("manual_remaining") or []
                  cm_labels = [m.get("label", m.get("name", "")) for m in chat_missing]
                  mr_labels = [m.get("label", m.get("name", "")) for m in manual_remaining]
                  missing_txt = _fmt_missing(cm_labels) if cm_labels else (_fmt_missing(mr_labels) if mr_labels else "none right now")

                  applied = dict(draft_dict.get("applied_updates") or {})
                  saved_keys = [k for k in applied.keys() if applied.get(k) is not None]
                  saved_txt = ""
                  if saved_keys:
                      label_map = {f.name: f.label for f in get_field_specs(draft_dict.get("property_type") or draft.property_type)}
                      saved_labels = [label_map.get(k, k.replace("_", " ").title()) for k in saved_keys]
                      saved_txt = "Saved: " + ", ".join(saved_labels) + " ✅"

                  progress_pct = int(round(float(summary_now.get("chat_pct", summary_now.get("completion_pct", 0)) or 0)))

                  def _one_question() -> str:
                      if cm_labels:
                          return f"What is your {cm_labels[0]}?"
                      return "You can review or update your details on the draft page."

                  needs_confirm = dict(draft_dict.get("needs_confirm_updates") or {})
                  clarify_q = ""
                  if needs_confirm and not pure_greeting:
                      fn = next(iter(needs_confirm.keys()))
                      label_map = {f.name: f.label for f in get_field_specs(draft_dict.get("property_type") or draft.property_type)}
                      f_label = label_map.get(fn, fn.replace("_", " ").title())
                      clarify_q = f"Just to confirm — what is your {f_label}? Please reply with that value only."

                  # Loop-breaker / frustration escape
                  data_now = dict(draft_dict.get("data") or {})
                  ask_counts = dict(data_now.get("_ask_counts") or {})
                  last_asked = str(data_now.get("_last_asked_field") or "")
                  repeat_n = int(ask_counts.get(last_asked, 0)) if last_asked else 0
                  frustrated = bool(data_now.get("_frustration_detected"))
                  if (repeat_n >= 3 or frustrated) and cm_labels and not pure_greeting:
                      # skip stuck field for now, ask next one
                      cm_labels2 = [x for x in cm_labels if x != cm_labels[0]] if len(cm_labels) > 1 else cm_labels
                      if len(cm_labels2) != len(cm_labels):
                          nxt = cm_labels2[0] if cm_labels2 else None
                          assistant_reply = (
                              ((saved_txt + " ") if saved_txt else "")
                              + (f"No worries, we can skip that for now. What’s the {nxt.lower()}?" if nxt else "No worries, we can skip that for now. You can review the remaining details on your draft page.")
                          ).strip()
                          draft_dict.setdefault("data", {})["_skip_reply_override"] = assistant_reply
                      else:
                          draft_dict.setdefault("data", {})["_skip_reply_override"] = (
                              ((saved_txt + " ") if saved_txt else "")
                              + f"I’m having trouble catching that. Could you share your {cm_labels[0].lower()}?"
                          ).strip()

                  if pure_greeting:
                      assistant_reply = (
                          f"Hey! I can pick up where we left off."
                          + (f" {saved_txt}" if saved_txt else "")
                          + f" {_one_question()}"
                      ).strip()
                  elif draft.status == "duplicate_review":
                      assistant_reply = (
                          "Thanks. We found potential duplicate listings similar to your property. Our team will review it shortly."
                          + (f"\nDraft link: {link_now}" if (link_now and not cm_labels) else "")
                          + (f"\nStill needed: {missing_txt}." if (cm_labels or mr_labels) else "")
                      ).strip()
                  elif draft.status == "pending_human_review":
                      if not cm_labels and link_now:
                          assistant_reply = "All required chat details are complete. Your pre-filled Beowned draft is ready.\n\nDraft link: " + link_now
                      else:
                          assistant_reply = (
                              "All required details are complete. Your pre-filled Beowned draft is ready."
                              + (f"\n\nDraft link: {link_now}" if link_now else "")
                              + ("\n\nI can share the draft link when you’re ready - would you like it here on WhatsApp, or should I keep it for later?" if not link_now else "")
                          ).strip()
                  elif not cm_labels and mr_labels:
                      assistant_reply = (
                          (saved_txt + "\n\n") if saved_txt else ""
                      ) + (
                          "All required chat details are complete. I’ve filled your Beowned draft with the latest details you shared."
                          + (f"\n\nDraft link: {link_now}" if link_now else "")
                          + "\n\nPlease use this link to complete the remaining steps in the manual flow: add/update property details in the listing card, upload photos/video, and complete document verification."
                          + "\nRemaining now: " + _fmt_missing(mr_labels) + "."
                      ).strip()
                  elif not cm_labels and not mr_labels and link_now:
                      assistant_reply = ((saved_txt + "\n\n") if saved_txt else "") + "Your pre-filled Beowned draft is ready.\n\nDraft link: " + link_now
                  else:
                      nxt_q = clarify_q or _one_question()
                      assistant_reply = (
                          ((saved_txt + " ") if saved_txt else "") + nxt_q
                      ).strip()
                  _skip_override = (draft_dict.get("data") or {}).pop("_skip_reply_override", None)
                  if _skip_override and not pure_greeting:
                      assistant_reply = _skip_override

      # Prefer agent_bridge LLM reply - no generic/checklist replies when LLM responded.
      if (not assistant_reply_locked) and _llm_reply and not _llm_fallback:
          if draft.status in {"collecting_details", "awaiting_interest", "awaiting_fee_consent"}:
              assistant_reply = _llm_reply

      draft_dict_out = _draft_to_dict(draft)
      summary = build_completion_summary(draft_dict_out)
      links = _resume_links(draft.prop_id, seller_id=draft.seller_id, channel=draft.channel)
      # Mandatory: once all required chat details + fee/T&C consent are complete, share draft link.
      try:
          chat_missing_now = (summary.get("chat_missing") or [])
          fee_ok = bool(draft.fee_consent) and bool(draft.tc_consent)
          ddata = dict(draft.data or {})
          fee_ok = fee_ok or (bool(ddata.get("fee_consent")) and bool(ddata.get("tc_consent")))
          link_now_final = (links or {}).get("draft_url")
          if (not chat_missing_now) and fee_ok and link_now_final and ("http" not in (assistant_reply or "")):
              assistant_reply = (assistant_reply.rstrip() + "\n\nHere’s your Beowned draft link: " + link_now_final + "\nPlease complete the remaining steps there (photos, 5 required legal docs, and final review) before going live.").strip()
      except Exception:
          pass

      out_msg = ConversationMessage(draft_id=draft.id, channel=event.channel, direction="outbound", sender="assistant", text=assistant_reply, payload={"extraction": extraction})
      db.add(out_msg)
      await log_event(db, draft_id=draft.id, event_type="message_outbound", channel=event.channel, detail={"text": assistant_reply})
      await db.commit()
      await db.refresh(draft)

      draft_dict_out = _draft_to_dict(draft)
      summary = build_completion_summary(draft_dict_out)
      links = _resume_links(draft.prop_id, seller_id=draft.seller_id, channel=draft.channel)

      # Channel follow-ups: WhatsApp/SMS get summary + score + resume/upload link
      followups = {}
      try:
          if event.channel in {"whatsapp", "sms"} and draft.prop_id and not (event.metadata or {}).get("skip_auto_followup"):
              settings = get_settings()
              if not settings.is_test_number_allowed(event.sender_id):
                  followups[event.channel] = {"ok": False, "skipped": True, "reason": "test_number_not_allowed"}
              else:
                  text = _draft_summary_text(draft_dict_out, channel=event.channel)
                  adapter = WhatsAppAdapter() if event.channel == "whatsapp" else SMSAdapter()
                  followups[event.channel] = await adapter.send(OutgoingResponse(text=text, channel=event.channel, to=event.sender_id))
          # Bolna post-call: preferred channel, default WA-AKG + TextBee SMS fallback
          if event.channel == "bolna" and draft.prop_id:
              pref = (draft_dict_out.get("data") or {}).get("preferred_handoff_channel")
              targets = [pref] if pref in {"whatsapp","sms","web"} else ["whatsapp","sms"]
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
          "draft_state": draft_dict_out,
          "completion_pct": summary.get("completion_pct", draft_dict_out.get("completion_pct", 0)),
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
    if draft.seller_id and not getattr(draft, "owner_user_id", ""):
        draft.owner_user_id = draft.seller_id
    draft.visibility = "PUBLIC" if draft.status == "approved" else "PRIVATE"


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


@app.post("/api/flow/restart")
async def restart_flow(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    payload = await request.json()
    sender_id = str(payload.get("sender_id") or "").strip()
    also_numbers = payload.get("also_numbers") or []
    sender_ids = [s for s in [sender_id, *[str(x).strip() for x in also_numbers]] if s]
    if not sender_ids:
        raise HTTPException(status_code=400, detail="sender_id_required")

    # Safety: only allow resetting demo/test senders or allowed test numbers
    settings = get_settings()
    allowed = {str(sender_id).strip(), "web-demo-seller"}
    allowed.update(str(x).strip() for x in (settings.allowed_test_numbers_list or []))
    allowed.update({f"{''.join(ch for ch in str(x) if ch.isdigit())}@s.whatsapp.net" for x in (settings.allowed_test_numbers_list or [])})
    for s in sender_ids:
        norm = s.split("@", 1)[0]
        norm_digits = "".join(ch for ch in norm if ch.isdigit())
        if s not in allowed and norm not in allowed and norm_digits not in {"".join(ch for ch in str(x) if ch.isdigit()) for x in (settings.allowed_test_numbers_list or [])} and s != "web-demo-seller":
            raise HTTPException(status_code=403, detail=f"restart_not_allowed_for_{s}")

    deleted = {"drafts": 0, "messages": 0}
    # Find drafts for these senders
    res = await db.execute(select(ListingDraft).where(ListingDraft.seller_id.in_(sender_ids)))
    drafts = res.scalars().all()
    draft_ids = [d.id for d in drafts]
    for d in drafts:
        await db.delete(d)
        deleted["drafts"] += 1
    # Clean related rows best-effort
    if draft_ids:
        for model, field in [(ConversationMessage, "draft_id"), (AuditLog, "draft_id"), (DocumentRecord, "draft_id"), (DuplicateMatch, "draft_id"), (LLMJob, "draft_id")]:
            try:
                rows = (await db.execute(select(model).where(getattr(model, field).in_(draft_ids)))).scalars().all()
                for r in rows:
                    await db.delete(r)
            except Exception:
                pass
    # Also clear conversation messages by sender
    try:
        rows = (await db.execute(select(ConversationMessage).where(ConversationMessage.sender_id.in_(sender_ids)))).scalars().all()
        for r in rows:
            await db.delete(r)
            deleted["messages"] += 1
    except Exception:
        pass
    await db.commit()
    return {"ok": True, "deleted": deleted, "sender_ids": sender_ids}


# --- Webhooks / channel adapters ---
async def _process_waakg_event_bg(payload: dict[str, Any]) -> None:
    wa = WhatsAppAdapter()
    try:
        event = await wa.receive(payload)
        meta = (event.metadata or {}).get("_waakg", {})
        sender = event.sender_id
        lock = await _sender_lock(sender)
        async with lock:
            async with dbmod.SessionLocal() as db:
                event.metadata = {**(event.metadata or {}), "skip_auto_followup": True}
                result = await process_event(db, event)
                reply = str(result.get("reply") or "").strip() or "Thanks! Please share your property details to continue."
                draft = result.get("draft") or {}
                try:
                    await wa.send(OutgoingResponse(text=reply, channel="whatsapp", to=sender, metadata={"draft_id": draft.get("id"), "prop_id": draft.get("prop_id")}))
                except Exception as send_err:  # noqa: BLE001
                    await log_event(db, draft_id=draft.get("id"), event_type="whatsapp_send_error", channel="whatsapp", status="error", detail={"error": str(send_err), "sender": sender})
                    await db.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[waakg-bg] error: {e}")


@app.post("/webhooks/waakg")
async def webhook_waakg(request: Request) -> dict[str, Any]:
    payload = await request.json()
    wa = WhatsAppAdapter()
    event = await wa.receive(payload)

    meta = (event.metadata or {}).get("_waakg", {})
    from_me = bool(meta.get("fromMe"))
    is_group = bool(meta.get("isGroup")) or str(event.sender_id).endswith("@g.us")
    event_type = str(meta.get("event") or payload.get("event") or "")
    sender = event.sender_id
    settings = get_settings()

    allow_self_demo = bool(from_me and settings.demo_self_chat and settings.is_test_number_allowed(sender))
    if (from_me and not allow_self_demo) or is_group:
        return {"ok": True, "ignored": True, "reason": "from_me_or_group"}
    if event_type and event_type != "message.received":
        return {"ok": True, "ignored": True, "reason": f"event_{event_type}"}
    if from_me and allow_self_demo:
        txt = (event.text or "").strip()
        bot_prefixes = ("Beowned", "Your property listing", "Thanks for sharing", "Got it. Please share", "Thanks. We found potential duplicate", "All required details")
        if txt.startswith(bot_prefixes):
            return {"ok": True, "ignored": True, "reason": "self_bot_echo"}
    if not (event.text or "").strip():
        event.text = "[User sent a non-text message]"

    if not settings.is_test_number_allowed(sender):
        return {"ok": True, "ignored": True, "reason": "test_number_not_allowed", "sender": sender}

    msg_id = str(event.event_id or payload.get("messageId") or payload.get("id") or meta.get("messageId") or meta.get("id") or "").strip()
    if msg_id:
        claimed = await _claim_message_id(msg_id)
        if not claimed:
            return {"ok": True, "ignored": True, "reason": "duplicate_message", "message_id": msg_id}

    asyncio.create_task(_process_waakg_event_bg(payload))
    return {"ok": True, "queued": True, "message_id": msg_id, "sender": sender}


async def _process_textbee_event_bg(event: IncomingEvent, idem: str) -> None:
    adapter = SMSAdapter()
    try:
        sender = event.sender_id
        lock = await _sender_lock(sender)
        async with lock:
            async with dbmod.SessionLocal() as db:
                event.metadata = {**(event.metadata or {}), "skip_auto_followup": True}
                result = await process_event(db, event)
                reply = str(result.get("reply") or "").strip() or "Thanks! Please share your property details to continue."
                draft = result.get("draft") or {}
                try:
                    await adapter.send(OutgoingResponse(text=reply, channel="sms", to=sender, metadata={"draft_id": draft.get("id"), "prop_id": draft.get("prop_id")}))
                except Exception as send_err:  # noqa: BLE001
                    await log_event(db, draft_id=draft.get("id"), event_type="sms_send_error", channel="sms", status="error", detail={"error": str(send_err), "sender": sender})
                    await db.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[textbee-bg] error: {e}")


@app.post("/webhooks/textbee")
async def webhook_textbee(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    raw = await request.body()
    settings = get_settings()
    # Verify X-Textbee-Signature if secret configured
    if settings.textbee_webhook_secret:
        import hmac, hashlib
        sig = request.headers.get("x-textbee-signature", "")
        expected = hmac.new(settings.textbee_webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, expected):
            raise HTTPException(status_code=401, detail="invalid_textbee_signature")
    payload = json.loads(raw.decode() or "{}")
    # Deduplicate by idempotencyKey/event id
    idem = str(payload.get("idempotencyKey") or payload.get("id") or "")
    if idem:
        try:
            existing = (await db.execute(select(ConversationMessage).where(ConversationMessage.channel == "sms", ConversationMessage.direction == "inbound").order_by(ConversationMessage.created_at.desc()).limit(200))).scalars().all()
            if any(str((m.payload or {}).get("idempotencyKey") or (m.payload or {}).get("id") or "") == idem for m in existing):
                return {"ok": True, "duplicate": True, "idempotencyKey": idem}
        except Exception:
            pass
    event = await SMSAdapter().receive(payload)
    if idem:
        event.event_id = idem
        event.metadata = {**(event.metadata or {}), "idempotencyKey": idem}
    asyncio.create_task(_process_textbee_event_bg(event, idem))
    return {"ok": True, "queued": True, "sender": event.sender_id}


@app.post("/webhooks/email")
async def webhook_email(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    # Block all email intake (no matter what)
    return {"ok": True, "ignored": True, "reason": "email_blocked"}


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


def _is_admin_request(request: Request) -> bool:
    settings = get_settings()
    key = request.headers.get("x-admin-key") or request.query_params.get("admin_key") or ""
    return bool(settings.app_secret and key and key == settings.app_secret)


async def _require_draft_access(request: Request, draft: ListingDraft, token: str = "") -> None:
    if _is_admin_request(request):
        return
    if draft.visibility == "PUBLIC" and draft.status == "approved":
        # public view allowed, edits still guarded elsewhere
        return
    if token:
        try:
            payload = verify_upload_token(token, prop_id=draft.prop_id)
        except ValueError as e:
            raise HTTPException(status_code=403, detail=str(e))
        token_seller = payload.get("seller_id")
        if token_seller and draft.owner_user_id and token_seller != draft.owner_user_id:
            raise HTTPException(status_code=403, detail="forbidden")
        return
    # allow logged-in same-seller in demo mode via header
    settings = get_settings()
    demo_seller = request.headers.get("x-demo-seller-id") or ""
    if settings.demo_seller_mode and demo_seller and demo_seller == draft.owner_user_id:
        return
    raise HTTPException(status_code=403, detail="forbidden")


@app.get("/api/files/{doc_id}")
async def get_file(doc_id: str, request: Request, token: str = "", db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(DocumentRecord).where(DocumentRecord.id == doc_id))
    doc = res.scalar_one_or_none()
    if not doc or not Path(doc.storage_path).exists():
        raise HTTPException(status_code=404, detail="file_not_found")
    dres = await db.execute(select(ListingDraft).where(ListingDraft.id == doc.draft_id))
    draft = dres.scalar_one_or_none()
    if draft:
        await _require_draft_access(request, draft, token=token)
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

    intake_channels = data.get("intake_channels") or [draft.channel]
    gathered_by = ", ".join([{"web":"Web Bot","whatsapp":"WhatsApp (WA-AKG)","sms":"SMS (TextBee)","email":"Email (IMAP/SMTP)","bolna":"Ananya Bolna Call","voice":"Voice"}.get(c,c) for c in intake_channels])
    missing_html = "".join([f"<li class='flex items-start gap-2'><span class='mt-1 h-2 w-2 rounded-full bg-amber-400'></span><span><span class='font-medium'>{m['label']}</span> <span class='text-slate-400 text-xs'>({m['stage']})</span></span></li>" for m in missing]) or "<li class='text-emerald-600'>All required fields complete.</li>"

    return HTMLResponse(f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Beowned Draft {prop_id}</title><script src='https://cdn.tailwindcss.com'></script>
<style>body{{font-family:Inter,ui-sans-serif,system-ui,-apple-system,sans-serif}}</style></head>
<body class='bg-slate-100 text-slate-900 min-h-screen'><div class='max-w-md mx-auto p-4 md:max-w-2xl md:p-6 space-y-4'>
  <div class='flex items-center justify-between'><a href='/' class='text-sm text-slate-500'>&lt; Back</a><div class='text-sm font-semibold tracking-tight'>beowned</div><div class='w-10'></div></div>
  <div class='text-2xl font-semibold'>Drafts in progress</div>

  <div class='bg-white rounded-2xl shadow-sm border border-slate-200 overflow-hidden'>
    <div class='p-3'>{hero_html}</div>
    <div class='px-5 pb-5 space-y-3'>
      <div class='flex items-start justify-between gap-3'>
        <div class='min-w-0'>
          <div class='text-[22px] leading-tight font-semibold truncate'>{name}</div>
          <div class='text-xs text-slate-400 font-mono mt-1'>PROP ID: {prop_id}</div>
        </div>
        <div class='text-right shrink-0'>
          <div class='text-xl font-semibold'>{price_txt}</div>
          <button onclick="document.getElementById('editor').scrollIntoView({{behavior:'smooth'}})" class='text-blue-600 text-sm font-medium'>Edit</button>
        </div>
      </div>

      <div class='flex flex-wrap gap-x-4 gap-y-1 text-sm text-slate-600'>
        <span>📍 {loc or '—'}</span><span>🏠 {bhk_txt}</span><span>📐 {sqft}</span>
      </div>

      <div class='grid grid-cols-3 text-center border-y border-slate-100 py-3 text-sm'>
        <div><div class='text-slate-400'>Status</div><div class='text-amber-600 font-medium'>{status_txt}</div></div>
        <div><div class='text-slate-400'>Views</div><div class='font-medium'>00</div></div>
        <div><div class='text-slate-400'>Saved</div><div class='font-medium'>00</div></div>
      </div>

      <div class='text-center'><button onclick="document.getElementById('details').scrollIntoView({{behavior:'smooth'}})" class='text-slate-500 text-sm'>View Details &gt;</button></div>

      <div class='bg-slate-50 border border-slate-200 rounded-xl p-4 space-y-2'>
        <div class='flex justify-between text-sm'><span class='font-medium'>Listing completion {pct}%</span><button onclick="document.getElementById('editor').scrollIntoView({{behavior:'smooth'}})" class='text-blue-600 font-medium'>Complete &gt;</button></div>
        <div class='w-full bg-slate-200 rounded-full h-2.5'><div class='bg-blue-600 h-2.5 rounded-full' style='width:{pct}%'></div></div>
        <div class='bg-amber-50 border border-amber-100 rounded-lg p-3 text-sm text-slate-700 flex gap-2'><span>🛡️</span><span>Complete your listing to submit it for review. Gathered via: <span class='font-medium'>{gathered_by}</span>.</span></div>
      </div>
    </div>
  </div>

  <div id='details' class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5 space-y-3'>
    <h2 class='text-lg font-semibold'>Missing information</h2>
    <p class='text-sm text-slate-500'>Complete the remaining fields manually now. Later, this can be completed end-to-end via the same channel bot using a secure 5-minute link.</p>
    <ul class='space-y-2 text-sm'>{missing_html}</ul>
  </div>

  <div id='editor' class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5 space-y-4'>
    <h2 class='text-lg font-semibold'>Edit / Complete Draft</h2>
    <div class='text-sm text-slate-500'>Secure token-protected link. Add photos, video, legal docs, and missing fields to reach 100%.</div>
    <form id='completeForm' class='space-y-3' enctype='multipart/form-data'>
      {missing_inputs}
      <div class='grid md:grid-cols-2 gap-3'>
        <label class='block text-sm'>Room-tagged Photos (≤5MB each)<input type='file' name='photos' multiple accept='image/*' class='mt-1 w-full'><input name='room_tag' class='mt-2 w-full bg-slate-50 border border-slate-300 rounded p-2' placeholder='Room tag (Hero/Living/Bedroom/Kitchen/Bathroom/Floor Plan)'></label>
        <label class='block text-sm'>Walkthrough Video (≤30MB)<input type='file' name='video' accept='video/*' class='mt-1 w-full'></label>
      </div>
      <div class='grid md:grid-cols-2 gap-3'><div class='md:col-span-2 font-medium'>5 Legal Documents (≤5MB)</div>{legal_inputs}</div>
      <button class='px-4 py-2 rounded bg-blue-600 text-white font-medium'>Save & Submit for Review</button>
    </form>
    <pre id='out' class='text-xs bg-slate-900 text-slate-100 p-3 rounded overflow-auto'></pre>
  </div>

  <div class='bg-white rounded-2xl shadow-sm border border-slate-200 p-5'>
    <h2 class='font-medium mb-2'>Gathered Fields</h2>
    <div class='overflow-auto'><table class='w-full text-sm'>{data_rows or '<tr><td class="p-2 text-slate-400">No data yet</td></tr>'}</table></div>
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
