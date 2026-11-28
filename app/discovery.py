from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any


def _norm(s: Any) -> str:
    return str(s or "").strip().lower()


def _ratio(a: Any, b: Any) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio() * 100


def score_duplicate(candidate: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    score = 0.0
    reasons: list[str] = []

    if _norm(candidate.get("pincode")) and _norm(candidate.get("pincode")) == _norm(existing.get("pincode")):
        score += 20
        reasons.append("same_pincode")
    soc = _ratio(candidate.get("society"), existing.get("society"))
    if soc >= 85:
        score += 25
        reasons.append(f"society_match:{soc:.0f}")
    unit = _ratio(candidate.get("unit_number"), existing.get("unit_number"))
    if unit >= 85:
        score += 20
        reasons.append(f"unit_match:{unit:.0f}")
    if _norm(candidate.get("property_type")) and _norm(candidate.get("property_type")) == _norm(existing.get("property_type")):
        score += 10
        reasons.append("same_property_type")
    try:
        if candidate.get("bhk") and existing.get("bhk") and int(candidate.get("bhk")) == int(existing.get("bhk")):
            score += 10
            reasons.append("same_bhk")
    except Exception:
        pass
    try:
        ca, ea = float(candidate.get("carpet_area")), float(existing.get("carpet_area"))
        if ca and ea:
            diff_pct = abs(ca - ea) / max(ca, ea)
            if diff_pct <= 0.1:
                score += 10
                reasons.append("carpet_area_close")
    except Exception:
        pass
    try:
        cp, ep = float(candidate.get("expected_price") or candidate.get("price")), float(existing.get("price") or existing.get("expected_price"))
        if cp and ep:
            diff_pct = abs(cp - ep) / max(cp, ep)
            if diff_pct <= 0.15:
                score += 5
                reasons.append("price_close")
    except Exception:
        pass

    score = min(100.0, round(score, 2))
    band = "low"
    if score >= 80:
        band = "high"
    elif score >= 55:
        band = "medium"
    return {"score": score, "band": band, "reasons": reasons, "matched_prop_id": existing.get("prop_id") or existing.get("id")}


def find_duplicate_candidates(candidate: dict[str, Any], catalog: list[dict[str, Any]], threshold: float = 55.0) -> list[dict[str, Any]]:
    matches = []
    for existing in catalog:
        result = score_duplicate(candidate, existing)
        if result["score"] >= threshold:
            matches.append(result)
    matches.sort(key=lambda x: x["score"], reverse=True)
    return matches
