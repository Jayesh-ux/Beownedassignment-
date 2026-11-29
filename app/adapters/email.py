from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class EmailAdapter(ChannelAdapter):
    channel_name = "email"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        to = (response.to or "").strip()
        if not to:
            return {"ok": False, "error": "missing_to"}
        # allowlist for safety in demo
        if settings.demo_mode and settings.allowed_test_numbers_list:
            # email allowlist: allow configured email or any in ALLOWED_TEST_NUMBERS? We'll allow EMAIL_ADDRESS and explicit email in to
            allowed_emails = {settings.email_address.lower()} if settings.email_address else set()
            if to.lower() not in allowed_emails:
                return {"ok": False, "skipped": True, "reason": "email_not_allowed_in_demo"}
        if not settings.smtp_host or not settings.email_address or not settings.email_app_password:
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": to, "subject": "Beowned Onboarding", "text": response.text}

        subject = str((response.metadata or {}).get("subject") or "Beowned Draft Summary & 5-min Completion Link")
        msg = EmailMessage()
        msg["From"] = settings.email_address
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(response.text)

        def _send():
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
                s.starttls()
                s.login(settings.email_address, settings.email_app_password)
                s.send_message(msg)
        try:
            await asyncio.to_thread(_send)
            return {"ok": True, "channel": self.channel_name, "to": to, "subject": subject}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("from") or payload.get("sender") or "unknown")
        text = str(payload.get("text") or payload.get("body") or payload.get("subject") or "")
        return IncomingEvent(sender_id=sender, channel="email", text=text, metadata=payload, event_id=str(payload.get("message_id") or ""))
