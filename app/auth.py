from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings


def _serializer() -> URLSafeTimedSerializer:
    settings = get_settings()
    return URLSafeTimedSerializer(settings.app_secret, salt="beowned-upload-token")


def create_upload_token(prop_id: str, ttl_minutes: Optional[int] = None, seller_id: str | None = None, channel: str | None = None) -> str:
    settings = get_settings()
    ttl = settings.upload_token_ttl_minutes if ttl_minutes is None else ttl_minutes
    payload = {
        "prop_id": prop_id,
        "purpose": "upload",
        "iat": datetime.now(timezone.utc).isoformat(),
        "ttl_minutes": ttl,
        "seller_id": seller_id,
        "channel": channel,
    }
    return _serializer().dumps(payload)


def verify_upload_token(token: str, prop_id: Optional[str] = None, seller_id: str | None = None) -> dict[str, Any]:
    settings = get_settings()
    global_max_age = settings.upload_token_ttl_minutes * 60
    try:
        payload = _serializer().loads(token, max_age=max(global_max_age, 24 * 3600))
    except SignatureExpired as e:
        raise ValueError("upload_token_expired") from e
    except BadSignature as e:
        raise ValueError("upload_token_invalid") from e

    # Enforce token-specific TTL (embedded) and global TTL cap
    try:
        iat = datetime.fromisoformat(payload.get("iat"))
        token_ttl_minutes = int(payload.get("ttl_minutes", settings.upload_token_ttl_minutes))
    except Exception as e:  # noqa: BLE001
        raise ValueError("upload_token_invalid") from e
    effective_max_age = min(global_max_age, token_ttl_minutes * 60)
    if effective_max_age <= 0:
        raise ValueError("upload_token_expired")
    age = (datetime.now(timezone.utc) - iat).total_seconds()
    if age > effective_max_age:
        raise ValueError("upload_token_expired")

    if payload.get("purpose") != "upload":
        raise ValueError("upload_token_invalid_purpose")
    token_prop = payload.get("prop_id")
    if not token_prop:
        raise ValueError("upload_token_missing_prop_id")
    if prop_id and token_prop != prop_id:
        raise ValueError("upload_token_prop_mismatch")
    token_seller = payload.get("seller_id")
    if seller_id and token_seller and token_seller != seller_id:
        raise ValueError("upload_token_seller_mismatch")
    return payload


def build_magic_upload_url(prop_id: str, base_url: Optional[str] = None, seller_id: str | None = None, channel: str | None = None) -> str:
    settings = get_settings()
    token = create_upload_token(prop_id, seller_id=seller_id, channel=channel)
    base = (base_url or settings.base_url).rstrip("/")
    return f"{base}/upload/{token}"
