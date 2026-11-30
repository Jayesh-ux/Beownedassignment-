from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "demo"
    app_secret: str = "change-me-in-production"
    base_url: str = "http://127.0.0.1:8000"
    database_url: str = "sqlite+aiosqlite:///./beowned.db"

    llm_provider: str = "agent_bridge"  # agent_bridge | env_api | deterministic_fallback
    llm_bridge_timeout_seconds: int = 8
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: int = 20

    allowed_test_numbers: str = "+911234567890"
    demo_mode: bool = True
    bypass_duplicate_review: bool = False

    waakg_base_url: str = ""
    waakg_api_key: str = ""
    waakg_webhook_secret: str = ""
    waakg_session_name: str = ""
    waakg_session_id: str = ""

    textbee_base_url: str = "https://api.textbee.dev/api/v1"
    textbee_api_key: str = ""
    textbee_device_id: str = ""
    textbee_webhook_secret: str = ""

    email_address: str = ""
    email_app_password: str = ""
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 587
    email_poll_seconds: int = 60

    bolna_api_key: str = ""
    bolna_agent_id: str = ""
    bolna_webhook_secret: str = ""
    bolna_base_url: str = "https://api.bolna.ai"

    enable_termux_dial_hook: bool = False
    termux_dial_command: str = "termux-telephony-call"
    upload_token_ttl_minutes: int = 5

    kb_path: str = "docs/beowned_kb.json"

    # Demo seller identity (assignment/testing workaround)
    demo_seller_mode: bool = True
    demo_self_chat: bool = False  # DEMO_SELF_CHAT=1 enables fromMe self-chat in demo
    demo_seller_id: str = "seller_demo_001"
    demo_seller_name: str = "Test Seller"
    demo_seller_phone: str = "+911234567890"
    demo_seller_email: str = "seller@test.local"

    @field_validator("llm_provider")
    @classmethod
    def validate_llm_provider(cls, v: str) -> str:
        allowed = {"agent_bridge", "env_api", "deterministic_fallback"}
        if v not in allowed:
            raise ValueError(f"llm_provider must be one of {sorted(allowed)}")
        return v

    @property
    def allowed_test_numbers_list(self) -> List[str]:
        raw = self.allowed_test_numbers or ""
        return [n.strip() for n in raw.split(",") if n.strip()]

    def is_test_number_allowed(self, number: str | None) -> bool:
        # In automated tests, allow to avoid breaking fixtures.
        if self.app_env == "test":
            return True
        # Always enforce allowlist when configured (safety: prevents accidental spam).
        allowed = self.allowed_test_numbers_list
        if allowed:
            if not number:
                return False
        else:
            if not self.demo_mode:
                return True
            if not number:
                return False
            return False
        raw = str(number).strip()
        # handle WA JIDs like 917821816193@s.whatsapp.net
        if "@" in raw:
            raw = raw.split("@", 1)[0]
        norm = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
        norm_digits = "".join(ch for ch in norm if ch.isdigit())
        allowed_norms = {"".join(ch for ch in n if ch.isdigit() or ch == "+") for n in allowed}
        allowed_digits = {"".join(ch for ch in n if ch.isdigit()) for n in allowed}
        return norm in allowed_norms or (norm_digits and norm_digits in allowed_digits)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
