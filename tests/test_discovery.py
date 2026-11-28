from app.discovery import find_duplicate_candidates, score_duplicate


def test_high_confidence_duplicate():
    candidate = {
        "prop_id": "NEW",
        "society": "ABC Heights",
        "unit_number": "A-101",
        "pincode": "411045",
        "property_type": "Apartment/Flat",
        "bhk": 2,
        "carpet_area": 1000,
        "expected_price": 10000000,
    }
    existing = {
        "prop_id": "PROP-000001",
        "society": "ABC Heights",
        "unit_number": "A 101",
        "pincode": "411045",
        "property_type": "Apartment/Flat",
        "bhk": 2,
        "carpet_area": 980,
        "price": 10200000,
    }
    result = score_duplicate(candidate, existing)
    assert result["score"] >= 80
    assert result["band"] == "high"
    assert "same_pincode" in result["reasons"]


def test_low_match_not_flagged():
    candidate = {"society": "ABC Heights", "unit_number": "A-101", "pincode": "411045", "bhk": 2}
    existing = {"prop_id": "PROP-000099", "society": "XYZ Towers", "unit_number": "B-202", "pincode": "400001", "bhk": 3}
    matches = find_duplicate_candidates(candidate, [existing], threshold=55)
    assert matches == []
