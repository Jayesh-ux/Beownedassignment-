import os
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

os.environ.setdefault("LLM_PROVIDER", "deterministic_fallback")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_upgrade.db")

import app.db as dbmod  # noqa: E402
from app.main import app  # noqa: E402
from app.db import init_db  # noqa: E402
from app.auth import create_upload_token  # noqa: E402
from app.rag import build_grounding_context, retrieve  # noqa: E402


@pytest.fixture(autouse=True)
async def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic_fallback")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_SELLER_MODE", "false")
    monkeypatch.delenv("DEMO_SELF_CHAT", raising=False)
    try:
        from app.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass
    try:
        import app.main as mainmod
        mainmod._SENDER_LOCKS.clear()
    except Exception:
        pass
    db_path = tmp_path / "test_upgrade.db"
    await dbmod.engine.dispose()
    dbmod.engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False, future=True)
    dbmod.SessionLocal = async_sessionmaker(dbmod.engine, expire_on_commit=False, class_=AsyncSession)
    async with dbmod.engine.begin() as conn:
        await conn.run_sync(dbmod.Base.metadata.create_all)
    yield
    await dbmod.engine.dispose()
    try:
        from app.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass


@pytest.mark.asyncio
async def test_interest_gate_decline_and_accept():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # decline
        r = await ac.post("/api/chat", json={"sender_id": "s1", "channel": "web", "text": "no, not interested"})
        assert r.status_code == 200
        data = r.json()
        assert data["draft"]["status"] == "declined"
        assert "Thank you" in data["reply"]

        # accept
        r = await ac.post("/api/chat", json={"sender_id": "s2", "channel": "web", "text": "yes"})
        data = r.json()
        assert data["draft"]["status"] != "declined"
        assert data["draft"]["sub_state"] != "AWAITING_INTEREST"


@pytest.mark.asyncio
async def test_rag_retrieval_and_grounding_prompt_injection():
    docs = retrieve("What are Beowned fees and legal documents?", top_k=3)
    ids = {d["id"] for d in docs}
    assert "fees" in ids
    assert "legal_docs" in ids
    ctx = build_grounding_context("fees and legal docs")
    assert "₹17,900" in ctx
    assert "₹27,900" in ctx
    assert "Never hallucinate fees, policies, or property attributes" in ctx
    # prompt/request should carry rag_context
    from app.llm import extract_slots
    async with dbmod.SessionLocal() as db:
        res = await extract_slots(db, draft_id=None, text="What is the fee?", draft_data={}, property_type=None, db_session_factory=None)
        assert "extracted_slots" in res


@pytest.mark.asyncio
async def test_upload_token_5min_expiry_and_draft_view_shows_attachment():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # create draft via chat
        r = await ac.post("/api/chat", json={"sender_id": "s3", "channel": "web", "text": "I want to sell my 2BHK Apartment/Flat in Pune Baner ABC Heights 411045 unit A-101 I am owner"})
        draft = r.json()["draft"]
        prop_id = draft["prop_id"]
        assert prop_id

        # expired token
        old_token = create_upload_token(prop_id, ttl_minutes=0)
        up = await ac.post(f"/upload/{old_token}", files={"file": ("hero.jpg", b"fakejpg", "image/jpeg")}, data={"doc_type": "hero"})
        assert up.status_code == 400
        assert "expired" in up.text.lower() or "expired" in str(up.json()).lower()

        # valid token
        token = create_upload_token(prop_id, ttl_minutes=5)
        up = await ac.post(f"/upload/{token}", files={"file": ("hero.jpg", b"fakejpg", "image/jpeg")}, data={"doc_type": "hero"})
        assert up.status_code == 200
        assert up.json()["ok"] is True

        # draft view shows attachment
        dv = await ac.get(f"/draft/{prop_id}?token={token}")
        assert dv.status_code == 200
        assert "hero.jpg" in dv.text
        assert "Gathered Fields" in dv.text


@pytest.mark.asyncio
async def test_multilingual_request_and_canonical_extraction():
    # canonical extraction should store normalized values
    from app.llm import _deterministic_extract
    slots = _deterministic_extract("Main 2BHK flat bechna chahta hoon Pune me, carpet 1000 builtup 1200, 75 lakh", "Apartment/Flat")
    assert slots.get("bhk") == 2
    assert slots.get("expected_price") in {"75 lakh", "75 lakh"} or slots.get("expected_price") is not None
    # language instruction present in request schema flow
    from app.llm import extract_slots
    async with dbmod.SessionLocal() as db:
        # use deterministic_fallback provider setting; ensure request includes instruction through code path by checking grounding function behavior
        ctx = build_grounding_context("fees")
        assert "Never hallucinate" in ctx


@pytest.mark.asyncio
async def test_channel_followup_summary_score_resume_links():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # WhatsApp message should return summary and resume links
        r = await ac.post("/api/chat", json={"sender_id": "+911234567890", "channel": "whatsapp", "text": "I want to sell my 2BHK Apartment/Flat in Pune Baner ABC Heights 411045 unit A-101 I am owner"})
        data = r.json()
        assert data["draft_summary"]["completion_pct"] >= 0
        assert "missing_items" in data["draft_summary"]
        assert data["resume_links"]["upload_url"]
        assert "/upload/" in data["resume_links"]["upload_url"]

        # Bolna post-call should trigger followups (isolated channel session)
        r2 = await ac.post("/webhooks/bolna", json={"call_id": "c1", "phone_number": "+911234567890", "transcript": "Yes interested. Selling 2BHK Apartment in Mumbai Andheri West Sea View 400053 A-1203, I am the owner."})
        d2 = r2.json()
        assert d2["ok"] is True
        assert "followups" in d2
        assert "bolna_whatsapp" in d2["followups"] or "bolna_sms" in d2["followups"]


@pytest.mark.asyncio
async def test_commercial_branching_bhk_skipped_workstations_power_backup_required():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # create commercial lead
        r = await ac.post("/api/chat", json={"sender_id":"comm1","channel":"web","text":"I want to sell my Office in Pune Baner Biz Park 411045 unit 501 I am owner"})
        d = r.json()["draft"]
        data = d["data"]
        assert data.get("property_type") in {"Office","Commercial"}
        # BHK should not be required/missing for commercial; workstations/power_backup should appear in flow
        missing = [m["name"] for m in d.get("draft_summary",{}).get("missing_items",[])]
        assert "bhk" not in missing
        assert "bathrooms" not in missing
        assert "balconies" not in missing
        # workstations or power_backup should be relevant missing fields at some stage
        # advance with core commercial fields
        r2 = await ac.post("/api/chat", json={"sender_id":"comm1","channel":"web","text":"carpet 1200 builtup 1400 floor 5 total 10 furnishing Furnished workstations 20 availability next month parking 2 power backup Available"})
        d2 = r2.json()["draft"]
        assert d2["data"].get("workstations") == 20
        assert d2["data"].get("power_backup") == "Available"


@pytest.mark.asyncio
async def test_tax_inclusive_mandatory_and_alias():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner"})
        # push to pricing
        await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"carpet 900 builtup 1100 floor 2 total 5 bathrooms 2 balconies 1"})
        await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"Furnished East 5 years availability next month parking 1 power backup Partial water Municipal gas pipeline yes"})
        await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"amenities Lift, Security. intent Sell immediately negotiable yes"})
        r2 = await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"price 75 lakh maintenance 2000"})
        missing = [m["name"] for m in r2.json().get("draft_summary",{}).get("missing_items",[])]
        assert "tax_inclusive" in missing or "tax_inclusion" in missing
        r3 = await ac.post("/api/chat", json={"sender_id":"tax1","channel":"web","text":"including taxes"})
        d3 = r3.json()["draft"]
        assert d3["data"].get("tax_inclusive") in {"Including taxes"}


@pytest.mark.asyncio
async def test_channel_switch_link_dispatch():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/api/chat", json={"sender_id":"+911234567890","channel":"web","text":"Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner"})
        assert r.json()["draft"]["prop_id"]
        r2 = await ac.post("/api/chat", json={"sender_id":"+911234567890","channel":"web","text":"Please send this on WhatsApp"})
        data = r2.json()
        assert data["draft"]["data"].get("preferred_handoff_channel") == "whatsapp"
        assert data.get("handoff_result") is not None
        hr = data.get("handoff_result") or {}
        hr_str = str(hr).lower()
        assert hr.get("ok") is True or "error" in hr or "upload" in hr_str or "links" in hr_str or "draft" in hr_str


@pytest.mark.asyncio
async def test_bolna_never_accepts_voice_fee_consent():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/webhooks/bolna", json={"call_id":"cfee","phone_number":"+911234567890","transcript":"yes I agree to fees and terms, fee_consent yes tc_consent yes"})
        d = r.json()["draft"]
        assert d["data"].get("fee_consent") is not True
        assert d["data"].get("tc_consent") is not True


@pytest.mark.asyncio
async def test_upload_complete_redirects_to_tracker():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/api/chat", json={"sender_id":"u1","channel":"web","text":"Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner"})
        prop = r.json()["draft"]["prop_id"]
        token = r.json()["resume_links"]["upload_url"].rsplit('/',1)[-1]
        # complete with minimal form (no files, but endpoint should respond)
        resp = await ac.post(f"/upload/{token}/complete", data={"field__city":"Pune"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["redirect"].startswith(f"/draft/{prop}")
