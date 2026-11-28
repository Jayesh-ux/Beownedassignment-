from __future__ import annotations

from typing import Any

import httpx

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class WhatsAppAdapter(ChannelAdapter):
    channel_name = "whatsapp"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        if not settings.is_test_number_allowed(response.to):
            return {"ok": False, "skipped": True, "reason": "test_number_not_allowed"}
        if not settings.waakg_base_url:
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text}
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{settings.waakg_base_url.rstrip('/')}/send-message",
                json={"to": response.to, "message": response.text},
                headers={"Authorization": f"Bearer {settings.waakg_api_key}"} if settings.waakg_api_key else None,
            )
            return {"ok": r.is_success, "status_code": r.status_code, "body": r.text[:500]}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("from") or payload.get("sender") or payload.get("wa_id") or "unknown")
        text = str(payload.get("text") or payload.get("message") or payload.get("body") or "")
        return IncomingEvent(sender_id=sender, channel="whatsapp", text=text, metadata=payload, event_id=str(payload.get("id") or payload.get("message_id") or ""))
