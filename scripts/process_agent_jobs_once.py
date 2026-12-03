#!/usr/bin/env python3
"""List pending agent_bridge LLMJob rows and optionally fill one."""
import asyncio
import json
import sys
from pathlib import Path

# ensure app importable
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.db import SessionLocal, LLMJob


async def main():
    async with SessionLocal() as session:
        res = await session.execute(
            select(LLMJob)
            .where(LLMJob.provider == "agent_bridge", LLMJob.status == "pending")
            .order_by(LLMJob.created_at.asc())
        )
        jobs = res.scalars().all()
        if not jobs:
            print("No pending agent_bridge jobs.")
            return
        for j in jobs:
            print("=" * 80)
            print(f"job_id={j.id} draft_id={j.draft_id} created_at={j.created_at}")
            print("--- REQUEST ---")
            print(json.dumps(j.request, indent=2, ensure_ascii=False))
            print("=" * 80)
        print("\nTo fill the first job, run:")
        print("  python scripts/fill_agent_job.py <job_id> '<json_response>'")
        print('Example json_response: {"extracted_slots":{}, "assistant_reply":"...", "detected_language":"en"}')


if __name__ == "__main__":
    asyncio.run(main())
