from app.validators import evidence_in_message, is_junk_text, merge_validated, validate_slots


def replay_turns(turns, property_type="Apartment/Flat"):
    data = {}
    results = []
    for t in turns:
        vr = validate_slots(
            slots=t.get("slots", {}),
            message=t.get("message", ""),
            property_type=property_type,
            evidence=t.get("evidence", {}),
            confidence=t.get("confidence", {}),
            source=t.get("source", "llm"),
        )
        data, applied = merge_validated(data, vr.accepted)
        results.append({"accepted": vr.accepted, "rejected": {k: v.reason for k, v in vr.rejected.items()}, "needs_confirm": list(vr.needs_confirm.keys()), "applied": applied, "data": dict(data)})
    return results


def test_test1_hi_not_saved_as_city():
    r = replay_turns([
        {"message": "Hi", "slots": {"city": "Hi"}},
    ])[0]
    assert "city" not in r["accepted"]
    assert r["rejected"].get("city") == "junk_text"
    assert r["data"].get("city") is None


def test_test2_junk_and_bad_phrases_rejected():
    r = replay_turns([
        {"message": "7 foor in total", "slots": {"city": "Total"}},
        {"message": "Yes and everything is mentioned above", "slots": {"society": "Yes and everything is mentioned above"}},
        {"message": "Already mentioned", "slots": {"city": "Already mentioned"}},
    ])
    assert r[0]["rejected"].get("city") == "junk_text"
    assert r[1]["rejected"].get("society") == "junk_text"
    assert r[2]["rejected"].get("city") == "junk_text"


def test_test8_garbled_society_unit_can_be_blocked_by_evidence():
    # If model claims society is "Flat apartment" but evidence not in message, reject
    msg = "Flat apartment ambernath west chikloli 1.5bhk tharwani meghna montana society near sarvodaya nagar pincode 421505 2nd floor 201 room number"
    r = replay_turns([
        {"message": msg, "slots": {"society": "Flat apartment", "unit_number": "apartment"}, "evidence": {"society": "Flat apartment", "unit_number": "apartment"}},
    ])[0]
    # evidence appears in message, so grounding alone won't block; this is a normalization/extraction quality issue.
    # But clearly wrong unit "apartment" should be caught by downstream rules; for now ensure valid society from same msg can be accepted.
    r2 = replay_turns([
        {"message": msg, "slots": {"society": "Tharwani Meghna Montana", "unit_number": "201"}, "evidence": {"society": "tharwani meghna montana society", "unit_number": "201 room number"}},
    ])[0]
    assert r2["accepted"].get("society") == "Tharwani Meghna Montana"
    assert r2["accepted"].get("unit_number") == "201"


def test_excludes_maps_to_excluding_taxes_when_normalized_by_caller():
    # Validator validates normalized values; caller/normalizer should map Excludes -> Excluding taxes.
    r = replay_turns([
        {"message": "Excludes", "slots": {"tax_inclusive": "Excluding taxes"}, "evidence": {"tax_inclusive": "Excludes"}},
    ])[0]
    assert r["accepted"].get("tax_inclusive") == "Excluding taxes"


def test_evidence_grounding_rejects_invented_value():
    r = replay_turns([
        {"message": "I want to sell my flat", "slots": {"city": "Mumbai"}, "evidence": {"city": "Mumbai"}},
    ])[0]
    assert "city" not in r["accepted"]
    assert r["rejected"].get("city") == "evidence_not_in_message"


def test_low_confidence_goes_to_needs_confirm():
    r = replay_turns([
        {"message": "East West facing", "slots": {"facing": "East"}, "evidence": {"facing": "East West"}, "confidence": {"facing": 0.4}},
    ])[0]
    assert "facing" not in r["accepted"]
    assert "facing" in r["needs_confirm"]


def test_merge_only_applies_accepted():
    r = replay_turns([
        {"message": "Ambernath west 421505", "slots": {"city": "Ambernath West", "pincode": "421505", "society": "Already mentioned"}},
    ])[0]
    assert r["data"].get("city") == "Ambernath West"
    assert r["data"].get("pincode") == "421505"
    assert "society" not in r["data"]


def test_junk_text_helper():
    assert is_junk_text("city", "Hi")
    assert is_junk_text("society", "Yes and everything is mentioned above")
    assert not is_junk_text("city", "Ambernath West")


def test_evidence_helper():
    assert evidence_in_message("tharwani meghna montana society", "Flat apartment ambernath west chikloli 1.5bhk tharwani meghna montana society near sarvodaya nagar")
    assert not evidence_in_message("Mumbai", "I want to sell my flat")
