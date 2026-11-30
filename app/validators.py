from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from app.schema import get_field_specs, normalize_value, validate_field


JUNK_TEXT = {
    "hi", "hello", "hey", "hii", "hiii", "yo", "ok", "okay", "yes", "no", "y", "n",
    "haan", "ha", "ji", "han", "nah", "nahi", "nope", "yep", "yup", "sure",
    "thanks", "thank you", "thx", "namaste", "good morning", "good afternoon", "good evening",
    "already mentioned", "mentioned above", "as above", "same as above", "see above", "above",
    "check this", "total", "na", "n/a", "nil", "none", "test", "asdf", "qwerty",
    "apartment", "flat", "room", "property", "house", "home", "unit", "building",
    "residential", "commercial", "unknown", "dont know", "don't know", "not sure",
}

BAD_PHRASES = [
    "already mentioned", "mentioned above", "everything is mentioned", "as above", "same as above",
    "check this", "see above", "don't know", "dont know", "not sure",
]

# fields where free-text junk is common
TEXT_GUARDED_FIELDS = {"city", "locality", "society", "unit_number", "description", "landmark"}


@dataclass
class SlotDecision:
    field: str
    value: Any
    accepted: bool
    reason: str = ""
    confidence: float = 1.0
    evidence: str = ""


@dataclass
class ValidationResult:
    accepted: dict[str, Any] = field(default_factory=dict)
    rejected: dict[str, SlotDecision] = field(default_factory=dict)
    needs_confirm: dict[str, SlotDecision] = field(default_factory=dict)


def _norm_text(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v or "").strip().lower())


def is_junk_text(field: str, value: Any) -> bool:
    if field not in TEXT_GUARDED_FIELDS:
        return False
    if not isinstance(value, str):
        return False
    v = _norm_text(value)
    if not v:
        return True
    if v in JUNK_TEXT:
        return True
    if any(p in v for p in BAD_PHRASES):
        return True
    if field in {"city", "locality", "society"}:
        if len(v) < 2 or len(v) > 60:
            return True
        if re.search(r"\d", v) and field != "unit_number":
            # allow rare cases? mostly junk/numbers
            if not re.search(r"[a-zA-Z]{3,}", v):
                return True
        if len(v.split()) > 8:
            return True
    if field == "unit_number":
        if len(v) > 30:
            return True
    return False


def evidence_in_message(evidence: str, message: str) -> bool:
    if not evidence:
        return True  # no evidence provided; don't block on this alone
    e = _norm_text(evidence)
    m = _norm_text(message)
    if not e or not m:
        return False
    if e in m:
        return True
    # token overlap fallback for minor formatting differences
    et = [t for t in re.findall(r"[a-z0-9]+", e) if len(t) > 2]
    if not et:
        return False
    hits = sum(1 for t in et if t in m)
    return hits >= max(1, min(2, len(et)))


def validate_slots(
    *,
    slots: dict[str, Any],
    message: str,
    property_type: Optional[str],
    evidence: Optional[dict[str, str]] = None,
    confidence: Optional[dict[str, float]] = None,
    source: str = "llm",
) -> ValidationResult:
    specs_list = get_field_specs(property_type)
    specs = {s.name: s for s in specs_list}
    result = ValidationResult()
    evidence = evidence or {}
    confidence = confidence or {}

    for key, raw in (slots or {}).items():
        spec = specs.get(key)
        ev = str(evidence.get(key, "") or "")
        conf = float(confidence.get(key, 1.0) or 0.0)
        if not spec:
            result.rejected[key] = SlotDecision(key, raw, False, "unknown_field", conf, ev)
            continue
        if source != "system" and not spec.llm_writable:
            result.rejected[key] = SlotDecision(key, raw, False, "not_llm_writable", conf, ev)
            continue
        if is_junk_text(key, raw):
            result.rejected[key] = SlotDecision(key, raw, False, "junk_text", conf, ev)
            continue
        # Preserve BHK decimals like 1.5 even if schema normalizer truncates to int
        if key == "bhk":
            try:
                import re as _re
                m = _re.search(r"\d+(?:\.\d+)?", str(raw))
                if m:
                    fv = float(m.group(0))
                    raw = int(fv) if fv.is_integer() else fv
            except Exception:
                pass
        # Normalize common tax_inclusive variants/bools before schema validation
        if key in {"tax_inclusive", "tax_inclusion"}:
            if isinstance(raw, bool):
                raw = "Including taxes" if raw else "Excluding taxes"
            else:
                rv = _norm_text(raw)
                if rv in {"including", "inclusive", "including taxes", "tax inclusive", "with tax", "with taxes", "gst included", "taxes included"}:
                    raw = "Including taxes"
                elif rv in {"excluding", "exclusive", "excluding taxes", "tax exclusive", "without tax", "without taxes", "gst extra", "tax extra", "taxes excluded"}:
                    raw = "Excluding taxes"
        # Normalize parking variants to schema enum None/1/2/3+
        if key == "parking":
            rv = _norm_text(raw)
            if rv in {"none", "no", "no parking", "not available", "0"}:
                raw = "None"
            elif rv in {"covered", "stilt", "basement", "open", "available", "yes", "1", "one", "1 car", "single"}:
                raw = "1"
            elif rv in {"2", "two", "2 car", "double"}:
                raw = "2"
            elif rv in {"3", "3+", "three", "3 car", "more than 2"}:
                raw = "3+"
            else:
                mpark = re.search(r"(\d+)", rv)
                if mpark:
                    npark = int(mpark.group(1))
                    raw = "None" if npark == 0 else ("3+" if npark >= 3 else str(npark))
        # Normalize power_backup common replies based on spec enum
        if key == "power_backup":
            rv = _norm_text(raw)
            enum_vals = set(spec.enum_values or [])
            if "Full" in enum_vals:  # residential
                if rv in {"yes", "available", "ha", "haan", "full backup", "full"}:
                    raw = "Full"
                elif rv in {"partial", "partial backup"}:
                    raw = "Partial"
                elif rv in {"no", "none", "nahi", "nah", "not available", "no power backup"}:
                    raw = "None"
            elif "Available" in enum_vals:  # commercial
                if rv in {"yes", "available", "ha", "haan", "full", "partial", "full backup", "partial backup"}:
                    raw = "Available"
                elif rv in {"no", "none", "nahi", "nah", "not available", "no power backup"}:
                    raw = "Not Available"
        if ev and not evidence_in_message(ev, message):
            result.rejected[key] = SlotDecision(key, raw, False, "evidence_not_in_message", conf, ev)
            continue

        normalized = normalize_value(spec, raw)
        err = validate_field(spec, normalized)
        if err:
            result.rejected[key] = SlotDecision(key, raw, False, err, conf, ev)
            continue
        if normalized is None or normalized == "" or normalized == [] or normalized == {}:
            result.rejected[key] = SlotDecision(key, raw, False, "empty_after_normalize", conf, ev)
            continue
        if conf < 0.5:
            result.needs_confirm[key] = SlotDecision(key, normalized, False, "low_confidence", conf, ev)
            continue
        result.accepted[key] = normalized

    return result


def merge_validated(draft_data: dict[str, Any], accepted: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    data = dict(draft_data or {})
    applied: dict[str, Any] = {}
    for k, v in (accepted or {}).items():
        if data.get(k) == v:
            continue
        data[k] = v
        applied[k] = v
    return data, applied
