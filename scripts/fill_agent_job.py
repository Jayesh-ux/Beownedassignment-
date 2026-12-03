#!/usr/bin/env python3
"""Fill a pending agent_bridge LLMJob with a JSON response."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.db import async_session, LLMJob, utcnow


async def main():
    if len(sys.argv) < 3:
        print("Usage: python scripts/fill_agent_job.py <job_id> '<json_response>'")
        sys.exit(1)
    job_id = sys.argv[1]
    resp_text = sys.argv[2]
    try:
        resp = json.loads(resp_text)
    except Exception as e:
        print(f"Invalid JSON: {e}")
        sys.exit(1)
    async with async_session() as session:
        res = await session.execute(select(LLMJob).where(LLMJob.id == job_id))
        job = res.scalar_one_or_none()
        if not job:
            print("Job not found")
            sys.exit(1)
        if job.status != "pending":
            print(f"Job not pending (status={job.status})")
            sys.exit(1)
        job.status = "completed"
        job.response = resp
        job.error = None
        job.updated_at = utcnow()
        await session.commit()
        print(f"Filled job {job_id}.")


if __name__ == "__main__":
    asyncio.run(main())
