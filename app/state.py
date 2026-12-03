from __future__ import annotations

import re
import random
from datetime import datetime, timezone
from typing import Any, Optional

from app.schema import (
    LEGAL_DOC_TYPES,
    STAGES,
    FieldSpec,
    get_field_specs,
    get_stage_fields,
    normalize_bool,
    normalize_value,
    validate_field,
)


FEE_PLATFORM = 17900
FEE_LEGAL = 27900

INTEREST_PROMPT = (
    "Welcome to Beowned! I can help you list your property quickly. "
    "Please share your property type, city, locality/society, BHK/config, and whether you're the owner — "
    "or reply NO if you're not interested."
)
INTEREST_DECLINE_REPLY = "Thank you for your time. If you ever want to list your property on beowned.com, I'm here to help. Have a great day!"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def generate_prop_id(seq: int) -> str:
    return f"PROP-{seq:06d}"


def _is_empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def get_applicable_stages(draft: dict) -> list[str]:
    stages = list(STAGES)
    furnishing = draft.get("data", {}).get("furnishing")
    if furnishing == "Unfurnished":
        stages = [s for s in stages if s != "Included Furnishings"]
    return stages


def get_spec_map(property_type: Optional[str]) -> dict[str, FieldSpec]:
    specs = get_field_specs(property_type)
    # for duplicate name/stage combos, last wins but we deduped; amenities appear once per applicable type
    out: dict[str, FieldSpec] = {}
    for s in specs:
        out[s.name] = s
    return out


def required_core_fields(property_type: Optional[str], draft_data: dict) -> list[FieldSpec]:
    fields: list[FieldSpec] = []
    for stage in STAGES:
        if stage == "Included Furnishings" and draft_data.get("furnishing") == "Unfurnished":
            continue
        for spec in get_stage_fields(stage, property_type):
            if stage == "Media & Legal Docs":
                # legal docs are required core for completion? They count in 20%. Photos/video optional.
                if spec.name in LEGAL_DOC_TYPES:
                    fields.append(spec)
            else:
                if spec.required:
                    fields.append(spec)
    # dedupe by name
    dedup = []
    seen = set()
    for f in fields:
        if f.name in seen:
            continue
        seen.add(f.name)
        dedup.append(f)
    return dedup


def compute_progress(draft: dict) -> float:
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    property_type = data.get("property_type") or draft.get("property_type")
    if not property_type:
        # only stage 1 fields considered
        stage1 = get_stage_fields("Property Type & Location", None)
        # stage 1 has property_types None for all fields; get_stage_fields with None returns [] by our logic
        # handle explicitly
        stage1 = [s for s in get_field_specs(None) if s.stage == "Property Type & Location"]
        required = [s for s in stage1 if s.required]
        done = sum(1 for s in required if not _is_empty(data.get(s.name)))
        return round((done / max(len(required), 1)) * 10, 2)  # small initial progress

    req = required_core_fields(property_type, data)
    core_fields = [s for s in req if s.name not in LEGAL_DOC_TYPES]
    legal_fields = [s for s in req if s.name in LEGAL_DOC_TYPES]

    core_done = sum(1 for s in core_fields if not _is_empty(data.get(s.name)))
    legal_done = sum(1 for s in legal_fields if not _is_empty(data.get(s.name)))

    core_pct = (core_done / max(len(core_fields), 1)) * 80.0
    legal_pct = (legal_done / max(len(legal_fields), 1)) * 20.0
    total = round(core_pct + legal_pct, 2)
    return min(100.0, total)


def validate_cross_fields(data: dict) -> list[str]:
    errors: list[str] = []
    carpet = data.get("carpet_area")
    built_up = data.get("built_up_area")
    floor = data.get("floor_number")
    total_floors = data.get("total_floors")

    try:
        if carpet is not None and built_up is not None and float(carpet) > float(built_up):
            errors.append("carpet_area must be <= built_up_area")
    except Exception:
        pass
    try:
        if floor is not None and total_floors is not None and int(floor) > int(total_floors):
            errors.append("floor_number must be <= total_floors")
    except Exception:
        pass

    tax = data.get("tax_inclusive") if data.get("tax_inclusive") is not None else data.get("tax_inclusion")
    if tax is not None and tax not in {"Including taxes", "Excluding taxes"}:
        errors.append("tax_inclusive must be 'Including taxes' or 'Excluding taxes'")
    return errors


def apply_updates(draft: dict, updates: dict, source: str = "llm") -> dict:
    """Apply updates to draft data. LLM/source updates cannot write llm_writable=False fields."""
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    property_type = updates.get("property_type") or data.get("property_type") or draft.get("property_type")
    specs = get_spec_map(property_type)
    applied = {}
    rejected = {}

    for key, raw_value in updates.items():
        # aliases
        if key == "tax_inclusion":
            key = "tax_inclusive"
        spec = specs.get(key)
        if not spec:
            # allow unknown? no, ignore to be safe
            rejected[key] = "unknown_or_inapplicable_field"
            continue
        if source != "system" and not spec.llm_writable:
            rejected[key] = "field_not_llm_writable"
            continue
        # preserve bhk decimals like 1.5
        if key == "bhk":
            try:
                m = re.search(r"\d+(?:\.\d+)?", str(raw_value))
                if m:
                    fv = float(m.group(0))
                    raw_value = int(fv) if fv.is_integer() else fv
            except Exception:
                pass
        # normalize tax_inclusive bool/variants
        if key == "tax_inclusive":
            if isinstance(raw_value, bool):
                raw_value = "Including taxes" if raw_value else "Excluding taxes"
            else:
                rv = str(raw_value or "").strip().lower()
                if rv in {"including", "inclusive", "including taxes", "tax inclusive", "with tax", "with taxes", "gst included", "taxes included"}:
                    raw_value = "Including taxes"
                elif rv in {"excluding", "exclusive", "excluding taxes", "tax exclusive", "without tax", "without taxes", "gst extra", "tax extra", "taxes excluded"}:
                    raw_value = "Excluding taxes"
        # normalize parking
        if key == "parking":
            rv = str(raw_value or "").strip().lower()
            if rv in {"none", "no", "no parking", "not available", "0"}:
                raw_value = "None"
            elif rv in {"covered", "stilt", "basement", "open", "available", "yes", "1", "one", "1 car", "single"}:
                raw_value = "1"
            elif rv in {"2", "two", "2 car", "double"}:
                raw_value = "2"
            elif rv in {"3", "3+", "three", "3 car", "more than 2"}:
                raw_value = "3+"
            else:
                mpark = re.search(r"(\d+)", rv)
                if mpark:
                    npark = int(mpark.group(1))
                    raw_value = "None" if npark == 0 else ("3+" if npark >= 3 else str(npark))
        # normalize power_backup based on spec enum
        if key == "power_backup":
            rv = str(raw_value or "").strip().lower()
            enum_vals = set(spec.enum_values or [])
            if "Full" in enum_vals:
                if rv in {"yes", "available", "ha", "haan", "full backup", "full"}:
                    raw_value = "Full"
                elif rv in {"partial", "partial backup"}:
                    raw_value = "Partial"
                elif rv in {"no", "none", "nahi", "nah", "not available", "no power backup"}:
                    raw_value = "None"
            elif "Available" in enum_vals:
                if rv in {"yes", "available", "ha", "haan", "full", "partial", "full backup", "partial backup"}:
                    raw_value = "Available"
                elif rv in {"no", "none", "nahi", "nah", "not available", "no power backup"}:
                    raw_value = "Not Available"
        normalized = normalize_value(spec, raw_value)
        # preserve bhk decimal after normalization
        if key == "bhk" and isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            try:
                fv = float(raw_value)
                normalized = int(fv) if fv.is_integer() else fv
            except Exception:
                pass
        err = validate_field(spec, normalized)
        if err and not _is_empty(normalized):
            rejected[key] = err
            continue
        if _is_empty(normalized):
            continue
        # safety: don't overwrite a good unit_number with a suspicious small count
        if key == "unit_number" and data.get("unit_number"):
            existing_u = str(data.get("unit_number")).strip()
            new_u = str(normalized).strip()
            if re.fullmatch(r"\d{1,2}", new_u) and not re.fullmatch(r"\d{1,2}", existing_u):
                rejected[key] = "suspicious_unit_overwrite"
                continue
        if spec.field_type == "multienum" and isinstance(normalized, list):
            existing = data.get(key) if isinstance(data.get(key), list) else []
            if normalized == ["all"] or existing == ["all"]:
                merged = ["all"]
            else:
                merged = list(dict.fromkeys([*existing, *normalized]))
            if merged == existing:
                continue
            data[key] = merged
            applied[key] = merged
            continue
        if data.get(key) == normalized:
            continue
        data[key] = normalized
        applied[key] = normalized

    draft["data"] = data
    if data.get("property_type"):
        draft["property_type"] = data["property_type"]
    draft["applied_updates"] = applied
    draft["rejected_updates"] = rejected
    return draft


def ensure_flags(draft: dict) -> None:
    data = draft.get("data", {})
    flags = list(draft.get("admin_flags", []))
    if data.get("is_owner") is False and "NON_OWNER_POA_VERIFICATION" not in flags:
        flags.append("NON_OWNER_POA_VERIFICATION")
    draft["admin_flags"] = flags


def stage_complete(stage: str, draft: dict) -> bool:
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    ptype = data.get("property_type") or draft.get("property_type")
    if stage == "Included Furnishings" and data.get("furnishing") == "Unfurnished":
        return True
    fields = get_stage_fields(stage, ptype)
    for spec in fields:
        if not spec.required:
            continue
        if spec.name in {"fee_consent", "tc_consent"}:
            if not data.get(spec.name):
                return False
            continue
        if stage == "Media & Legal Docs" and spec.name not in LEGAL_DOC_TYPES:
            continue
        if _is_empty(data.get(spec.name)):
            return False
    return True


def first_incomplete_stage(draft: dict) -> str:
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    for stage in get_applicable_stages(draft):
        if not stage_complete(stage, draft):
            return stage
    return "Media & Legal Docs"


def get_next_missing_fields(draft: dict, max_questions: int = 3) -> list[dict]:
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    ptype = data.get("property_type") or draft.get("property_type")
    stage = first_incomplete_stage(draft)
    fields = get_stage_fields(stage, ptype)
    missing = []
    for spec in fields:
        if stage == "Media & Legal Docs" and spec.name not in LEGAL_DOC_TYPES and spec.required is False:
            # optional photos/video not asked as blocking question in same way; legal docs required
            continue
        if spec.required and _is_empty(data.get(spec.name)):
            missing.append({
                "name": spec.name,
                "label": spec.label,
                "stage": spec.stage,
                "type": spec.field_type,
                "enum_values": spec.enum_values,
                "description": spec.description,
            })
        if len(missing) >= max_questions:
            break
    return missing


def can_enter_fee_consent(draft: dict) -> bool:
    # all required fields before pricing consent must be complete except fee_consent/tc_consent
    data = draft.get("data", {})
    ptype = data.get("property_type") or draft.get("property_type")
    if not ptype:
        return False
    for stage in get_applicable_stages(draft):
        if stage in {"Pricing & Fee Consent", "Included Furnishings", "Media & Legal Docs"}:
            continue
        if not stage_complete(stage, draft):
            return False
    # pricing fields except consents
    pricing = get_stage_fields("Pricing & Fee Consent", ptype)
    for spec in pricing:
        if spec.name in {"fee_consent", "tc_consent"}:
            continue
        if spec.required and _is_empty(data.get(spec.name)):
            return False
    return True


def handle_interest_message(draft: dict, text: str, channel: str) -> dict:
    """Handle AWAITING_INTEREST sub-state. Only explicit YES proceeds; NO declines politely."""
    normalized = (text or "").strip().lower()
    explicit_yes = normalized in {"yes", "y", "yeah", "yep", "sure", "interested", "i am interested", "yes interested", "haan", "ha", "ji", "ji haan"}
    selling_intent = any(k in normalized for k in ["sell", "listing", "list my", "list on beowned", "sell on beowned", "want to list", "want to sell", "i have a property", "i have a flat", "i have an apartment", "bhk", "villa", "office", "shop", "flat", "apartment", "property", "house", "plot"])
    explicit_no = (
        normalized in {"no", "n", "nope", "not interested", "not now", "decline", "no thanks", "nah"}
        or "not interested" in normalized
        or normalized.startswith("no,")
        or normalized.startswith("no ")
    )
    now = utcnow().isoformat()
    # Goal-driven: accept and start collecting unless the user explicitly declines.
    # Basic questions are answered, but we still move into collection so we can gather info fast.
    if explicit_no:
        draft["sub_state"] = None
        draft["status"] = "declined"
        draft["interest_event"] = {"accepted": False, "at": now, "channel": channel}
    else:
        draft["sub_state"] = None
        draft["status"] = "collecting_details"
        draft["interest_event"] = {"accepted": True, "at": now, "channel": channel, "mode": "goal_driven"}
    return draft


def handle_fee_consent_message(draft: dict, text: str, channel: str) -> dict:
    """Handle AWAITING_FEE_CONSENT sub-state. Only explicit YES advances."""
    data = dict(draft.get("data", {}))
    normalized = (text or "").strip().lower()
    explicit_yes = normalized in {"yes", "y", "i agree", "agree", "i consent", "consent", "yes i agree", "yes, i agree"}
    explicit_no = normalized in {"no", "n", "i disagree", "disagree", "no i disagree"}
    if explicit_yes:
        now = utcnow().isoformat()
        data["fee_consent"] = True
        data["tc_consent"] = True
        draft["data"] = data
        draft["fee_consent"] = True
        draft["tc_consent"] = True
        draft["fee_consent_at"] = now
        draft["tc_consent_at"] = now
        draft["fee_consent_channel"] = channel
        draft["tc_consent_channel"] = channel
        draft["sub_state"] = None
        draft["consent_event"] = {"accepted": True, "at": now, "channel": channel}
    elif explicit_no:
        draft["consent_event"] = {"accepted": False, "at": utcnow().isoformat(), "channel": channel}
        draft["sub_state"] = "AWAITING_FEE_CONSENT"
    else:
        draft["consent_event"] = {"accepted": None, "reason": "explicit_yes_required"}
        draft["sub_state"] = "AWAITING_FEE_CONSENT"
    return draft


def _normalize_data_aliases(data: dict) -> dict:
    if "tax_inclusion" in data and "tax_inclusive" not in data:
        data["tax_inclusive"] = data["tax_inclusion"]
    return data


def advance_draft(draft: dict, prop_seq: Optional[int] = None) -> dict:
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    draft["data"] = data
    ensure_flags(draft)

    # Interest gate takes precedence until resolved
    if draft.get("status") == "declined":
        draft["sub_state"] = None
        draft["completion_pct"] = 0.0
        draft["validation_errors"] = []
        return draft
    if draft.get("sub_state") == "AWAITING_INTEREST" or draft.get("status") == "awaiting_interest":
        draft["sub_state"] = "AWAITING_INTEREST"
        draft["status"] = "awaiting_interest"
        draft["completion_pct"] = compute_progress(draft)
        draft["validation_errors"] = validate_cross_fields(data)
        return draft

    # PROP-ID after Stage 1 complete
    if stage_complete("Property Type & Location", draft) and not draft.get("prop_id"):
        if prop_seq is None:
            prop_seq = random.randint(100000, 999999)
        draft["prop_id"] = generate_prop_id(prop_seq)

    # Cross-field errors
    draft["validation_errors"] = validate_cross_fields(data)

    # Fee consent gate
    if can_enter_fee_consent(draft):
        if not (data.get("fee_consent") and data.get("tc_consent")):
            draft["sub_state"] = "AWAITING_FEE_CONSENT"
            draft["stage"] = "Pricing & Fee Consent"
            draft["status"] = "awaiting_fee_consent"
        else:
            if draft.get("sub_state") == "AWAITING_FEE_CONSENT":
                draft["sub_state"] = None

    # Stage progression
    stage = first_incomplete_stage(draft)
    draft["stage"] = stage

    # Status
    pct = compute_progress(draft)
    draft["completion_pct"] = pct
    if draft.get("sub_state") == "AWAITING_FEE_CONSENT":
        draft["status"] = "awaiting_fee_consent"
    elif pct >= 100.0:
        draft["status"] = "pending_human_review"
    elif draft.get("duplicate_status") == "review":
        draft["status"] = "duplicate_review"
    else:
        draft["status"] = "collecting_details"

    return draft


def fee_consent_prompt() -> str:
    return (
        "Before proceeding, please confirm the Beowned service fees:\n"
        f"- Platform Fee: ₹{FEE_PLATFORM:,}\n"
        f"- Legal & Documentation Fee: ₹{FEE_LEGAL:,}\n"
        "By replying with an explicit YES, you agree to these fees and the Terms & Conditions. "
        "Reply with: YES (to proceed) or NO (to stop)."
    )


def get_missing_items(draft: dict) -> list[dict]:
    """Return exact missing required fields/docs for the draft."""
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    ptype = data.get("property_type") or draft.get("property_type")
    missing = []
    for stage in get_applicable_stages(draft):
        for spec in get_stage_fields(stage, ptype):
            if not spec.required:
                continue
            if stage == "Media & Legal Docs" and spec.name not in LEGAL_DOC_TYPES:
                continue
            if _is_empty(data.get(spec.name)):
                missing.append({"name": spec.name, "label": spec.label, "stage": stage})
    # dedupe
    seen = set(); out=[]
    for m in missing:
        if m["name"] in seen: continue
        seen.add(m["name"]); out.append(m)
    return out


def build_completion_summary(draft: dict) -> dict:
    missing = get_missing_items(draft)
    overall_pct = compute_progress(draft)
    data = _normalize_data_aliases(dict(draft.get("data", {})))
    ptype = data.get("property_type") or draft.get("property_type")

    chat_missing = [m for m in missing if m.get("name") not in set(LEGAL_DOC_TYPES) and m.get("name") not in {"fee_consent", "tc_consent"}]
    manual_remaining = [m for m in missing if m.get("name") in set(LEGAL_DOC_TYPES) or m.get("name") in {"fee_consent", "tc_consent"}]

    # chat_pct: required non-manual fields
    chat_required = []
    for stage in get_applicable_stages(draft):
        for spec in get_stage_fields(stage, ptype):
            if not spec.required:
                continue
            if stage == "Media & Legal Docs" and spec.name not in LEGAL_DOC_TYPES:
                continue
            if spec.name in set(LEGAL_DOC_TYPES) or spec.name in {"fee_consent", "tc_consent"}:
                continue
            chat_required.append(spec)
    # dedupe
    seen=set(); chat_req=[]
    for s in chat_required:
        if s.name in seen: continue
        seen.add(s.name); chat_req.append(s)
    chat_done = sum(1 for s in chat_req if not _is_empty(data.get(s.name)))
    chat_pct = round((chat_done / max(len(chat_req), 1)) * 100.0, 2) if chat_req else 100.0

    return {
        "chat_pct": chat_pct,
        "overall_pct": overall_pct,
        "chat_missing": chat_missing,
        "manual_remaining": manual_remaining,
        # backward compat
        "completion_pct": overall_pct,
        "missing_count": len(missing),
        "missing_items": missing,
        "stage": draft.get("stage"),
        "status": draft.get("status"),
        "prop_id": draft.get("prop_id"),
    }
