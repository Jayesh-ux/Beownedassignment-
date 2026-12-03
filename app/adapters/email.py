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
        # Controlled test: only allow this address.
        allowed_test_email = "hsinghjatin@gmail.com"
        if to.lower() != allowed_test_email:
            return {"ok": True, "mock": True, "skipped": True, "reason": "email_test_allowlist", "channel": self.channel_name, "to": to}
        if settings.app_env == "test":
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": to, "text": response.text}
        if not (settings.smtp_host and settings.email_address and settings.email_app_password):
            return {"ok": True, "mock": True, "skipped": True, "reason": "smtp_not_configured", "channel": self.channel_name, "to": to}
        subject = str((response.metadata or {}).get("subject") or "Beowned Property Listing Assistance")

        def _send():
            msg = EmailMessage()
            msg["From"] = settings.email_address
            msg["To"] = to
            msg["Subject"] = subject
            msg.set_content(response.text or "")
            with smtplib.SMTP(settings.smtp_host, int(settings.smtp_port), timeout=20) as s:
                s.starttls()
                s.login(settings.email_address, settings.email_app_password)
                s.send_message(msg)

        try:
            await asyncio.to_thread(_send)
            return {"ok": True, "channel": self.channel_name, "to": to}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "channel": self.channel_name, "to": to, "error": str(e)}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("from") or payload.get("sender") or "unknown")
        text = str(payload.get("text") or payload.get("body") or payload.get("subject") or "")
        return IncomingEvent(sender_id=sender, channel="email", text=text, metadata=payload, event_id=str(payload.get("message_id") or ""))
