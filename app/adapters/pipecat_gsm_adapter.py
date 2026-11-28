from __future__ import annotations

import shutil
import subprocess
from typing import Any

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class PipecatGSMAdapter(ChannelAdapter):
    """Lightweight browser WebSocket/WebRTC voice flow + optional Termux dial hook + GSM simulator.

    Prototype note: non-rooted Android blocks direct VOICE_UPLINK injection into cellular calls.
    This adapter provides a browser voice path and a simulated/dial-hook interface.
    """

    channel_name = "voice"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        result: dict[str, Any] = {"ok": True, "channel": self.channel_name, "mode": "browser_ws_sim"}
        if settings.enable_termux_dial_hook and settings.is_test_number_allowed(response.to):
            cmd = settings.termux_dial_command
            if shutil.which(cmd):
                try:
                    subprocess.Popen([cmd, response.to])  # noqa: S603
                    result["termux_dial"] = "triggered"
                except Exception as e:  # noqa: BLE001
                    result["termux_dial_error"] = str(e)
            else:
                result["termux_dial"] = "command_not_found"
        return result

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        return IncomingEvent(
            sender_id=str(payload.get("sender_id") or payload.get("from") or "voice-user"),
            channel="voice",
            text=str(payload.get("text") or payload.get("transcript") or ""),
            metadata=payload,
            event_id=str(payload.get("event_id") or ""),
        )
