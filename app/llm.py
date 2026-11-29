from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import LLMJob, utcnow
from app.rag import build_grounding_context
from app.schema import get_field_specs


def _deterministic_extract(text: str, property_type: Optional[str]) -> dict[str, Any]:
    """Simple deterministic fallback extractor for demo reliability."""
    t = (text or "").strip()
    low = t.lower()
    out: dict[str, Any] = {}

    # property type
    for pt in ["Apartment/Flat", "Villa", "Bungalow", "Farm House", "Row House", "Shop", "Office"]:
        if pt.lower().split("/")[0] in low or pt.lower() in low:
            out["property_type"] = pt
            break
    if "flat" in low or "apartment" in low:
        out.setdefault("property_type", "Apartment/Flat")

    # bhk
    m = re.search(r"\b(\d+)\s*bhk\b", low)
    if m:
        out["bhk"] = int(m.group(1))

    # pincode
    m = re.search(r"\b(\d{6})\b", t)
    if m:
        out["pincode"] = m.group(1)

    # unit / flat / office number
    m = re.search(r"\b(?:unit|office|shop)\s*(?:no\.?|number|#|:|-)?\s*([A-Za-z0-9][A-Za-z0-9\-\/]{0,20})", t, re.I)
    if not m:
        m = re.search(r"\b(?:flat|apt|apartment)\s*(?:no\.?|number|#|:|-)\s*([A-Za-z0-9][A-Za-z0-9\-\/]{0,20})", t, re.I)
    if not m:
        m = re.search(r"\b(\d{6})\s+([A-Za-z]{0,3}[-/]?\d[\w\-\/]{0,20})\b", t)
        if m:
            out["unit_number"] = m.group(2).strip()
    if m and "unit_number" not in out:
        # when first/second branch matched
        out["unit_number"] = m.group(1).strip() if m.lastindex == 1 else m.group(m.lastindex).strip()

    # areas
    m = re.search(r"carpet\s*(?:area)?\s*[:=-]?\s*(\d+(?:\.\d+)?)", low)
    if m:
        out["carpet_area"] = float(m.group(1))
    m = re.search(r"built(?:\s*up)?\s*(?:area)?\s*[:=-]?\s*(\d+(?:\.\d+)?)", low)
    if m:
        out["built_up_area"] = float(m.group(1))

    # floor
    m = re.search(r"floor\s*[:=-]?\s*(\d+)\s*(?:/|out of|of|total)\s*(\d+)", low)
    if m:
        out["floor_number"] = int(m.group(1))
        out["total_floors"] = int(m.group(2))
    else:
        m = re.search(r"\b(\d{1,3})(?:st|nd|rd|th)?\s*floor\b", low)
        if m and int(m.group(1)) < 200:
            out["floor_number"] = int(m.group(1))
        m2 = re.search(r"\btotal\s*(?:floors?)?\s*[:=-]?\s*(\d{1,3})\b", low)
        if m2:
            out["total_floors"] = int(m2.group(1))

    # price
    m = re.search(r"(?:price|rs|₹|inr)\s*[:=-]?\s*(\d+(?:\.\d+)?)\s*(cr|crore|crores|lakh|lakhs|lac|lacs|k)?", low)
    if not m:
        m = re.search(r"\b(\d+(?:\.\d+)?)\s*(cr|crore|crores|lakh|lakhs|lac|lacs)\b", low)
    if m:
        out["expected_price"] = f"{m.group(1)} {m.group(2) or ''}".strip()

    # yes/no owner
    if "not owner" in low or "poa" in low or "broker" in low or "agent" in low:
        out["is_owner"] = False
    elif "i am owner" in low or "owner" in low:
        out["is_owner"] = True

    # furnishing
    if "unfurnished" in low:
        out["furnishing"] = "Unfurnished"
    elif "semi furnished" in low or "semi-furnished" in low:
        out["furnishing"] = "Semi-Furnished"
    elif "furnished" in low:
        out["furnishing"] = "Furnished"

    # city/locality/society heuristic
    m = re.search(r"\bin\s+([A-Za-z][A-Za-z ]{2,60}?)\s+\b(\d{6})\b", t)
    if m:
        place = m.group(1).strip()
        parts = [p for p in place.split() if p.lower() not in {"my", "a", "an", "the"}]
        if parts:
            out.setdefault("city", parts[0].title())
        if len(parts) >= 2:
            out.setdefault("locality", parts[1].title())
        if len(parts) >= 3:
            out.setdefault("society", " ".join(parts[2:]).title())
    else:
        # pattern: <property type> <city> <locality> <society> <pincode>
        m2 = re.search(r"\b(?:Apartment/Flat|Villa|Bungalow|Farm House|Row House|Shop|Office|Commercial|Residential)\s+([A-Za-z][A-Za-z ]{2,60}?)\s+\b(\d{6})\b", t, re.I)
        if m2:
            place = m2.group(1).strip()
            parts = [p for p in place.split() if p.lower() not in {"my", "a", "an", "the"}]
            if parts:
                out.setdefault("city", parts[0].title())
            if len(parts) >= 2:
                out.setdefault("locality", parts[1].title())
            if len(parts) >= 3:
                out.setdefault("society", " ".join(parts[2:]).title())
        else:
            m3 = re.search(r"\bin\s+([a-zA-Z ]{2,30})\b", t)
            if m3 and "city" not in out:
                candidate = m3.group(1).strip()
                if len(candidate.split()) <= 3:
                    out["city"] = candidate.title()

    # workstations (commercial)
    m = re.search(r"\bworkstations?\s*[:=-]?\s*(\d+)", low)
    if m:
        out["workstations"] = int(m.group(1))

    # power backup
    if "power backup" in low:
        if "not available" in low or "no power backup" in low:
            out["power_backup"] = "Not Available"
        elif "available" in low:
            out["power_backup"] = "Available"
        elif "full" in low:
            out["power_backup"] = "Full"
        elif "partial" in low:
            out["power_backup"] = "Partial"
        elif "none" in low:
            out["power_backup"] = "None"

    # tax inclusion
    if "including tax" in low or "tax included" in low:
        out["tax_inclusive"] = "Including taxes"
        out["tax_inclusion"] = "Including taxes"
    elif "excluding tax" in low or "tax excluded" in low:
        out["tax_inclusive"] = "Excluding taxes"
        out["tax_inclusion"] = "Excluding taxes"

    return out


def build_llm_schema(property_type: Optional[str]) -> dict[str, Any]:
    specs = get_field_specs(property_type, llm_writable_only=True)
    props = {}
    for s in specs:
        props[s.name] = {
            "type": "array" if s.field_type in {"multienum", "list"} else "string",
            "description": s.description or s.label,
            "stage": s.stage,
        }
        if s.enum_values:
            props[s.name]["enum"] = s.enum_values
    return {"type": "object", "properties": props, "additionalProperties": False}


async def create_agent_bridge_job(db: AsyncSession, draft_id: str | None, request: dict[str, Any]) -> LLMJob:
    job = LLMJob(draft_id=draft_id, provider="agent_bridge", status="pending", request=request)
    db.add(job)
    await db.flush()
    return job


async def get_pending_llm_job(db: AsyncSession) -> LLMJob | None:
    res = await db.execute(select(LLMJob).where(LLMJob.status == "pending").order_by(LLMJob.created_at.asc()).limit(1))
    return res.scalar_one_or_none()


async def wait_for_agent_response(db_session_factory, job_id: str, timeout_seconds: int) -> Optional[dict[str, Any]]:
    for _ in range(max(1, timeout_seconds)):
        await asyncio.sleep(1)
        async with db_session_factory() as session:
            res = await session.execute(select(LLMJob).where(LLMJob.id == job_id))
            job = res.scalar_one_or_none()
            if job and job.status == "completed":
                return job.response
            if job and job.status in {"failed", "fallback"}:
                return None
    return None


async def call_env_llm(request: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    if not settings.llm_base_url or not settings.llm_model:
        raise RuntimeError("env_llm_not_configured")
    prompt = (
        "Extract property onboarding slots from the user message. "
        "Return ONLY JSON with keys: extracted_slots (object), assistant_reply (string), detected_language (string). "
        "Only include fields present in schema. "
        "Detect seller language and reply in that language, but keep extracted_slots values canonical/normalized (English enums/numbers/dates). "
        "Never hallucinate fees, policies, or property attributes. If unknown, ask seller or mark unverified.\n\n"
        f"{request.get('rag_context','')}\n\n"
        f"SCHEMA:\n{json.dumps(request.get('schema', {}), ensure_ascii=False)}\n\n"
        f"DRAFT_DATA:\n{json.dumps(request.get('draft_data', {}), ensure_ascii=False)}\n\n"
        f"USER_MESSAGE:\n{request.get('text','')}"
    )
    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        r = await client.post(
            f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            },
        )
        r.raise_for_status()
        data = r.json()
        content = data["choices"][0]["message"]["content"]
        # try parse json
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            raise RuntimeError("llm_non_json_response")
        return json.loads(m.group(0))


async def extract_slots(
    db: AsyncSession,
    *,
    draft_id: str | None,
    text: str,
    draft_data: dict[str, Any],
    property_type: Optional[str],
    db_session_factory=None,
) -> dict[str, Any]:
    settings = get_settings()
    rag_context = build_grounding_context(text, top_k=3)
    request = {
        "text": text,
        "draft_data": draft_data,
        "property_type": property_type,
        "schema": build_llm_schema(property_type),
        "rag_context": rag_context,
        "language_instruction": "Detect seller language (English/Hindi/Hinglish/Marathi/Tamil/Telugu/etc.) and reply in same language. Always store canonical English/numeric values in extracted_slots. Never hallucinate fees, policies, or property attributes; use rag_context only.",
        "created_at": utcnow().isoformat(),
    }

    provider = settings.llm_provider
    if provider == "deterministic_fallback":
        slots = _deterministic_extract(text, property_type)
        return {"provider": provider, "extracted_slots": slots, "assistant_reply": "", "fallback_used": False}

    if provider == "env_api":
        try:
            resp = await call_env_llm(request)
            return {"provider": provider, "extracted_slots": resp.get("extracted_slots", {}), "assistant_reply": resp.get("assistant_reply", ""), "fallback_used": False}
        except Exception as e:  # noqa: BLE001
            slots = _deterministic_extract(text, property_type)
            return {"provider": provider, "extracted_slots": slots, "assistant_reply": "", "fallback_used": True, "error": str(e)}

    # agent_bridge
    job = await create_agent_bridge_job(db, draft_id, request)
    await db.commit()
    response = None
    if db_session_factory is not None:
        response = await wait_for_agent_response(db_session_factory, job.id, settings.llm_bridge_timeout_seconds)
    if response:
        async with db_session_factory() as session2:  # type: ignore
            res = await session2.execute(select(LLMJob).where(LLMJob.id == job.id))
            job2 = res.scalar_one_or_none()
            if job2:
                job2.status = "completed"
                job2.response = response
                await session2.commit()
        return {"provider": "agent_bridge", "extracted_slots": response.get("extracted_slots", {}), "assistant_reply": response.get("assistant_reply", ""), "fallback_used": False, "job_id": job.id}

    # timeout/fallback
    slots = _deterministic_extract(text, property_type)
    if db_session_factory is not None:
        async with db_session_factory() as session2:  # type: ignore
            res = await session2.execute(select(LLMJob).where(LLMJob.id == job.id))
            job2 = res.scalar_one_or_none()
            if job2:
                job2.status = "fallback"
                job2.response = {"extracted_slots": slots, "assistant_reply": "", "fallback": True}
                job2.error = "agent_bridge_timeout"
                await session2.commit()
    return {"provider": "agent_bridge", "extracted_slots": slots, "assistant_reply": "", "fallback_used": True, "job_id": job.id}
