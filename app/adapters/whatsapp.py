from __future__ import annotations

from typing import Any

import httpx

from app.adapters.base import ChannelAdapter, IncomingEvent, OutgoingResponse
from app.config import get_settings


class WhatsAppAdapter(ChannelAdapter):
    channel_name = "whatsapp"

    async def _resolve_session(self, client: httpx.AsyncClient, base: str, headers: dict[str, str]) -> str | None:
        # WA-AKG v1.7.x: GET /api/sessions with X-API-Key
        settings = get_settings()
        preferred_id = (getattr(settings, "waakg_session_id", "") or "").strip()
        preferred_name = (getattr(settings, "waakg_session_name", "") or "").strip().lower()
        for path in ["/api/sessions", "/api/v1/sessions"]:
            try:
                r = await client.get(f"{base}{path}", headers=headers)
                if not r.is_success:
                    continue
                data = r.json()
                sessions = data.get("data") if isinstance(data, dict) else data
                if not isinstance(sessions, list):
                    continue
                chosen = None
                if preferred_id:
                    for s in sessions:
                        sid = str(s.get("sessionId") or s.get("id") or "")
                        if sid == preferred_id:
                            chosen = s
                            break
                if not chosen and preferred_name:
                    for s in sessions:
                        if str(s.get("name", "")).lower() == preferred_name:
                            chosen = s
                            break
                if not chosen:
                    for s in sessions:
                        if str(s.get("name", "")).lower() == "test1":
                            chosen = s
                            break
                if not chosen:
                    for s in sessions:
                        if str(s.get("status", "")).upper() in {"CONNECTED", "OPEN", "ACTIVE"}:
                            chosen = s
                            break
                if not chosen and sessions:
                    chosen = sessions[0]
                if chosen:
                    return str(chosen.get("sessionId") or chosen.get("id") or "")
            except Exception:
                continue
        return None

    @staticmethod
    def _to_jid(to: str) -> str:
        t = (to or "").strip()
        if "@" in t:
            return t
        digits = "".join(ch for ch in t if ch.isdigit())
        if digits.startswith("00"):
            digits = digits[2:]
        return f"{digits}@s.whatsapp.net"

    async def send(self, response: OutgoingResponse) -> dict[str, Any]:
        settings = get_settings()
        if settings.app_env == "test":
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text}
        if not settings.is_test_number_allowed(response.to):
            return {"ok": False, "skipped": True, "reason": "test_number_not_allowed"}
        if not settings.waakg_base_url:
            return {"ok": True, "mock": True, "channel": self.channel_name, "to": response.to, "text": response.text}

        base = settings.waakg_base_url.rstrip("/")
        headers = {"X-API-Key": settings.waakg_api_key} if settings.waakg_api_key else {}
        jid = self._to_jid(response.to)
        async with httpx.AsyncClient(timeout=30) as client:
            session_id = await self._resolve_session(client, base, headers)
            if not session_id:
                return {"ok": False, "error": "waakg_session_not_found"}
            # WA-AKG v1.7.x route: POST /api/messages/{sessionId}/{jid}/send
            url = f"{base}/api/messages/{session_id}/{jid}/send"
            r = await client.post(url, json={"message": {"text": response.text}}, headers=headers)
            body = r.text[:500]
            if r.is_success:
                return {"ok": True, "status_code": r.status_code, "body": body, "session_id": session_id}
            # fallback older pattern
            r2 = await client.post(f"{base}/send-message", json={"to": response.to, "message": response.text}, headers=headers)
            return {"ok": r2.is_success, "status_code": r2.status_code, "body": r2.text[:500], "session_id": session_id, "fallback": True, "primary_status": r.status_code, "primary_body": body}

    @staticmethod
    def _extract_text(data: dict[str, Any]) -> str:
        # WA-AKG v1.7.x normalized payload
        for key in ("content", "text", "body", "caption"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val
        msg = data.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg
        if isinstance(msg, dict):
            conv = msg.get("conversation")
            if isinstance(conv, str) and conv.strip():
                return conv
            ext = msg.get("extendedTextMessage")
            if isinstance(ext, dict):
                t = ext.get("text")
                if isinstance(t, str) and t.strip():
                    return t
            img = msg.get("imageMessage")
            if isinstance(img, dict):
                cap = img.get("caption")
                if isinstance(cap, str) and cap.strip():
                    return cap
        return ""

    async def receive(self, payload: dict[str, Any]) -> IncomingEvent:
        # WA-AKG webhook envelope: {event, sessionId, timestamp, data}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        key = data.get("key") if isinstance(data.get("key"), dict) else {}
        remote_jid = str(data.get("from") or key.get("remoteJid") or data.get("jid") or data.get("sender") or payload.get("from") or "unknown")
        sender_jid = str(data.get("sender") if isinstance(data.get("sender"), str) else remote_jid)
        text = self._extract_text(data)
        from_me = bool(key.get("fromMe") if "fromMe" in key else data.get("fromMe", False))
        is_group = bool(data.get("isGroup")) or remote_jid.endswith("@g.us")
        event_type = str(payload.get("event") or data.get("event") or "")
        event_id = str(key.get("id") or payload.get("id") or data.get("id") or "")
        metadata = {
            **payload,
            "_waakg": {
                "event": event_type,
                "fromMe": from_me,
                "isGroup": is_group,
                "remoteJid": remote_jid,
                "sender": sender_jid,
                "sessionId": payload.get("sessionId"),
            },
        }
        return IncomingEvent(sender_id=remote_jid, channel="whatsapp", text=text, metadata=metadata, event_id=event_id)
