from __future__ import annotations

from typing import Any

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class EmailAdapter(ChannelAdapter):
    channel_name = "email"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        # Demo-safe: do not actually send unless creds present; return mock.
        if not settings.smtp_host or not settings.email_address or not settings.email_app_password:
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "subject": "Beowned Onboarding", "text": response.text}
        # Real SMTP send can be added; keep simple/safe for now.
        return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text, "note": "SMTP send path stubbed for demo safety"}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("from") or payload.get("sender") or "unknown")
        text = str(payload.get("text") or payload.get("body") or payload.get("subject") or "")
        return IncomingEvent(sender_id=sender, channel="email", text=text, metadata=payload, event_id=str(payload.get("message_id") or ""))
