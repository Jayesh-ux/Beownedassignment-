import os
import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

os.environ.setdefault("LLM_PROVIDER", "deterministic_fallback")

import app.db as dbmod  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
async def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic_fallback")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_SELF_CHAT", "0")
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
    db_path = tmp_path / "test_wa.db"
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
async def test_whatsapp_multiturn_no_repeat_and_saves():
    transport = ASGITransport(app=app)
    sender = "919930999935@s.whatsapp.net"
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        async def send(text):
            r = await ac.post("/api/chat", json={"sender_id":sender,"channel":"whatsapp","text":text,"metadata":{"skip_auto_followup":True}})
            assert r.status_code == 200
            return r.json()

        await send("Flat apartment ambernath west chikloli shivaji nagar 421505 1.5bhk 570 7 floor 7 floor total 1st floor")
        await send("2 bathrooms 4 balcony furnished 7 years age 1 month from today 38 lakh negotiable")
        await send("Water supply yes gas pipeline yes")
        j4 = await send("Tax exclusive amenities full TV fridge AC sofa bed")

        draft = (j4.get("draft") or {}).get("data") or {}
        assert draft.get("water_supply") in {"Municipal","Borewell","Both"}
        assert draft.get("gas_pipeline") is True
        am = draft.get("amenities") or []
        assert am == ["all"] or ("Lift" in am and "Security" in am)
        assert draft.get("tax_inclusive") == "Excluding taxes"
        assert draft.get("included_furnishings")
        missing = [m.get("name") for m in (j4.get("draft_summary") or {}).get("missing_items", [])]
        assert "water_supply" not in missing
        assert "gas_pipeline" not in missing
        assert "tax_inclusive" not in missing
