from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Protocol


@dataclass
class IncomingEvent:
    sender_id: str
    channel: str  # web|whatsapp|sms|email|bolna|voice
    text: str = ""
    media_urls: list[str] = field(default_factory=list)
    geo_pin: Optional[dict[str, float]] = None
    prop_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    event_id: Optional[str] = None


@dataclass
class OutgoingResponse:
    text: str
    channel: str
    to: str
    buttons: list[dict[str, Any]] = field(default_factory=list)
    media_urls: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class ChannelAdapter(Protocol):
    channel_name: str

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        ...

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        ...
