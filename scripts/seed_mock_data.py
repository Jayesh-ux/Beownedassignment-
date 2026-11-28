import asyncio

from app.db import PropertyCatalog, SessionLocal, init_db


MOCK_PROPERTIES = [
    dict(prop_id="PROP-000001", seller_name="Ravi Kumar", phone="+911234567890", city="Pune", locality="Baner", society="ABC Heights", unit_number="A-101", pincode="411045", property_type="Apartment/Flat", bhk=2, carpet_area=980, price=10200000, status="active"),
    dict(prop_id="PROP-000002", seller_name="Neha Shah", phone="+911234567891", city="Mumbai", locality="Andheri West", society="Sea View", unit_number="1203", pincode="400053", property_type="Apartment/Flat", bhk=3, carpet_area=1400, price=35000000, status="active"),
    dict(prop_id="PROP-000003", seller_name="Amit Patel", phone="+911234567892", city="Pune", locality="Hinjewadi", society="Tech Park Residency", unit_number="Office 402", pincode="411057", property_type="Office", bhk=None, carpet_area=1200, price=15000000, status="active"),
]


async def seed():
    await init_db()
    async with SessionLocal() as db:
        for p in MOCK_PROPERTIES:
            db.add(PropertyCatalog(**p, raw=p))
        await db.commit()
    print(f"Seeded {len(MOCK_PROPERTIES)} properties")


if __name__ == "__main__":
    asyncio.run(seed())
