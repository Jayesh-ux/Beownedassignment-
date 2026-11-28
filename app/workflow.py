from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AuditLog, ListingDraft


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def log_event(
    db: AsyncSession,
    *,
    draft_id: Optional[str],
    event_type: str,
    channel: str = "system",
    status: str = "ok",
    detail: Optional[dict[str, Any]] = None,
) -> AuditLog:
    row = AuditLog(
        draft_id=draft_id,
        event_type=event_type,
        channel=channel,
        status=status,
        detail=detail or {},
    )
    db.add(row)
    await db.flush()
    return row


async def retry_async(
    fn: Callable[[], Any],
    *,
    attempts: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 4.0,
) -> Any:
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                return await result
            return result
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i == attempts - 1:
                break
            delay = min(max_delay, base_delay * (2**i))
            await asyncio.sleep(delay)
    assert last_err is not None
    raise last_err


async def get_draft_by_id(db: AsyncSession, draft_id: str) -> ListingDraft | None:
    res = await db.execute(select(ListingDraft).where(ListingDraft.id == draft_id))
    return res.scalar_one_or_none()


async def get_draft_by_prop_id(db: AsyncSession, prop_id: str) -> ListingDraft | None:
    res = await db.execute(select(ListingDraft).where(ListingDraft.prop_id == prop_id))
    return res.scalar_one_or_none()


async def get_latest_draft_for_seller(db: AsyncSession, seller_id: str) -> ListingDraft | None:
    res = await db.execute(
        select(ListingDraft)
        .where(ListingDraft.seller_id == seller_id)
        .order_by(ListingDraft.updated_at.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()
