import asyncio
import os
import re

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("LLM_PROVIDER", "deterministic_fallback")

import app.db as dbmod  # noqa: E402
from app.adapters.base import IncomingEvent  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import _ensure_processed_messages_table, app, process_event  # noqa: E402
from app.state import build_completion_summary  # noqa: E402


@pytest.fixture(autouse=True)
async def isolated_env(tmp_path, monkeypatch):
    # env isolation
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic_fallback")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_SELF_CHAT", "0")
    monkeypatch.setenv("ALLOWED_TEST_NUMBERS", "917821816193,+911234567890")
    monkeypatch.delenv("DEMO_SELLER_MODE", raising=False)
    get_settings.cache_clear()

    # reset module-level stores/caches
    try:
        import app.main as mainmod
        mainmod._SENDER_LOCKS.clear()
    except Exception:
        pass
    try:
        from app.llm import _bridge_queue
        # best-effort clear; if not possible, ignore
        while not _bridge_queue.empty():
            _bridge_queue.get_nowait()
    except Exception:
        pass

    # fresh DB per test
    db_path = tmp_path / "test.db"
    await dbmod.engine.dispose()
    dbmod.engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False, future=True)
    dbmod.SessionLocal = async_sessionmaker(dbmod.engine, expire_on_commit=False, class_=AsyncSession)
    async with dbmod.engine.begin() as conn:
        await conn.run_sync(dbmod.Base.metadata.create_all)
    await _ensure_processed_messages_table()

    yield

    # teardown
    try:
        import app.main as mainmod
        mainmod._SENDER_LOCKS.clear()
    except Exception:
        pass
    get_settings.cache_clear()
    await dbmod.engine.dispose()
    # remove any leftover sqlite files
    for p in [db_path, tmp_path / "test.db-shm", tmp_path / "test.db-wal"]:
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


@pytest.mark.asyncio
async def test_same_message_id_twice_one_reply(monkeypatch):
    sent = []

    async def fake_send(self, resp):
        sent.append({"to": resp.to, "text": resp.text, "meta": resp.metadata})
        return {"ok": True}

    async def fake_extract(*args, **kwargs):
        return {"extracted_slots": {}, "assistant_reply": "Got it.", "provider": "test", "fallback_used": False}

    monkeypatch.setattr("app.main.WhatsAppAdapter.send", fake_send)
    monkeypatch.setattr("app.main.extract_slots", fake_extract)

    created_tasks = []
    real_create_task = asyncio.create_task

    def capture_task(coro):
        t = real_create_task(coro)
        created_tasks.append(t)
        return t

    monkeypatch.setattr("app.main.asyncio.create_task", capture_task)

    payload = {
        "event": "message.received",
        "data": {
            "key": {"id": "MSG_DUP_1", "fromMe": False, "remoteJid": "917821816193@s.whatsapp.net"},
            "message": {"conversation": "price 3800000"},
            "pushName": "Test",
        },
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r1 = await ac.post("/webhooks/waakg", json=payload)
        r2 = await ac.post("/webhooks/waakg", json=payload)

    if created_tasks:
        await asyncio.gather(*created_tasks, return_exceptions=True)
    await asyncio.sleep(0)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json().get("queued") is True
    assert r2.json().get("reason") == "duplicate_message"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_fromme_ignored_by_default(monkeypatch):
    monkeypatch.setenv("DEMO_SELF_CHAT", "0")
    get_settings.cache_clear()

    payload = {
        "event": "message.received",
        "data": {
            "key": {"id": "MSG_FROMME_1", "fromMe": True, "remoteJid": "917821816193@s.whatsapp.net"},
            "message": {"conversation": "hello"},
            "pushName": "Test",
        },
    }
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/webhooks/waakg", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body.get("ignored") is True
    assert body.get("reason") == "from_me_or_group"


@pytest.mark.asyncio
async def test_hi_never_saved_as_city(monkeypatch):
    async def fake_extract(*args, **kwargs):
        return {"extracted_slots": {"city": "Hi"}, "assistant_reply": "", "provider": "test", "fallback_used": False}

    monkeypatch.setattr("app.main.extract_slots", fake_extract)

    async with dbmod.SessionLocal() as db:
        ev = IncomingEvent(channel="whatsapp", sender_id="917821816193@s.whatsapp.net", text="Hi", event_id="evt_hi_1", metadata={"skip_auto_followup": True})
        result = await process_event(db, ev)

    draft = result.get("draft") or {}
    data = draft.get("data") or {}
    assert data.get("city") is None
    assert str(data.get("city") or "").lower() != "hi"


@pytest.mark.asyncio
async def test_chat_pct_equals_draft_link_pct(monkeypatch):
    sent = []

    async def fake_send(self, resp):
        sent.append({"to": resp.to, "text": resp.text, "metadata": resp.metadata})
        return {"ok": True}

    async def fake_extract(*args, **kwargs):
        text = kwargs.get("text") or ""
        draft_data = kwargs.get("draft_data") or {}
        slots = {}
        low = text.lower()
        # Provide broad set; validator will accept valid ones.
        base = {
            "property_type": "Apartment/Flat", "bhk": 2, "bedrooms": 2, "bathrooms": 2, "balconies": 1,
            "furnishing": "Unfurnished", "parking_available": "Yes", "is_owner": True,
            "asking_price": 3800000, "price_negotiable": "Yes", "carpet_area": 650, "built_up_area": 750,
            "super_built_up_area": 800, "floor_number": 2, "total_floors": 7, "facing": "East",
            "property_age": "1-5 years", "property_age_years": 3, "maintenance_charges": 1500,
            "possession_status": "Ready to move", "description": "Well maintained apartment",
            "city": "Ambernath West", "locality": "Chikloli", "society": "Tharwani Meghna Montana",
            "unit_number": "201", "pincode": "421505", "listing_type": "Resale", "ownership_type": "Freehold",
            "rera_status": "Not Applicable", "occupancy": "Vacant", "available_from": "Immediately",
            "availability_date": "Immediately", "parking": "Covered", "power_backup": "Partial",
            "water_supply": "Municipal", "gas_pipeline": "Yes", "amenities": ["Lift", "Security"],
            "listing_intent": "Sell", "timeline": "Within 1 month", "negotiable": "Yes",
            "expected_price": 3800000, "tax_inclusive": "Excluding taxes",
        }
        if "2bhk" in low or "ambernath" in low or "complete" in low:
            for k, v in base.items():
                if not draft_data.get(k):
                    slots[k] = v
        return {"extracted_slots": slots, "assistant_reply": "", "provider": "test", "fallback_used": False}

    monkeypatch.setattr("app.main.WhatsAppAdapter.send", fake_send)
    monkeypatch.setattr("app.main.extract_slots", fake_extract)

    created_tasks = []
    real_create_task = asyncio.create_task
    def capture_task(coro):
        t = real_create_task(coro)
        created_tasks.append(t)
        return t
    monkeypatch.setattr("app.main.asyncio.create_task", capture_task)

    payload = {
        "event": "message.received",
        "data": {
            "key": {"id": "MSG_PCT_1", "fromMe": False, "remoteJid": "917821816193@s.whatsapp.net"},
            "message": {"conversation": "2BHK Apartment in Ambernath West Tharwani Meghna Montana 421505 unit 201 owner"},
            "pushName": "Test",
        },
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/webhooks/waakg", json=payload)
    assert r.status_code == 200
    if created_tasks:
        await asyncio.gather(*created_tasks, return_exceptions=True)
    await asyncio.sleep(0)

    assert sent, "expected at least one WhatsApp reply"
    reply_text = sent[-1]["text"]

    # Extract completion % from reply
    m = re.search(r"(\d+(?:\.\d+)?)%", reply_text)
    reply_pct = float(m.group(1)) if m else None

    # Fetch draft from DB and compute draft-link/chat completion pct
    async with dbmod.SessionLocal() as db:
        from sqlalchemy import select
        from app.db import ListingDraft
        row = (await db.execute(select(ListingDraft).order_by(ListingDraft.created_at.desc()).limit(1))).scalar_one()
        draft = {
            "id": row.id, "prop_id": row.prop_id, "property_type": row.property_type,
            "stage": row.stage, "sub_state": row.sub_state, "status": row.status,
            "data": dict(row.data or {}),
        }
        summary = build_completion_summary(draft)
        prop_id = row.prop_id
        seller_id = row.seller_id
        channel = row.channel

    # Get draft link payload via resume link endpoint (HTML contains completion info) and summary API-like data
    from app.main import _resume_links
    links = _resume_links(prop_id, seller_id=seller_id, channel=channel)
    draft_url = links.get("draft_url")
    draft_link_pct = summary.get("chat_pct")

    # Fetch draft link page payload
    draft_page_pct = None
    if draft_url:
        # /draft/{prop_id}?token=...
        from urllib.parse import urlsplit
        parts = urlsplit(draft_url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            dr = await ac.get(path)
        if dr.status_code == 200:
            m2 = re.search(r"(\d+(?:\.\d+)?)%", dr.text)
            if m2:
                draft_page_pct = float(m2.group(1))

    # Ensure we have a reply completion %; if draft is chat-complete, bot may send link without %. Ask status.
    if reply_pct is None:
        payload2 = {
            "event": "message.received",
            "data": {
                "key": {"id": "MSG_PCT_2", "fromMe": False, "remoteJid": "917821816193@s.whatsapp.net"},
                "message": {"conversation": "what is missing?"},
                "pushName": "Test",
            },
        }
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r2 = await ac.post("/webhooks/waakg", json=payload2)
        assert r2.status_code == 200
        if created_tasks:
            await asyncio.gather(*created_tasks, return_exceptions=True)
        await asyncio.sleep(0)
        reply_text2 = sent[-1]["text"] if sent else ""
        m = re.search(r"(\d+(?:\.\d+)?)%", reply_text2)
        reply_pct = float(m.group(1)) if m else reply_pct
        reply_text = reply_text2 or reply_text

    # Compare reply completion % to draft-link/chat gating pct
    cmp_pct = draft_link_pct
    assert reply_pct is not None, f"no completion % in reply: {reply_text[:200]}"
    assert float(reply_pct) == float(cmp_pct)
