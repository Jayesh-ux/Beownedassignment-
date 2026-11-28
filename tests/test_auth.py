import pytest

from app.auth import build_magic_upload_url, create_upload_token, verify_upload_token
from app.config import get_settings


def test_upload_token_round_trip():
    token = create_upload_token("PROP-000001")
    payload = verify_upload_token(token)
    assert payload["prop_id"] == "PROP-000001"
    assert payload["purpose"] == "upload"


def test_upload_token_prop_mismatch_rejected():
    token = create_upload_token("PROP-000001")
    with pytest.raises(ValueError):
        verify_upload_token(token, prop_id="PROP-000002")


def test_upload_token_expired(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "upload_token_ttl_minutes", 0)
    token = create_upload_token("PROP-000001", ttl_minutes=0)
    # token max_age becomes 0; should be expired/invalid immediately or on verify
    with pytest.raises(ValueError):
        verify_upload_token(token)


def test_magic_upload_url_contains_token():
    url = build_magic_upload_url("PROP-000123", base_url="http://localhost:8000")
    assert url.startswith("http://localhost:8000/upload/")
    token = url.rsplit("/", 1)[-1]
    payload = verify_upload_token(token, prop_id="PROP-000123")
    assert payload["prop_id"] == "PROP-000123"
