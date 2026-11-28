from app.state import advance_draft, apply_updates, compute_progress, handle_fee_consent_message, get_next_missing_fields


def base_draft():
    return {
        "id": "d1",
        "prop_id": None,
        "property_type": None,
        "stage": "Property Type & Location",
        "sub_state": None,
        "status": "collecting_details",
        "completion_pct": 0.0,
        "data": {},
        "admin_flags": [],
        "validation_errors": [],
    }


def test_prop_id_minted_after_stage_1():
    d = base_draft()
    d["data"] = {
        "property_type": "Apartment/Flat",
        "city": "Pune",
        "locality": "Baner",
        "society": "ABC Heights",
        "pincode": "411045",
        "unit_number": "A-101",
        "is_owner": True,
    }
    d = advance_draft(d, prop_seq=123)
    assert d["prop_id"] == "PROP-000123"


def test_non_owner_flags_poa():
    d = base_draft()
    d["data"] = {
        "property_type": "Apartment/Flat", "city": "Pune", "locality": "Baner", "society": "S", "pincode": "411045", "unit_number": "1", "is_owner": False,
    }
    d = advance_draft(d, prop_seq=1)
    assert "NON_OWNER_POA_VERIFICATION" in d["admin_flags"]


def test_cross_field_validations():
    d = base_draft()
    d["data"] = {"property_type": "Apartment/Flat", "carpet_area": 1200, "built_up_area": 1000, "floor_number": 5, "total_floors": 3}
    d = advance_draft(d)
    assert "carpet_area must be <= built_up_area" in d["validation_errors"]
    assert "floor_number must be <= total_floors" in d["validation_errors"]


def test_unfurnished_skips_stage_8():
    d = base_draft()
    d["property_type"] = "Apartment/Flat"
    d["data"] = {
        "property_type": "Apartment/Flat", "city": "Pune", "locality": "Baner", "society": "S", "pincode": "411045", "unit_number": "1", "is_owner": True,
        "bhk": 2, "bathrooms": 2, "balconies": 1, "carpet_area": 900, "built_up_area": 1100, "floor_number": 3, "total_floors": 10,
        "furnishing": "Unfurnished", "facing": "East", "property_age_years": 5, "availability_date": "2026-12-01",
        "parking": "1", "power_backup": "Partial", "water_supply": "Municipal", "gas_pipeline": True,
        "amenities": ["Lift", "Security"], "listing_intent": "Sell", "timeline": "Immediately", "negotiable": True,
        "expected_price": 10000000, "maintenance_charges": 3000, "tax_inclusion": "Including taxes",
        "fee_consent": True, "tc_consent": True,
        # legal docs missing -> should go to Media & Legal Docs, not Included Furnishings
    }
    d = advance_draft(d, prop_seq=2)
    assert d["stage"] == "Media & Legal Docs"


def test_fee_consent_lock_only_explicit_yes():
    d = base_draft()
    d["sub_state"] = "AWAITING_FEE_CONSENT"
    d["data"] = {"property_type": "Apartment/Flat"}
    d = handle_fee_consent_message(d, "maybe", "web")
    assert d["sub_state"] == "AWAITING_FEE_CONSENT"
    assert d["data"].get("fee_consent") is not True

    d = handle_fee_consent_message(d, "YES", "whatsapp")
    assert d["sub_state"] is None
    assert d["data"]["fee_consent"] is True
    assert d["data"]["tc_consent"] is True
    assert d["fee_consent_channel"] == "whatsapp"
    assert d["fee_consent_at"]


def test_apply_updates_respects_llm_writable():
    d = base_draft()
    d["data"] = {"property_type": "Apartment/Flat"}
    d = apply_updates(d, {"fee_consent": True, "expected_price": "75 lakh"}, source="llm")
    assert d["data"].get("fee_consent") is None
    assert d["data"].get("expected_price") == 7_500_000
    assert "fee_consent" in d["rejected_updates"]


def test_progress_reaches_100_with_core_and_legal_docs():
    d = base_draft()
    d["property_type"] = "Apartment/Flat"
    d["data"] = {
        "property_type": "Apartment/Flat", "city": "Pune", "locality": "Baner", "society": "S", "pincode": "411045", "unit_number": "1", "is_owner": True,
        "bhk": 2, "bathrooms": 2, "balconies": 1, "carpet_area": 900, "built_up_area": 1100, "floor_number": 3, "total_floors": 10,
        "furnishing": "Unfurnished", "facing": "East", "property_age_years": 5, "availability_date": "2026-12-01",
        "parking": "1", "power_backup": "Partial", "water_supply": "Municipal", "gas_pipeline": True,
        "amenities": ["Lift"], "listing_intent": "Sell", "timeline": "Immediately", "negotiable": True,
        "expected_price": 10000000, "tax_inclusion": "Including taxes", "fee_consent": True, "tc_consent": True,
        "index_2": "doc1", "agreement_for_sale": "doc2", "possession_letter": "doc3", "share_certificate": "doc4", "society_noc": "doc5",
    }
    d = advance_draft(d, prop_seq=9)
    assert d["completion_pct"] == 100.0
    assert d["status"] == "pending_human_review"
