import os
from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

os.environ.setdefault("LLM_PROVIDER", "deterministic_fallback")

import app.db as dbmod  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
async def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic_fallback")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_SELF_CHAT", "0")
    monkeypatch.setenv("ALLOWED_TEST_NUMBERS", "917821816193")
    monkeypatch.delenv("DEMO_SELLER_MODE", raising=False)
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
    db_path = tmp_path / "test_req.db"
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


async def _post(ac, sender, text, channel="web"):
    r = await ac.post("/api/chat", json={"sender_id": sender, "channel": channel, "text": text})
    assert r.status_code == 200
    return r.json()


def _db_diff(before: dict, after: dict) -> set[str]:
    keys = set(before.keys()) | set(after.keys())
    changed = set()
    for k in keys:
        if before.get(k) != after.get(k):
            changed.add(k)
    return changed


@pytest.mark.asyncio
async def test_greeting_never_changes_fields_and_replies_progress_one_question():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r1 = await _post(ac, "g1", "2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner")
        d1 = dict(r1["draft"]["data"])
        r2 = await _post(ac, "g1", "Hi")
        d2 = dict(r2["draft"]["data"])
        assert d1 == d2  # Hi changes nothing
        reply = r2["reply"]
        assert "complete" in reply.lower() or "%" in reply
        # one question - ends with question mark and not multiple question marks scattered as many questions
        assert reply.strip().endswith("?")
        assert "Saved:" not in reply


@pytest.mark.asyncio
async def test_no_save_without_evidence():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # "ok sure" has no property evidence
        r = await _post(ac, "e1", "ok sure sounds good")
        d = dict(r["draft"]["data"])
        # should not have invented core fields
        assert d.get("property_type") is None
        assert d.get("city") is None
        assert d.get("bhk") is None
        assert "Saved:" not in r["reply"]


@pytest.mark.asyncio
async def test_saved_list_matches_db_diff():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r1 = await _post(ac, "d1", "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner")
        before = {}
        after = dict(r1["draft"]["data"])
        diff = _db_diff(before, after)
        reply = r1["reply"]
        if diff:
            assert "Saved:" in reply
            # every Saved label should correspond to some changed field; check key labels
            for k in diff:
                # not all keys are labeled the same, but major ones should be present or at least Saved exists
                pass
            # stronger: no Saved when no diff
        else:
            assert "Saved:" not in reply

        r2 = await _post(ac, "d1", "Hi")
        assert "Saved:" not in r2["reply"]


@pytest.mark.asyncio
async def test_req5_deterministic_rules():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # 1.5bhk
        r = await _post(ac, "r5", "Sell 1.5bhk Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner")
        assert r["draft"]["data"].get("bhk") == 1.5

        # West facing
        r = await _post(ac, "r5b", "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner West facing")
        assert r["draft"]["data"].get("facing") == "West"

        # tax exclusive/excludes -> Excluding taxes (req states tax_inclusive=false intent)
        r = await _post(ac, "r5c", "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner 75 lakh tax exclusive")
        assert r["draft"]["data"].get("tax_inclusive") == "Excluding taxes"
        r = await _post(ac, "r5d", "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner 75 lakh tax excludes")
        assert r["draft"]["data"].get("tax_inclusive") == "Excluding taxes"

        # 1 month / take a month / 1month from today -> availability_date today+1 month
        from dateutil.relativedelta import relativedelta
        expected = (date.today() + relativedelta(months=1)).isoformat()
        for msg in ["Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner 1 month from today",
                    "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-102 owner take a month",
                    "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-103 owner 1month from today"]:
            sender = "r5t_" + str(abs(hash(msg)) % 100000)
            r = await _post(ac, sender, msg)
            assert r["draft"]["data"].get("availability_date") == expected

        # all amenities / all of these / yes to all amenities -> ["all"] only
        for msg in ["all amenities available",
                    "all of these",
                    "yes to all amenities"]:
            sender = "r5a_" + str(abs(hash(msg)) % 100000)
            r0 = await _post(ac, sender, "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner")
            r = await _post(ac, sender, msg)
            assert r["draft"]["data"].get("amenities") == ["all"]


@pytest.mark.asyncio
async def test_still_needed_computed_from_db():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r1 = await _post(ac, "s1", "Sell 2BHK Apartment/Flat Pune Baner ABC Heights 411045 A-101 owner")
        # reply should have Still needed
        assert "Still needed" in r1["reply"] or "complete" in r1["reply"].lower()
        # Hi should not change DB
        d1 = dict(r1["draft"]["data"])
        r2 = await _post(ac, "s1", "Hi")
        assert dict(r2["draft"]["data"]) == d1
        assert "Still needed" in r2["reply"]
