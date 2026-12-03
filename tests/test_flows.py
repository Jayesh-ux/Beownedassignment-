import os

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

os.environ["LLM_PROVIDER"] = "deterministic_fallback"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_beowned.db"

import app.db as dbmod  # noqa: E402
from app.main import app  # noqa: E402
from app.db import init_db  # noqa: E402


@pytest.fixture(autouse=True)
async def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic_fallback")
    try:
        from app.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass
    db_path = tmp_path / "test_beowned.db"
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
async def test_web_chat_creates_draft_and_extracts_slots():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/api/chat", json={"sender_id": "seller1", "channel": "web", "text": "I want to sell my 2BHK Apartment/Flat in Pune Baner ABC Heights 411045 unit A-101 I am owner"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        draft = data["draft"]
        assert draft["data"].get("property_type") == "Apartment/Flat"
        assert draft["data"].get("bhk") == 2
        assert draft["data"].get("pincode") == "411045"


@pytest.mark.asyncio
async def test_bolna_webhook_ingests_transcript():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/webhooks/bolna", json={"call_id": "call123", "phone_number": "+911234567890", "transcript": "Selling 3BHK flat in Mumbai 400053 owner"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["draft"]["channel"] == "bolna"
        assert data["draft"]["data"].get("bhk") == 3
