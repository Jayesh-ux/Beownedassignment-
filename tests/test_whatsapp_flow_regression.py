import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app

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
        assert "Lift" in am and "Security" in am
        assert draft.get("tax_inclusive") == "Excluding taxes"
        assert draft.get("included_furnishings")
        missing = [m.get("name") for m in (j4.get("draft_summary") or {}).get("missing_items", [])]
        assert "water_supply" not in missing
        assert "gas_pipeline" not in missing
        assert "tax_inclusive" not in missing
