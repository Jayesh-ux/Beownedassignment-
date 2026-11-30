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
        # Outbound email disabled to avoid spamming; keep as mock/skip.
        return {"ok": True, "mock": True, "skipped": True, "reason": "email_outbound_disabled", "channel": self.channel_name, "to": to, "subject": str((response.metadata or {}).get("subject") or "Beowned Draft Summary & 5-min Completion Link")}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("from") or payload.get("sender") or "unknown")
        text = str(payload.get("text") or payload.get("body") or payload.get("subject") or "")
        return IncomingEvent(sender_id=sender, channel="email", text=text, metadata=payload, event_id=str(payload.get("message_id") or ""))
