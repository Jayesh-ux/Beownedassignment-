from __future__ import annotations

from typing import Any

import httpx

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class SMSAdapter(ChannelAdapter):
    channel_name = "sms"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        if settings.app_env == "test":
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text}
        if not settings.is_test_number_allowed(response.to):
            return {"ok": False, "skipped": True, "reason": "test_number_not_allowed"}
        if not settings.textbee_api_key or not settings.textbee_device_id:
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text}
        url = f"{settings.textbee_base_url.rstrip('/')}/gateway/devices/{settings.textbee_device_id}/send-sms"
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json={"recipients": [response.to], "message": response.text}, headers={"x-api-key": settings.textbee_api_key})
            return {"ok": r.is_success, "status_code": r.status_code, "body": r.text[:500]}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("sender") or payload.get("from") or "unknown")
        text = str(payload.get("message") or payload.get("text") or "")
        return IncomingEvent(sender_id=sender, channel="sms", text=text, metadata=payload, event_id=str(payload.get("id") or ""))
