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
        return False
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


def value_grounded_in_message(key: str, raw: Any, message: str) -> bool:
    """Req 2: every extracted value must have evidence in the current user message."""
    m = _norm_text(message)
    if not m:
        return False
    # booleans
    if isinstance(raw, bool):
        yes = {"yes","y","yeah","yep","yup","haan","ha","ji","han","sure","true","1","available","ok","okay"}
        no = {"no","n","nope","nah","nahi","false","0","not available","none","non"}
        toks = set(re.findall(r"[a-z0-9]+", m))
        if raw is True:
            return bool(yes & toks) or any(p in m for p in ["i am owner","main owner","owner hoon","malik"])
        return bool(no & toks) or any(p in m for p in ["non negotiable","non-negotiable"])
    # list/enum markers
    if isinstance(raw, list):
        if raw == ["all"]:
            if any(p in m for p in ["all amenities","all the amenities","all of these","yes to all","all available","all facilities","every amenity","everything available","full amenities","amenities full","complete amenities","amenities available"]):
                return True
            return bool(re.search(r"\ball\b.*\bamenities\b|\bamenities\b.*\ball\b", m))
        return any(value_grounded_in_message(key, item, message) for item in raw)
    # numbers
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        s = str(int(raw)) if isinstance(raw, float) and raw.is_integer() else str(raw)
        if s in m or s.replace(".0", "") in m:
            return True
        # also allow 1.5bhk -> "1.5" in message
        return re.search(rf"(?<!\d){re.escape(s)}(?!\d)", m) is not None
    s = _norm_text(raw)
    if not s:
        return False
    # derived field grounding
    if key == "property_type":
        pt = s.replace("/", " ").strip()
        if pt in {"apartment flat","apartment","flat"} and re.search(r"\b(apartment|flat|bhk|rk)\b", m):
            return True
        if pt in {"villa bungalow","villa","bungalow"} and re.search(r"\b(villa|bungalow)\b", m):
            return True
        if pt == "row house" and re.search(r"\brow\s*house\b", m):
            return True
        if pt == "shop" and re.search(r"\bshop\b", m):
            return True
        if pt == "office" and re.search(r"\boffice\b", m):
            return True
        return pt in m or s in m
    if key == "availability_date":
        return bool(re.search(r"\b(today|tomorrow|immediately|asap|ready to move|next month|next week|1\s*months?\s*from\s*(today|now)|within\s*1\s*months?|take\s*a\s*months?|in\s*1\s*months?|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", m))
    if key == "listing_intent":
        return bool(re.search(r"\b(sell|selling|sale|rent|lease|relocat|moving out|shifting)\b", m))
    if key == "tax_inclusive" or key == "tax_inclusion":
        return bool(re.search(r"\b(tax|taxes|gst|inclusive|including|excluding|exclusive|excludes|excluded|included|extra|without tax|with tax)\b", m))
    if key == "timeline":
        return bool(re.search(r"\b(immediately|asap|ready to move|month|months|week|weeks|day|days|later|year|years|timeline)\b", m))
    if key == "furnishing":
        return bool(re.search(r"\b(furnish|furnished|unfurnished|semi)\b", m))
    if key == "parking":
        return bool(re.search(r"\b(parking|park)\b", m))
    if key == "power_backup":
        return bool(re.search(r"\b(power|backup|inverter|dg)\b", m))
    if key == "water_supply":
        return bool(re.search(r"\b(water|borewell|municipal|corporation)\b", m))
    if key == "gas_pipeline":
        return bool(re.search(r"\b(gas|pipeline|png|lpg)\b", m))
    if key == "facing":
        return bool(re.search(r"\b(east|west|north|south|facing)\b", m))
    if s in m:
        return True
    # token overlap
    st = [t for t in re.findall(r"[a-z0-9]+", s) if len(t) > 1]
    if not st:
        return False
    hits = sum(1 for t in st if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", m))
    # for short values like "West", "Sell", require the key token present
    if len(st) <= 2:
        return hits >= len(st)
    return hits >= max(1, min(2, len(st)))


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
                elif rv in {"excluding", "exclusive", "excludes", "excluded", "excluding taxes", "tax exclusive", "tax excludes", "without tax", "without taxes", "gst extra", "tax extra", "taxes excluded"}:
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
        # Req 2: every extracted value must have evidence in the current user message
        if ev:
            if not evidence_in_message(ev, message):
                result.rejected[key] = SlotDecision(key, raw, False, "evidence_not_in_message", conf, ev)
                continue
        else:
            if not value_grounded_in_message(key, raw, message):
                result.rejected[key] = SlotDecision(key, raw, False, "no_evidence_in_message", conf, ev)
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
    # best-effort spec lookup for merge behavior
    try:
        from app.schema import get_field_specs
        specs = {s.name: s for s in get_field_specs(data.get("property_type"))}
    except Exception:
        specs = {}
    for k, v in (accepted or {}).items():
        spec = specs.get(k)
        # safety: don't overwrite a good unit_number with a suspicious small count
        if k == "unit_number" and data.get("unit_number"):
            existing_u = str(data.get("unit_number")).strip()
            new_u = str(v).strip()
            if re.fullmatch(r"\d{1,2}", new_u) and not re.fullmatch(r"\d{1,2}", existing_u):
                continue
        if spec and spec.field_type == "multienum" and isinstance(v, list):
            existing = data.get(k) if isinstance(data.get(k), list) else []
            if v == ["all"] or existing == ["all"]:
                merged = ["all"]
            else:
                merged = list(dict.fromkeys([*existing, *v]))
            if merged == existing:
                continue
            data[k] = merged
            applied[k] = merged
            continue
        if data.get(k) == v:
            continue
        data[k] = v
        applied[k] = v
    return data, applied
