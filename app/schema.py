from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional

from dateutil import parser as dateparser
from dateutil.relativedelta import relativedelta


STAGES = [
    "Property Type & Location",
    "Core Specs (Batch A)",
    "Core Specs (Batch B)",
    "Utilities, Parking & Description",
    "Amenities",
    "Seller Intent",
    "Pricing & Fee Consent",
    "Included Furnishings",  # conditional: auto-skip if Unfurnished
    "Media & Legal Docs",  # 5 legal docs = remaining 20%
]

LEGAL_DOC_TYPES = [
    "index_2",
    "agreement_for_sale",
    "possession_letter",
    "share_certificate",
    "society_noc",
]

RESIDENTIAL_TYPES = ["Apartment/Flat", "Villa", "Bungalow", "Farm House", "Row House"]
COMMERCIAL_TYPES = ["Shop", "Office"]
ALL_PROPERTY_TYPES = RESIDENTIAL_TYPES + COMMERCIAL_TYPES + ["Commercial", "Residential"]


def property_category(property_type: Optional[str]) -> Optional[str]:
    if property_type in COMMERCIAL_TYPES or property_type == "Commercial":
        return "Commercial"
    if property_type in RESIDENTIAL_TYPES or property_type == "Residential":
        return "Residential"
    return None

RESIDENTIAL_AMENITIES = [
    "Lift", "Power Backup", "Park", "Gym", "Swimming Pool", "Security",
    "Club House", "Children Play Area", "Intercom", "CCTV", "Gas Pipeline",
    "Visitor Parking", "Rain Water Harvesting", "Indoor Games", "Fire Safety", "Maintenance Staff",
]
COMMERCIAL_AMENITIES = [
    "Lift", "Power Backup", "Parking", "Security", "CCTV", "Fire Safety",
    "Conference Room", "Pantry", "Reception", "Central AC", "Internet/Wi-Fi",
    "Maintenance Staff", "Visitor Parking", "Wheelchair Access", "Housekeeping", "Water Storage",
]


def _clean_str(v: Any) -> Any:
    if v is None:
        return v
    if isinstance(v, str):
        s = v.strip()
        return s if s else None
    return v


def normalize_text(v: Any) -> Any:
    v = _clean_str(v)
    return v


def normalize_bool(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in {"yes", "y", "true", "1", "haan", "ha", "sure", "ok", "okay", "proceed"}:
        return True
    if s in {"no", "n", "false", "0", "nah", "nope"}:
        return False
    return None


def normalize_int(v: Any) -> Any:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    s = str(v).strip().lower().replace(",", "")
    m = re.search(r"-?\d+", s)
    if not m:
        return None
    try:
        return int(m.group(0))
    except Exception:
        return None


def normalize_float(v: Any) -> Any:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().lower().replace(",", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


_PRICE_UNITS = {
    "cr": 10_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "l": 100_000,
    "lac": 100_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "k": 1_000,
    "thousand": 1_000,
}


def normalize_indian_price(v: Any) -> Any:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().lower().replace(",", "")
    s = s.replace("₹", "").replace("rs.", "").replace("rs", "").replace("inr", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(cr(?:ore)?s?|lacs?|lakhs?|l|k|thousand)?", s)
    if not m:
        return normalize_float(s)
    num = float(m.group(1))
    unit = (m.group(2) or "").strip()
    for k, mult in _PRICE_UNITS.items():
        if unit == k or unit.startswith(k):
            return num * mult
    return num


def normalize_date(v: Any, today: Optional[date] = None) -> Any:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    today = today or date.today()
    s = str(v).strip().lower()
    if s in {"today", "now", "immediately", "immediate", "asap"}:
        return today.isoformat()
    if s in {"tomorrow"}:
        return (today + relativedelta(days=1)).isoformat()
    if s in {"next month"}:
        return (today + relativedelta(months=1)).isoformat()
    if s in {"next week"}:
        return (today + relativedelta(weeks=1)).isoformat()
    # "1st jan", "1 jan 2027", etc.
    try:
        # dateutil can be too permissive; use fuzzy only for strings with month/day hints
        dt = dateparser.parse(str(v), fuzzy=True, dayfirst=True, default=datetime(today.year, today.month, today.day))
        if dt:
            d = dt.date()
            # if year wasn't explicit and date is far past, assume next year
            if re.search(r"\b20\d{2}\b", str(v)) is None and d < today - relativedelta(days=30):
                d = d + relativedelta(years=1)
            return d.isoformat()
    except Exception:
        return None
    return None


def normalize_enum(allowed: list[str]) -> Callable[[Any], Any]:
    allowed_lower = {a.lower(): a for a in allowed}

    def _norm(v: Any) -> Any:
        v = _clean_str(v)
        if v is None:
            return None
        s = str(v).strip().lower()
        if s in allowed_lower:
            return allowed_lower[s]
        # loose contains match
        for k, orig in allowed_lower.items():
            if s == k or s in k or k in s:
                return orig
        return v  # keep raw; validator can flag

    return _norm


def normalize_list_enum(allowed: list[str]) -> Callable[[Any], Any]:
    single = normalize_enum(allowed)

    def _norm(v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            parts = re.split(r",|;|\band\b|\|", v)
            items = [single(p) for p in parts if str(p).strip()]
        elif isinstance(v, list):
            items = [single(x) for x in v]
        else:
            items = [single(v)]
        # dedupe, keep allowed only
        out = []
        seen = set()
        for item in items:
            if item in allowed and item not in seen:
                seen.add(item)
                out.append(item)
        return out

    return _norm


@dataclass
class FieldSpec:
    name: str
    label: str
    stage: str
    required: bool = True
    llm_writable: bool = True
    property_types: Optional[list[str]] = None  # None = all
    field_type: str = "text"  # text,int,float,bool,enum,multienum,date,price,list
    enum_values: list[str] = field(default_factory=list)
    normalizer: Callable[[Any], Any] = normalize_text
    description: str = ""


def is_field_applicable(spec: FieldSpec, property_type: Optional[str]) -> bool:
    if spec.property_types is None:
        return True
    if property_type is None:
        # before property type known, only show fields that apply to all
        return False
    if property_type in spec.property_types:
        return True
    cat = property_category(property_type)
    if cat == "Commercial" and spec.property_types == COMMERCIAL_TYPES:
        return True
    if cat == "Residential" and spec.property_types == RESIDENTIAL_TYPES:
        return True
    return False


def build_field_specs() -> list[FieldSpec]:
    specs: list[FieldSpec] = []

    # Stage 1: Property Type & Location
    specs += [
        FieldSpec("property_type", "Property Type", "Property Type & Location", True, True, None, "enum", ALL_PROPERTY_TYPES, normalize_enum(ALL_PROPERTY_TYPES), "Residential or Commercial property type"),
        FieldSpec("city", "City", "Property Type & Location", True, True, None, "text", [], normalize_text),
        FieldSpec("locality", "Locality/Area", "Property Type & Location", True, True, None, "text", [], normalize_text),
        FieldSpec("society", "Society/Project Name", "Property Type & Location", True, True, None, "text", [], normalize_text),
        FieldSpec("pincode", "Pincode", "Property Type & Location", True, True, None, "text", [], normalize_text),
        FieldSpec("unit_number", "Unit/Flat/Office Number", "Property Type & Location", True, True, None, "text", [], normalize_text),
        FieldSpec("is_owner", "Are you the owner?", "Property Type & Location", True, True, None, "bool", [], normalize_bool, "If false, flag NON_OWNER_POA_VERIFICATION"),
    ]

    # Stage 2: Core Specs (Batch A)
    specs += [
        FieldSpec("bhk", "BHK", "Core Specs (Batch A)", True, True, RESIDENTIAL_TYPES, "int", [], normalize_int),
        FieldSpec("bathrooms", "Bathrooms", "Core Specs (Batch A)", True, True, RESIDENTIAL_TYPES, "int", [], normalize_int),
        FieldSpec("balconies", "Balconies", "Core Specs (Batch A)", True, True, RESIDENTIAL_TYPES, "int", [], normalize_int),
        FieldSpec("carpet_area", "Carpet Area (sq ft)", "Core Specs (Batch A)", True, True, ALL_PROPERTY_TYPES, "float", [], normalize_float),
        FieldSpec("built_up_area", "Built-up Area (sq ft)", "Core Specs (Batch A)", True, True, ALL_PROPERTY_TYPES, "float", [], normalize_float),
        FieldSpec("floor_number", "Floor Number", "Core Specs (Batch A)", True, True, ALL_PROPERTY_TYPES, "int", [], normalize_int),
        FieldSpec("total_floors", "Total Floors", "Core Specs (Batch A)", True, True, ALL_PROPERTY_TYPES, "int", [], normalize_int),
        FieldSpec("unit_office_number", "Unit/Office Number", "Core Specs (Batch A)", True, True, COMMERCIAL_TYPES, "text", [], normalize_text),
    ]

    # Stage 3: Core Specs (Batch B)
    specs += [
        FieldSpec("furnishing", "Furnishing", "Core Specs (Batch B)", True, True, ALL_PROPERTY_TYPES, "enum", ["Furnished", "Semi-Furnished", "Unfurnished"], normalize_enum(["Furnished", "Semi-Furnished", "Unfurnished"])),
        FieldSpec("facing", "Facing", "Core Specs (Batch B)", True, True, RESIDENTIAL_TYPES, "enum", ["East", "West", "North", "South", "North-East", "North-West", "South-East", "South-West"], normalize_enum(["East", "West", "North", "South", "North-East", "North-West", "South-East", "South-West"])),
        FieldSpec("property_age_years", "Property Age (years)", "Core Specs (Batch B)", True, True, ALL_PROPERTY_TYPES, "int", [], normalize_int),
        FieldSpec("availability_date", "Availability Date", "Core Specs (Batch B)", True, True, ALL_PROPERTY_TYPES, "date", [], normalize_date),
        FieldSpec("workstations", "Workstations", "Core Specs (Batch B)", True, True, COMMERCIAL_TYPES, "int", [], normalize_int),
    ]

    # Stage 4: Utilities, Parking & Description
    specs += [
        FieldSpec("parking", "Parking", "Utilities, Parking & Description", True, True, ALL_PROPERTY_TYPES, "enum", ["None", "1", "2", "3+"], normalize_enum(["None", "1", "2", "3+"])),
        FieldSpec("power_backup", "Power Backup", "Utilities, Parking & Description", True, True, RESIDENTIAL_TYPES, "enum", ["None", "Partial", "Full"], normalize_enum(["None", "Partial", "Full"])),
        FieldSpec("power_backup", "Power Backup", "Utilities, Parking & Description", True, True, COMMERCIAL_TYPES, "enum", ["Available", "Not Available"], (lambda v: {"yes":"Available","true":"Available","available":"Available","no":"Not Available","false":"Not Available","not available":"Not Available"}.get(str(v).strip().lower(), normalize_enum(["Available","Not Available"])(v)) if v is not None else None)),
        FieldSpec("water_supply", "Water Supply", "Utilities, Parking & Description", True, True, RESIDENTIAL_TYPES, "enum", ["Municipal", "Borewell", "Both"], normalize_enum(["Municipal", "Borewell", "Both"])),
        FieldSpec("gas_pipeline", "Gas Pipeline", "Utilities, Parking & Description", True, True, RESIDENTIAL_TYPES, "bool", [], normalize_bool),
        FieldSpec("description", "Property Description", "Utilities, Parking & Description", False, True, ALL_PROPERTY_TYPES, "text", [], normalize_text, "Optional; can be drafted by LLM, max ~500 chars"),
    ]

    # Stage 5: Amenities
    specs += [
        FieldSpec("amenities", "Amenities", "Amenities", True, True, RESIDENTIAL_TYPES, "multienum", RESIDENTIAL_AMENITIES, normalize_list_enum(RESIDENTIAL_AMENITIES)),
        FieldSpec("amenities", "Amenities", "Amenities", True, True, COMMERCIAL_TYPES, "multienum", COMMERCIAL_AMENITIES, normalize_list_enum(COMMERCIAL_AMENITIES)),
    ]

    # Stage 6: Seller Intent
    specs += [
        FieldSpec("listing_intent", "Listing Intent", "Seller Intent", True, True, ALL_PROPERTY_TYPES, "enum", ["Sell", "Rent", "Lease"], normalize_enum(["Sell", "Rent", "Lease"])),
        FieldSpec("timeline", "Timeline to Close", "Seller Intent", True, True, ALL_PROPERTY_TYPES, "enum", ["Immediately", "Within 1 month", "1-3 months", "3+ months"], normalize_enum(["Immediately", "Within 1 month", "1-3 months", "3+ months"])),
        FieldSpec("negotiable", "Price Negotiable?", "Seller Intent", True, True, ALL_PROPERTY_TYPES, "bool", [], normalize_bool),
        FieldSpec("additional_info", "Additional Info", "Seller Intent", False, True, COMMERCIAL_TYPES, "text", [], normalize_text),
    ]

    # Stage 7: Pricing & Fee Consent
    specs += [
        FieldSpec("expected_price", "Expected Price (INR)", "Pricing & Fee Consent", True, True, ALL_PROPERTY_TYPES, "price", [], normalize_indian_price),
        FieldSpec("maintenance_charges", "Maintenance Charges (INR/month)", "Pricing & Fee Consent", False, True, ALL_PROPERTY_TYPES, "price", [], normalize_indian_price),
        FieldSpec("tax_inclusive", "Tax Inclusive", "Pricing & Fee Consent", True, True, ALL_PROPERTY_TYPES, "enum", ["Including taxes", "Excluding taxes"], normalize_enum(["Including taxes", "Excluding taxes"])),
        FieldSpec("fee_consent", "Platform Fee Consent", "Pricing & Fee Consent", True, False, ALL_PROPERTY_TYPES, "bool", [], normalize_bool, "Must be explicit YES in AWAITING_FEE_CONSENT"),
        FieldSpec("tc_consent", "Terms & Conditions Consent", "Pricing & Fee Consent", True, False, ALL_PROPERTY_TYPES, "bool", [], normalize_bool, "Must be explicit YES in AWAITING_FEE_CONSENT"),
    ]

    # Stage 8: Included Furnishings (conditional)
    specs += [
        FieldSpec("included_furnishings", "Included Furnishings", "Included Furnishings", True, True, ALL_PROPERTY_TYPES, "multienum", ["Beds", "Wardrobes", "Sofa", "Dining Table", "AC", "Fridge", "Washing Machine", "TV", "Modular Kitchen", "Geyser"], normalize_list_enum(["Beds", "Wardrobes", "Sofa", "Dining Table", "AC", "Fridge", "Washing Machine", "TV", "Modular Kitchen", "Geyser"])),
    ]

    # Stage 9: Media & Legal Docs
    specs += [
        FieldSpec("photos", "Property Photos", "Media & Legal Docs", False, True, ALL_PROPERTY_TYPES, "list", [], lambda v: v if isinstance(v, list) else ([] if v is None else [v])),
        FieldSpec("video", "Property Video", "Media & Legal Docs", False, True, ALL_PROPERTY_TYPES, "text", [], normalize_text),
    ]
    for doc in LEGAL_DOC_TYPES:
        specs.append(FieldSpec(doc, doc.replace("_", " ").title(), "Media & Legal Docs", True, True, ALL_PROPERTY_TYPES, "text", [], normalize_text, "Uploaded document reference/path"))

    return specs


FIELD_SPECS = build_field_specs()


def get_field_specs(property_type: Optional[str] = None, stage: Optional[str] = None, llm_writable_only: bool = False) -> list[FieldSpec]:
    out = []
    for spec in FIELD_SPECS:
        if stage and spec.stage != stage:
            continue
        if llm_writable_only and not spec.llm_writable:
            continue
        if property_type is None:
            # include all specs; caller can decide. For llm schema before property type, include common+all.
            out.append(spec)
        else:
            if is_field_applicable(spec, property_type):
                out.append(spec)
    # dedupe by (name, stage) keeping first - amenities has two specs same name different property types
    dedup = []
    seen = set()
    for s in out:
        k = (s.name, s.stage, tuple(s.property_types or []))
        if k in seen:
            continue
        seen.add(k)
        dedup.append(s)
    return dedup


def get_stage_fields(stage: str, property_type: Optional[str]) -> list[FieldSpec]:
    return [s for s in get_field_specs(property_type) if s.stage == stage and is_field_applicable(s, property_type)]


def normalize_value(spec: FieldSpec, value: Any) -> Any:
    try:
        return spec.normalizer(value)
    except Exception:
        return _clean_str(value)


def validate_field(spec: FieldSpec, value: Any) -> Optional[str]:
    if value is None or value == "" or value == []:
        return f"{spec.label} is required" if spec.required else None
    if spec.field_type == "enum" and spec.enum_values and value not in spec.enum_values:
        return f"{spec.label} must be one of: {', '.join(spec.enum_values)}"
    if spec.field_type == "multienum" and spec.enum_values:
        if not isinstance(value, list):
            return f"{spec.label} must be a list"
        bad = [v for v in value if v not in spec.enum_values]
        if bad:
            return f"{spec.label} has invalid values: {', '.join(map(str,bad))}"
    if spec.field_type in {"int", "float", "price"}:
        try:
            num = float(value)
            if num < 0:
                return f"{spec.label} cannot be negative"
        except Exception:
            return f"{spec.label} must be a number"
    if spec.name == "pincode" and value is not None:
        digits = re.sub(r"\D", "", str(value))
        if len(digits) != 6:
            return "Pincode must be 6 digits"
    return None
