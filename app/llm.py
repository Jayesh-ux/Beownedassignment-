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


def _deterministic_extract(text: str, property_type: Optional[str], previous_question: str = "") -> dict[str, Any]:
    """Simple deterministic fallback extractor for demo reliability."""
    t = (text or "").strip()
    low = t.lower()
    prev_low = (previous_question or "").lower()
    out: dict[str, Any] = {}

    # Use previous question to interpret terse replies
    parts = [p.strip() for p in re.split(r"[,\n]+", t) if p.strip()]
    _bad_place = {"hi","hello","hey","hii","hiii","yes","no","ok","okay","thanks","thank you","thank you so much","namaste","good morning","good afternoon","good evening","yo","sure","yup","yep","haan","ha","ji","han","nahi","nah","nope","awesome","great","cool","perfect","done","sure thing","will do","i will do that","got it","alright","right"}

    def _clean_place(val: str) -> str:
        v = re.sub(r"\s+", " ", (val or "").strip())
        v = re.sub(r"^(yes|yeah|yep|yup|ok|okay|sure|no|nope|nah)[\s,.:;-]+", "", v, flags=re.I).strip()
        v = re.sub(r"\b(is there any fees.*|what are the fees.*|fees.*listing.*)\b", "", v, flags=re.I).strip(" ,.-")
        return v

    def _is_valid_place(field: str, val: str) -> bool:
        v = _clean_place(val)
        vl = v.lower().strip()
        if not v or vl in _bad_place:
            return False
        if "?" in v:
            return False
        if field in {"city", "locality", "society"}:
            if len(v) < 2 or len(v) > 60 or len(v.split()) > 8:
                return False
            if re.search(r"\d", v):
                return False
        return True

    if prev_low and parts:
        cleaned_parts = [_clean_place(p) for p in parts]
        if "locality" in prev_low and "society" in prev_low:
            if len(cleaned_parts) >= 2 and _is_valid_place("locality", cleaned_parts[0]) and _is_valid_place("society", cleaned_parts[1]):
                out.setdefault("locality", cleaned_parts[0].title())
                out.setdefault("society", cleaned_parts[1].title())
            elif len(cleaned_parts) == 1:
                p0s = cleaned_parts[0]
                if _is_valid_place("locality", p0s) and not re.search(r"\b(bhk|floor|pincode|\d{6}|room\s*number|bathroom|balcon|sq\.?\s*ft|carpet|buildup|number)\b", p0s.lower()):
                    if "society" in prev_low and "locality" not in prev_low:
                        out.setdefault("society", p0s.title())
                    else:
                        out.setdefault("locality", p0s.title())
        if "society" in prev_low and ("project" in prev_low or "society" in prev_low) and len(cleaned_parts) >= 1:
            for p in cleaned_parts:
                pl = p.lower().strip()
                if pl in {"apartment/flat","apartment","flat","villa","bungalow","row house","shop","office"}:
                    continue
                if re.fullmatch(r"[A-Za-z]{0,3}[-/]?\d[\w\-\/]*", p.strip()):
                    continue
                if _is_valid_place("society", p):
                    out.setdefault("society", p.strip().title())
                    break
        if "unit" in prev_low and ("flat" in prev_low or "office" in prev_low or "number" in prev_low):
            for p in parts:
                m_unit = re.search(r"\b([A-Za-z]?\s*wing\s*[A-Za-z0-9\-\/]*\s*\d+[A-Za-z0-9\-\/]*|\d+[A-Za-z\-\/]{0,10})\b", p, re.I)
                if m_unit:
                    cand_u = m_unit.group(1).strip()
                    if len(cand_u) <= 20:
                        ctx = p[max(0, m_unit.start()-15): m_unit.end()+25].lower()
                        if re.search(r"\b(sq\.?\s*ft|sqft|carpet|built|super|price|cr|crore|lakh|lac|floor|flr|acre|guntha|sq\.?\s*m)\b", ctx) or re.search(r"\d*\.?\d*\s*bhk\b|\bbhk\b|\d+\.?\d*bhk", ctx):
                            continue
                        mnum = re.fullmatch(r"(\d+)", cand_u)
                        if mnum:
                            after = p[m_unit.end():m_unit.end()+6].lower()
                            if re.match(r"^\.\d+\s*bhk", after):
                                continue
                        out.setdefault("unit_number", cand_u)
                        break
        if "city" in prev_low and len(cleaned_parts) == 1:
            c = cleaned_parts[0]
            if _is_valid_place("city", c):
                out.setdefault("city", c.title())

    # Generic previous-question handling for common yes/no/enum fields
    if prev_low:
        yn_yes = re.fullmatch(r"(yes|y|yeah|yep|yup|haan|ha|ji|han|sure|available|ok|okay)", low)
        yn_no = re.fullmatch(r"(no|n|nope|nah|nahi|not available|none)", low)
        if "parking" in prev_low:
            if yn_no:
                out.setdefault("parking", "None")
            elif yn_yes:
                out.setdefault("parking", "1")
            else:
                mpark = re.search(r"\b(\d+)\b", low)
                if mpark and "parking" in prev_low:
                    npark = int(mpark.group(1))
                    out.setdefault("parking", "3+" if npark >= 3 else str(max(0, npark)) if npark != 0 else "None")
        if "power backup" in prev_low:
            if "full" in low:
                out.setdefault("power_backup", "Full")
            elif "partial" in low:
                out.setdefault("power_backup", "Partial")
            elif yn_no or "none" in low or "not available" in low:
                out.setdefault("power_backup", "None" if "commercial" not in str(property_type or "").lower() else "Not Available")
            elif yn_yes or re.search(r"\bavailable\b", low):
                out.setdefault("power_backup", "Full" if "commercial" not in str(property_type or "").lower() else "Available")
        if "water supply" in prev_low:
            if "municipal" in low:
                out.setdefault("water_supply", "Municipal")
            elif "borewell" in low:
                out.setdefault("water_supply", "Borewell")
            elif "both" in low or yn_yes:
                out.setdefault("water_supply", "Both")
        if "gas pipeline" in prev_low:
            if yn_yes or ("available" in low and "gas" in low):
                out.setdefault("gas_pipeline", True)
            elif yn_no or ("no" in low and len(low.split()) <= 4):
                out.setdefault("gas_pipeline", False)
        if "tax" in prev_low and ("inclusive" in prev_low or "including" in prev_low or "excluding" in prev_low):
            tax_kw_yes = any(k in low for k in ["include", "including", "inclusive", "with tax"])
            tax_kw_no = any(k in low for k in ["exclude", "excluding", "exclusive", "without tax", "extra", "excluding"])
            short_answer = len(low.split()) <= 4
            if tax_kw_yes or (short_answer and yn_yes):
                out.setdefault("tax_inclusive", "Including taxes")
            elif tax_kw_no or (short_answer and yn_no):
                out.setdefault("tax_inclusive", "Excluding taxes")
        if "negotiable" in prev_low:
            if yn_yes:
                out.setdefault("negotiable", True)
            elif yn_no:
                out.setdefault("negotiable", False)

    # property type
    for pt in ["Apartment/Flat", "Villa", "Bungalow", "Farm House", "Row House", "Shop", "Office"]:
        if pt.lower().split("/")[0] in low or pt.lower() in low:
            out["property_type"] = pt
            break
    if "flat" in low or "apartment" in low:
        out.setdefault("property_type", "Apartment/Flat")

    # bhk
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*bhk\b", low)
    if m:
        v = float(m.group(1))
        out["bhk"] = int(v) if v.is_integer() else v

    # heuristic: city/locality between property type and bhk/society/pincode
    if "city" not in out or "locality" not in out:
        mloc = re.search(r"\b(?:Apartment/Flat|Apartment|Flat|Villa|Bungalow|Farm House|Row House|Shop|Office)\s+(.+?)\s+(?:\d+(?:\.\d+)?\s*bhk|\b\d{6}\b)", t, re.I)
        if mloc:
            chunk = mloc.group(1)
            # cut at stop tokens
            chunk = re.split(r"\b(?:\d+\.?\d*\s*bhk|pincode|\d{6}\b|floor\b|room\b|unit\b|flat\s*no|near\b|opp\b|behind\b)\b", chunk, maxsplit=1, flags=re.I)[0]
            # remove society-like tail
            chunk = re.split(r"\b(?:[A-Za-z0-9&'.-]+(?:\s+[A-Za-z0-9&'.-]+){0,4}\s+(?:society|residency|apartments?|complex|towers?|heights|enclave|greens|county|villas?))\b", chunk, maxsplit=1, flags=re.I)[0]
            chunk = re.sub(r"\b(?:near|at|in|opp|behind)\b.*$", "", chunk, flags=re.I)
            words = [w for w in re.split(r"\s+", chunk.strip(" ,.-")) if w and not re.search(r"\d", w)]
            # drop common junk
            drop = {"flat","apartment","bhk","property","type","for","sale","sell","my","a","an","the"}
            words = [w for w in words if w.lower() not in drop]
            if len(words) >= 2:
                out.setdefault("city", " ".join(words[:-1]).title())
                out.setdefault("locality", words[-1].title())
            elif len(words) == 1:
                out.setdefault("city", words[0].title())

    # pincode
    m = re.search(r"\b(\d{6})\b", t)
    if m:
        out["pincode"] = m.group(1)
        # heuristic: city often appears just before pincode
        before_pin = t[:m.start()].strip(" ,.-")
        # landmark after "near" - don't overwrite locality/city heuristics
        mnear = re.search(r"\bnear\s+([A-Za-z ]{2,40}?)(?:,|\s+\d{6}|\s+[A-Za-z]+\s+\d{6}|$)", t, re.I)
        if mnear:
            loc = mnear.group(1).strip(" ,.-")
            if 2 <= len(loc.split()) <= 5 and loc.lower() not in {"hi","hello","hey","yes","no","ok"}:
                out.setdefault("landmark", loc.title())
        # city: last 1-3 words before pincode
        tail_words = [w for w in re.split(r"\s+", before_pin) if w]
        if tail_words and "city" not in out:
            cand = " ".join(tail_words[-2:]).strip(" ,.-")
            if 1 <= len(cand.split()) <= 3 and not re.search(r"\d", cand) and cand.lower() not in {"hi","hello","hey","yes","no","ok","nagar pincode"}:
                out["city"] = cand.title()
        _bad = {"hi","hello","hey","hii","hiii","yes","no","ok","okay","thanks","thank you","namaste","good morning","good evening"}
        # society: explicit "<name> society/residency/..." pattern
        if "society" not in out:
            for msoc in re.finditer(r"\b([A-Za-z0-9&'.-][A-Za-z0-9&'.,\- ]{0,80}?)\s+(Society|Residency|Apartments?|Apartment|Complex|Towers?|Tower|Heights|Enclave|Greens|County|Villas?|Villa)\b", t, re.I):
                name_part = msoc.group(1).strip()
                kw = msoc.group(2)
                words = re.findall(r"[A-Za-z0-9&'.-]+", name_part)
                badw = {"flat","apartment","apt","villa","bungalow","row","house","shop","office","property","type","west","east","north","south","central","near","at","in","opp","behind","chikloli","ambernath","thane","mumbai","pune","navi","kalyan","ulhasnagar"}
                cleaned = []
                for w in reversed(words):
                    wl = w.lower()
                    if wl in badw:
                        continue
                    if re.search(r"\d", wl) or wl in {"bhk","pincode","floor","room","unit","flat","no","number","1st","2nd","3rd","4th"}:
                        continue
                    cleaned.append(w)
                    if len(cleaned) >= 5:
                        break
                cleaned = list(reversed(cleaned))
                if len(cleaned) >= 1:
                    soc2 = (" ".join(cleaned) + " " + kw).strip()
                    soc2 = re.sub(r"\s+", " ", soc2)
                    if 2 <= len(soc2.split()) <= 10:
                        out["society"] = soc2.title()
                        break
        # society: text before wing/unit/near/pincode, minus obvious tokens (fallback)
        if "society" not in out:
            head = re.split(r"\b(?:near|opp|behind|wing|flat\s*no|unit\s*no|apt\s*no|apartment\s*no|room\s*no)\b", before_pin, maxsplit=1, flags=re.I)[0]
            head = re.sub(r"\b\d{1,4}\b", " ", head)
            head = re.sub(r"\s+", " ", head).strip(" ,.-")
            # stop at bhk/floor tokens
            head = re.split(r"\b(?:\d+\.?\d*\s*bhk|bhk|floor\b)\b", head, maxsplit=1, flags=re.I)[0].strip(" ,.-")
            if head:
                head2 = re.sub(r"^(apartment|flat|villa|bungalow|row house|shop|office)\s+", "", head, flags=re.I).strip()
                if 2 <= len(head2.split()) <= 8 and head2.lower() not in _bad:
                    out.setdefault("society", head2.title())

    # unit / flat / office number
    _bad_unit_words = {"flat","apartment","apt","room","unit","office","shop","house","villa","bungalow","property","number","no","type"}
    def _set_unit(val):
        val = (val or "").strip(" ,.-")
        if not val or len(val) > 20: return False
        if val.lower() in _bad_unit_words: return False
        if not re.search(r"\d", val) and "wing" not in val.lower(): return False
        out["unit_number"] = val
        return True

    m = re.search(r"\b(?:unit|office|shop)\s*(?:no\.?|number|#|:|-)?\s*([A-Za-z0-9][A-Za-z0-9\-\/]{0,20})", t, re.I)
    if m and not _set_unit(m.group(1)):
        m = None
    if not out.get("unit_number"):
        m = re.search(r"\b(?:flat|apt|apartment|room)\s*(?:no\.?|number|#|:|-)?\s*([A-Za-z0-9][A-Za-z0-9\-\/]{0,20})", t, re.I)
        if m and not _set_unit(m.group(1)):
            m = None
    if not out.get("unit_number"):
        m = re.search(r"\b([A-Za-z]?\s*wing\s*[A-Za-z0-9\-\/]*\s*\d+[A-Za-z0-9\-\/]*)", t, re.I)
        if m and not _set_unit(m.group(1)):
            m = None
    if not out.get("unit_number"):
        m = re.search(r"\b(\d{1,5})\s*(?:room|flat|apt|apartment)\s*(?:no\.?|number)?\b", t, re.I)
        if m and not _set_unit(m.group(1)):
            m = None
    if not out.get("unit_number"):
        m = re.search(r"\b(?:room|flat|apt|apartment)\s*(?:no\.?|number)\s*[:=-]?\s*([A-Za-z0-9][A-Za-z0-9\-\/]*)", t, re.I)
        if m and not _set_unit(m.group(1)):
            m = None
    if not out.get("unit_number"):
        m2u = re.search(r"\b(\d{6})\s+([A-Za-z]{0,3}[-/]?\d[\w\-\/]{0,20})\b", t)
        if m2u:
            cand_u = m2u.group(2).strip()
            after = t[m2u.end():m2u.end()+20].lower()
            if not re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)?", cand_u.lower()) and "floor" not in after and "flr" not in after:
                _set_unit(cand_u)

    # areas
    m = re.search(r"carpet\s*(?:area)?\s*[:=-]?\s*(\d+(?:\.\d+)?)", low)
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*ft|sqft|sft)?\s*(?:carpet|carpit|carpt)\b", low)
    if m:
        out["carpet_area"] = float(m.group(1))
    m = re.search(r"(?:built(?:\s*|-)?up|buildup|super\s*built(?:\s*|-)?up)\s*(?:area)?\s*[:=-]?\s*(\d+(?:\.\d+)?)", low)
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*ft|sqft|sft)?\s*(?:built(?:\s*|-)?up|buildup|super\s*built(?:\s*|-)?up)\b", low)
    if m:
        out["built_up_area"] = float(m.group(1))

    # bathrooms / balconies
    m = re.search(r"\b(\d+)\s*(?:bath(?:room)?s?|washroom?s?|toilet?s?)\b", low)
    if not m:
        m = re.search(r"\b(?:bath(?:room)?s?|washroom?s?|toilet?s?)\s*[:=-]?\s*(\d+)\b", low)
    if m:
        out["bathrooms"] = int(m.group(1))
    m = re.search(r"\b(\d+)\s*(?:balcon(?:y|ies)|balcony)\b", low)
    if not m:
        m = re.search(r"\b(?:balcon(?:y|ies)|balcony)\s*[:=-]?\s*(\d+)\b", low)
    if m:
        out["balconies"] = int(m.group(1))

    # floor
    m = re.search(r"floor\s*[:=-]?\s*(\d+)\s*(?:/|out of|of|total)\s*(\d+)", low)
    if m:
        out["floor_number"] = int(m.group(1))
        out["total_floors"] = int(m.group(2))
    else:
        m = re.search(r"\b(\d{1,3})(?:st|nd|rd|th)?\s*floor\b", low)
        if m and int(m.group(1)) < 200:
            out["floor_number"] = int(m.group(1))
        m2 = re.search(r"\btotal\s*(?:floors?|foors?|flrs?)?\s*[:=-]?\s*(\d{1,3})\b", low)
        if not m2:
            m2 = re.search(r"\b(\d{1,3})\s*(?:floors?|foors?|flrs?)?\s*(?:in\s*)?total\b", low)
        if not m2 and "total floor" in prev_low:
            for m2c in re.finditer(r"\b(\d{1,3})\b", low):
                ctx = low[max(0, m2c.start()-15): m2c.end()+25]
                if re.search(r"\b(sq\.?\s*ft|sqft|carpet|built|super|price|cr|crore|lakh|lac|bhk|acre|guntha|sq\.?\s*m|floor|flr)\b", ctx) or re.search(r"\d+\.?\d*bhk", ctx):
                    continue
                if 0 < int(m2c.group(1)) < 200:
                    m2 = m2c
                    break
        if m2:
            out["total_floors"] = int(m2.group(1))

    # price
    m = re.search(r"(?:price|expected|expecting|asking|rs|₹|inr)\s*[:=-]?\s*(\d+(?:\.\d+)?)\s*(cr|crore|crores|lakh|lakhs|lac|lacs|k)?", low)
    if not m:
        m = re.search(r"\b(\d+(?:\.\d+)?)\s*(cr|crore|crores|lakh|lakhs|lac|lacs)\b", low)
    if m:
        out["expected_price"] = f"{m.group(1)} {m.group(2) or ''}".strip()

    # yes/no owner
    if "not owner" in low or "poa" in low or "broker" in low or "agent" in low:
        out["is_owner"] = False
    elif "i am owner" in low or re.search(r"\bowner\b", low):
        out["is_owner"] = True
    elif "are you the owner" in prev_low or "owner?" in prev_low:
        if re.fullmatch(r"(yes|y|yeah|yep|yup|haan|ha|ji|han|sure|of course|i am|main owner hoon|main malik hoon)", low):
            out["is_owner"] = True
        elif re.fullmatch(r"(no|n|nope|nah|nahi|not me)", low):
            out["is_owner"] = False
        elif low.startswith("yes"):
            out["is_owner"] = True
        elif low.startswith("no"):
            out["is_owner"] = False

    # furnishing
    if "unfurnished" in low or "un furnished" in low:
        out["furnishing"] = "Unfurnished"
    elif "semi furnished" in low or "semi-furnished" in low or "semifurnished" in low:
        out["furnishing"] = "Semi-Furnished"
    elif "fully furnished" in low or re.search(r"\bfurnished\b", low):
        out["furnishing"] = "Furnished"

    # parking (schema enum: None, 1, 2, 3+)
    mpark = re.search(r"\b(\d+)\s*(?:car\s*)?park(?:ing)?s?\b", low)
    if "no parking" in low or "parking not available" in low or "parking none" in low:
        out["parking"] = "None"
    elif mpark:
        npark = int(mpark.group(1))
        out["parking"] = "3+" if npark >= 3 else str(npark)
    elif re.search(r"\b(covered|stilt|basement|open)\s+parking\b", low) or re.search(r"\bparking\b.*\b(covered|stilt|basement|open|available|yes)\b", low):
        if "3" in low and "parking" in low:
            out["parking"] = "3+"
        elif "2" in low and "parking" in low:
            out["parking"] = "2"
        else:
            out["parking"] = "1"
    elif re.fullmatch(r"(yes|available|haan|ha)", low) and "parking" in prev_low:
        out["parking"] = "1"
    elif re.fullmatch(r"(no|none|nahi|nah)", low) and "parking" in prev_low:
        out["parking"] = "None"

    # water/gas
    if "municipal" in low and "water" in low:
        out["water_supply"] = "Municipal"
    elif "borewell" in low and "water" in low:
        out["water_supply"] = "Borewell"
    elif "both" in low and "water" in low:
        out["water_supply"] = "Both"
    elif re.search(r"\bwater\s*(supply)?\s*(yes|available|ok|haan|ha)\b", low) or re.search(r"\b(water\s*supply)\b.*\b(yes|available)\b", low):
        out.setdefault("water_supply", "Both")
    if re.search(r"\bgas\s*(pipeline)?\s*(yes|available|ok|haan|ha)\b", low) or ("gas pipeline" in low and "no" not in low):
        out.setdefault("gas_pipeline", True)
    if re.search(r"\bgas\s*(pipeline)?\s*(no|not available|nahi)\b", low):
        out["gas_pipeline"] = False
    # "everything is available / all utilities available"
    if re.search(r"\b(everything\s*(is\s*)?available|all\s*utilities\s*available|all\s*utility\s*available)\b", low):
        out.setdefault("water_supply", "Both")
        out.setdefault("gas_pipeline", True)
        pt = out.get("property_type") or property_type
        out.setdefault("power_backup", "Full" if pt not in {"Shop","Office"} else "Available")
        out.setdefault("parking", "1")

    # facing
    for f in ["East","West","North","South","North-East","North-West","South-East","South-West"]:
        if re.search(rf"\b{f.lower()}\s*facing\b", low) or re.search(rf"\bfacing\s*[:=-]?\s*{f.lower()}\b", low):
            out["facing"] = f
            break

    # property age / availability
    m = re.search(r"\b(\d{1,2})\s*(?:years?|yrs?)\s*(?:old|age)?\b", low)
    if m and "property_age_years" not in out:
        out["property_age_years"] = int(m.group(1))
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", t)
    if m:
        out["availability_date"] = m.group(1)
    elif re.search(r"\b(\d+\s*(?:day|days|week|weeks|month|months|year|years)\s*from\s*(today|now))\b", low):
        pass  # handled by timeline/availability block below
    elif re.search(r"\b(today|available today|immediately|ready to move)\b", low) and not re.search(r"\b(\d+\s*(?:day|days|week|weeks|month|months|year|years)\s*from\s*(today|now)|take\s*a\s*months?|within\s*1\s*months?|in\s*1\s*months?|next\s*month)\b", low):
        out.setdefault("availability_date", __import__("datetime").date.today().isoformat())

    # intent/timeline/negotiable
    if any(k in low for k in ["sell","selling","sale","relocat","moving out","shifting"]):
        out.setdefault("listing_intent", "Sell")
    if any(k in low for k in ["rent","lease"]):
        out["listing_intent"] = "Rent" if "rent" in low else "Lease"
    if "negotiable" in low:
        out["negotiable"] = True
    if "non-negotiable" in low or "non negotiable" in low:
        out["negotiable"] = False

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
        m2 = re.search(r"\b(?:Apartment/Flat|Apartment|Flat|Villa|Bungalow|Farm House|Row House|Shop|Office|Commercial|Residential)\s+([A-Za-z][A-Za-z ]{2,60}?)\s+\b(\d{6})\b", t, re.I)
        if m2:
            place = m2.group(1).strip()
            parts = [p for p in place.split() if p.lower() not in {"my", "a", "an", "the"}]
            # handle "Ambernath west chikloli ..." -> city Ambernath, locality Chikloli
            dirs = {"west","east","north","south","central"}
            if len(parts) >= 3 and parts[1].lower() in dirs:
                out.setdefault("city", (parts[0] + " " + parts[1]).title())
                out.setdefault("locality", parts[2].title())
                if len(parts) >= 4 and "society" not in out:
                    soc_cand = " ".join(parts[3:]).strip()
                    soc_cand = re.sub(r"\b(society|residency|apartments?|complex|towers?|heights)\b.*$", lambda mm: mm.group(1), soc_cand, flags=re.I).strip()
                    if 2 <= len(soc_cand.split()) <= 6:
                        out.setdefault("society", soc_cand.title())
            else:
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

    # general society/project extraction if still missing
    if "society" not in out:
        for mkw in re.finditer(r"\b([A-Za-z0-9&'.-]+(?:\s+[A-Za-z0-9&'.-]+){0,6})\s+(society|residency|apartments?|apartment|complex|towers?|tower|heights|enclave|greens|county|villas?|villa)\b", t, re.I):
            name = re.sub(r"\s+", " ", mkw.group(1)).strip(" ,.-")
            # stop trimming at structural tokens
            name = re.split(r"\b(?:\d+\.?\d*\s*bhk|bhk|pincode|\d{6}\b|floor\b|room\s*(?:no\.?|number)?|unit\s*(?:no\.?|number)?|flat\s*(?:no\.?|number)?|near\b|opp\b|behind\b)\b", name, maxsplit=1, flags=re.I)[0].strip(" ,.-")
            name = re.sub(r"^(?:(?:flat|apartment|villa|bungalow|row house|shop|office|property|type|west|east|north|south|central)\s+)+", "", name, flags=re.I).strip()
            soc2 = (name + " " + mkw.group(2)).strip()
            soc2 = re.sub(r"\s+", " ", soc2)
            if 2 <= len(soc2.split()) <= 10 and soc2.lower() not in {"flat apartment","apartment","flat","room","apartment flat"}:
                out["society"] = soc2.title()
                break

    # workstations (commercial)
    m = re.search(r"\bworkstations?\s*[:=-]?\s*(\d+)", low)
    if m:
        out["workstations"] = int(m.group(1))

    # power backup
    if re.search(r"\bpower\s*back\s*up\b|\bpowe\s*backup\b|\bpowerbackup\b", low):
        pt_pb = out.get("property_type") or property_type
        residential = pt_pb not in {"Shop","Office"}
        if any(k in low for k in ["not available", "no power backup", "no backup"]):
            out["power_backup"] = "None" if residential else "Not Available"
        elif any(k in low for k in ["partial", "partial backup"]):
            out["power_backup"] = "Partial" if residential else "Available"
        elif any(k in low for k in ["full", "full backup"]):
            out["power_backup"] = "Full" if residential else "Available"
        elif any(k in low for k in ["yes", "available", "haan", "ha"]):
            out["power_backup"] = "Full" if residential else "Available"
        elif "none" in low or re.search(r"\bno\b", low):
            out["power_backup"] = "None" if residential else "Not Available"

    # tax inclusion
    if any(k in low for k in ["including tax", "tax included", "tax inclusive", "inclusive of tax", "including taxes", "with tax"]):
        out["tax_inclusive"] = "Including taxes"
        out["tax_inclusion"] = "Including taxes"
    elif any(k in low for k in ["excluding tax", "tax excluded", "tax excludes", "tax exclusive", "exclusive of tax", "excluding taxes", "without tax", "tax extra", "gst extra"]):
        out["tax_inclusive"] = "Excluding taxes"
        out["tax_inclusion"] = "Excluding taxes"

    # timeline / availability
    if re.search(r"\b(1\s*months?\s*from\s*(today|now)|within\s*1\s*months?|within\s*a\s*month|in\s*1\s*months?|next\s*month|close\s*(in\s*)?1\s*months?|take\s*a\s*months?|timeline\s*(to\s*close\s*)?(in\s*)?1\s*months?)\b", low):
        out.setdefault("timeline", "Within 1 month")
        try:
            from dateutil.relativedelta import relativedelta as _rd
            import datetime as _dt
            out.setdefault("availability_date", (_dt.date.today() + _rd(months=1)).isoformat())
        except Exception:
            try:
                import datetime as _dt
                out.setdefault("availability_date", (_dt.date.today() + _dt.timedelta(days=30)).isoformat())
            except Exception:
                pass
    elif re.search(r"\b(immediately|right away|asap|ready to move)\b", low):
        out.setdefault("timeline", "Immediately")
    elif re.search(r"\b(1-3\s*months?|within\s*3\s*months?|2\s*months?|3\s*months?|couple of months)\b", low):
        out.setdefault("timeline", "1-3 months")
    elif re.search(r"\b(3\+\s*months?|after\s*3\s*months?|more than\s*3\s*months?|later)\b", low):
        out.setdefault("timeline", "3+ months")

    # amenities: "all amenities available" / "all of these" / "yes to all amenities"
    if re.search(r"\b(all\s+(?:the\s+)?amenities|all\s+of\s+these|yes\s+to\s+all\s+amenities|all facilities|everything available|all available|every amenity|full amenities|amenities full|complete amenities)\b", low):
        out["amenities"] = ["all"]

    # included furnishings
    furn_items_enum = ["Beds","Wardrobes","Sofa","Dining Table","AC","Fridge","Washing Machine","TV","Modular Kitchen","Geyser"]
    if "included_furnishings" not in out:
        # if asked about furnishings or user lists common items
        mentioned_items = [x for x in furn_items_enum if re.search(rf"\b{re.escape(x.lower())}\b", low)]
        if "air conditioner" in low or re.search(r"\bac\b", low):
            if "AC" not in mentioned_items: mentioned_items.append("AC")
        if "refrigerator" in low and "Fridge" not in mentioned_items:
            mentioned_items.append("Fridge")
        if "washing machine" in low and "Washing Machine" not in mentioned_items:
            mentioned_items.append("Washing Machine")
        if mentioned_items:
            out["included_furnishings"] = list(dict.fromkeys(mentioned_items))
        elif ("included furnishing" in prev_low or "included items" in prev_low or "furnishings" in prev_low) and re.search(r"\b(all|standard|all standard|fully furnished|everything)\b", low):
            out["included_furnishings"] = list(furn_items_enum)

    # sanity filter: drop obviously bad extracted values
    bad_phrases = {"already mentioned","mentioned above","everything is mentioned","check this","as above","same as above","see above","above","total","na","n/a","none","nil","thank you","thank you so much","i will do that","awesome","sure thing","will do"}
    for k in ["city","locality","society","unit_number"]:
        v = out.get(k)
        if isinstance(v, str):
            vv = v.strip().lower()
            if vv in _bad_place or vv in bad_phrases or any(p in vv for p in ["already mentioned","mentioned above","everything is mentioned","check this","as above"]):
                out.pop(k, None)
            elif k == "city" and (len(vv) < 2 or len(vv.split()) > 4 or re.search(r"\d", vv)):
                out.pop(k, None)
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
        "You are Beowned's property-listing assistant. Be goal-driven: help the seller complete their property listing, "
        "but also answer basic questions clearly and politely (fees, process, Beowned, documents, safety, etc.). "
        "Do not behave like a rigid HITL bot; respond naturally and helpfully. "
        "If the user asks a general question, answer it briefly, then gently steer back to the next missing listing detail. "
        "Extract property onboarding slots from the user message. "
        "Return ONLY JSON with keys: extracted_slots (object), assistant_reply (string), detected_language (string). "
        "Only include fields present in schema. "
        "Detect seller language and reply in that language, but keep extracted_slots values canonical/normalized (English enums/numbers/dates). "
        "Never hallucinate fees, policies, or property attributes. If unknown, ask seller or mark unverified. "
        "Keep assistant_reply concise, warm, and actionable.\n\n"
        f"{request.get('rag_context','')}\n\n"
        f"PREVIOUS_BOT_QUESTION:\n{request.get('previous_question','')}\n\n"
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


def _frustration_reply(text: str, previous_question: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ["again", "same thing", "repeat", "already told", "you asked", "why again", "dobara", "fir se"]):
        pq = (previous_question or "").strip()
        if pq:
            return f"Sorry for the repetition - I want to make sure I capture this correctly. {pq}"
        return "Sorry for the repetition - I want to make sure I capture this correctly. Could you share the missing detail once?"
    return ""


CRITICAL_LOCK_FIELDS = {"is_owner", "property_type", "parking", "power_backup", "water_supply", "gas_pipeline"}


def _merge_with_locked_deterministic(deterministic: dict[str, Any], llm_slots: dict[str, Any]) -> dict[str, Any]:
    """Deterministic regex/keyword extraction has priority for critical fields."""
    merged = dict(llm_slots or {})
    for k, v in (deterministic or {}).items():
        if k in CRITICAL_LOCK_FIELDS:
            merged[k] = v  # lock with complete fidelity
        elif k not in merged or merged.get(k) in (None, "", [], {}):
            merged[k] = v
    return merged


async def extract_slots(
    db: AsyncSession,
    *,
    draft_id: str | None,
    text: str,
    draft_data: dict[str, Any],
    property_type: Optional[str],
    previous_question: str = "",
    channel: str = "whatsapp",
    db_session_factory=None,
) -> dict[str, Any]:
    settings = get_settings()
    rag_context = build_grounding_context(text, top_k=3)
    # Mandatory deterministic pre-processing layer before any LLM evaluation.
    deterministic_slots = _deterministic_extract(text, property_type, previous_question)
    locked = {k: v for k, v in deterministic_slots.items() if k in CRITICAL_LOCK_FIELDS}

    request = {
        "text": text,
        "draft_data": draft_data,
        "property_type": property_type,
        "channel": channel,
        "schema": build_llm_schema(property_type),
        "rag_context": rag_context,
        "previous_question": previous_question,
        "deterministic_locked_fields": locked,
        "language_instruction": "Detect seller language (English/Hindi/Hinglish/Marathi/Tamil/Telugu/etc.) and reply in same language. Always store canonical English/numeric values in extracted_slots. Never hallucinate fees, policies, or property attributes; use rag_context only. Do NOT override deterministic_locked_fields. If the user gives a short/terse reply (common on SMS/email/chat), map it to the fields asked in previous_question.",
        "created_at": utcnow().isoformat(),
    }

    provider = settings.llm_provider
    frustration = _frustration_reply(text, previous_question)

    def _final(slots: dict[str, Any], assistant_reply: str = "", **extra: Any) -> dict[str, Any]:
        # deterministic critical fields always win
        merged = _merge_with_locked_deterministic(deterministic_slots, slots)
        return {"provider": provider, "extracted_slots": merged, "assistant_reply": assistant_reply or frustration, "deterministic_slots": deterministic_slots, "locked_fields": locked, **extra}

    if provider == "deterministic_fallback":
        return _final(deterministic_slots, frustration, fallback_used=False)

    if provider == "env_api":
        try:
            resp = await call_env_llm(request)
            return _final(resp.get("extracted_slots", {}), resp.get("assistant_reply", ""), fallback_used=False)
        except Exception as e:  # noqa: BLE001
            return _final(deterministic_slots, frustration, fallback_used=True, error=str(e))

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
        reply = (response.get("assistant_reply", "") or "").strip() or frustration
        return _final(response.get("extracted_slots", {}), reply, fallback_used=False, job_id=job.id)

    # timeout/fallback
    if db_session_factory is not None:
        async with db_session_factory() as session2:  # type: ignore
            res = await session2.execute(select(LLMJob).where(LLMJob.id == job.id))
            job2 = res.scalar_one_or_none()
            if job2:
                job2.status = "fallback"
                job2.response = {"extracted_slots": deterministic_slots, "assistant_reply": frustration, "fallback": True}
                job2.error = "agent_bridge_timeout"
                await session2.commit()
    return _final(deterministic_slots, frustration, fallback_used=True, job_id=job.id)
