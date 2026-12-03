from __future__ import annotations

from typing import Any

import httpx

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class BolnaAdapter(ChannelAdapter):
    channel_name = "bolna"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        # Bolna handles live call; outbound "send" is typically a dial trigger.
        settings = get_settings()
        if settings.app_env == "test":
            return {"ok": True, "mock": True, "channel": self.channel_name, "action": "dial", "to": response.to}
        if not settings.is_test_number_allowed(response.to):
            return {"ok": False, "skipped": True, "reason": "test_number_not_allowed"}
        if not settings.bolna_api_key or not settings.bolna_agent_id:
            return {"ok": True, "mock": True, "channel": self.channel_name, "action": "dial", "to": response.to}
        # Minimal placeholder for Bolna call trigger; actual API shape may vary by account.
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{settings.bolna_base_url.rstrip('/')}/call",
                headers={"Authorization": f"Bearer {settings.bolna_api_key}"},
                json={"agent_id": settings.bolna_agent_id, "recipient_phone_number": response.to},
            )
            return {"ok": r.is_success, "status_code": r.status_code, "body": r.text[:500]}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        sender = str(payload.get("phone_number") or payload.get("from") or payload.get("caller") or "unknown")
        text = str(payload.get("transcript") or payload.get("text") or payload.get("summary") or "")
        return IncomingEvent(
            sender_id=sender,
            channel="bolna",
            text=text,
            metadata=payload,
            event_id=str(payload.get("id") or payload.get("call_id") or payload.get("execution_id") or ""),
        )
