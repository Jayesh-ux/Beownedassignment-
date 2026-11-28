from __future__ import annotations

from typing import Any

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse


class WebAdapter(ChannelAdapter):
    channel_name = "web"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        return {"ok": True, "channel": self.channel_name, "response": response.__dict__}

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        return IncomingEvent(
            sender_id=str(payload.get("sender_id") or payload.get("session_id") or "web-anon"),
            channel="web",
            text=str(payload.get("text") or ""),
            media_urls=list(payload.get("media_urls") or []),
            geo_pin=payload.get("geo_pin"),
            prop_id=payload.get("prop_id"),
            metadata=payload.get("metadata") or {},
            event_id=payload.get("event_id"),
        )
