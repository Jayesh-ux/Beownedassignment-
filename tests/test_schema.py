from datetime import date

from app.schema import STAGES, LEGAL_DOC_TYPES, get_field_specs, get_stage_fields, normalize_date, normalize_indian_price, normalize_list_enum


def test_nine_stage_names_exact():
    assert STAGES == [
        "Property Type & Location",
        "Core Specs (Batch A)",
        "Core Specs (Batch B)",
        "Utilities, Parking & Description",
        "Amenities",
        "Seller Intent",
        "Pricing & Fee Consent",
        "Included Furnishings",
        "Media & Legal Docs",
    ]


def test_legal_docs_five():
    assert len(LEGAL_DOC_TYPES) == 5
    assert "index_2" in LEGAL_DOC_TYPES
    assert "society_noc" in LEGAL_DOC_TYPES


def test_normalize_indian_price():
    assert normalize_indian_price("1.5 Cr") == 15_000_000
    assert normalize_indian_price("75 lakh") == 7_500_000
    assert normalize_indian_price("₹ 50,000") == 50_000
    assert normalize_indian_price(1200000) == 1_200_000


def test_normalize_relative_dates():
    today = date(2026, 11, 28)
    assert normalize_date("today", today=today) == "2026-11-28"
    assert normalize_date("immediately", today=today) == "2026-11-28"
    assert normalize_date("next month", today=today) == "2026-12-28"
    assert normalize_date("1 Jan 2027", today=today) == "2027-01-01"


def test_residential_commercial_branching():
    res = get_stage_fields("Core Specs (Batch A)", "Apartment/Flat")
    names = {s.name for s in res}
    assert "bhk" in names
    assert "unit_office_number" not in names

    comm = get_stage_fields("Core Specs (Batch A)", "Office")
    cnames = {s.name for s in comm}
    assert "unit_office_number" in cnames
    assert "bhk" not in cnames


def test_llm_writable_flags_for_consents():
    specs = get_field_specs("Apartment/Flat", stage="Pricing & Fee Consent")
    by_name = {s.name: s for s in specs}
    assert by_name["fee_consent"].llm_writable is False
    assert by_name["tc_consent"].llm_writable is False
    assert by_name["expected_price"].llm_writable is True


def test_amenities_enum_normalizer():
    norm = normalize_list_enum(["Lift", "CCTV", "Gym"])
    assert norm("Lift, CCTV") == ["Lift", "CCTV"]
    assert norm(["gym", "Lift", "Unknown"]) == ["Gym", "Lift"]
