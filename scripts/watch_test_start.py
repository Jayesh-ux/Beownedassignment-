#!/usr/bin/env python3
import asyncio, os, time, sys
from datetime import datetime, timezone
sys.path.insert(0, '/root/beowned-assignment')
os.environ.setdefault('DATABASE_URL', 'sqlite+aiosqlite:///./beowned.db')
from app.config import get_settings
get_settings.cache_clear()
from sqlalchemy import select
from app.db import SessionLocal, ConversationMessage, ListingDraft

SEEN=set()
POLL=2.0

async def main():
    print(f"[watcher] started at {datetime.now().isoformat()} - watching for inbound test messages", flush=True)
    # seed seen with existing ids
    async with SessionLocal() as s:
        res = await s.execute(select(ConversationMessage.id).where(ConversationMessage.direction=='inbound'))
        for (mid,) in res.all():
            SEEN.add(mid)
    print(f"[watcher] seeded {len(SEEN)} existing inbound messages", flush=True)
    while True:
        try:
            async with SessionLocal() as s:
                res = await s.execute(select(ConversationMessage).where(ConversationMessage.direction=='inbound').order_by(ConversationMessage.created_at.desc()).limit(20))
                msgs = list(res.scalars().all())
                for m in reversed(msgs):
                    if m.id in SEEN:
                        continue
                    SEEN.add(m.id)
                    draft_id = m.draft_id
                    prop = None
                    if draft_id:
                        dres = await s.execute(select(ListingDraft).where(ListingDraft.id==draft_id))
                        d = dres.scalar_one_or_none()
                        prop = d.prop_id if d else None
                    print(f"\n[TEST-START-DETECTED] {datetime.now().isoformat()} channel={m.channel} sender={m.sender} draft={draft_id} prop={prop}", flush=True)
                    print(f"  text: {(m.text or '')[:300]}", flush=True)
        except Exception as e:
            print(f"[watcher] error: {e}", flush=True)
        await asyncio.sleep(POLL)

if __name__ == '__main__':
    asyncio.run(main())
