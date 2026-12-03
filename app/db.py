from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator, Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, event, select
from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Base(AsyncAttrs, DeclarativeBase):
    pass


class ListingDraft(Base):
    __tablename__ = "listing_drafts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("draft"))
    prop_id: Mapped[Optional[str]] = mapped_column(String(32), unique=True, index=True, nullable=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    seller_id: Mapped[str] = mapped_column(String(128), index=True)  # phone/email/session id
    channel: Mapped[str] = mapped_column(String(32), default="web")
    property_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    stage: Mapped[str] = mapped_column(String(64), default="Property Type & Location")
    sub_state: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default="AWAITING_INTEREST")
    status: Mapped[str] = mapped_column(String(64), default="awaiting_interest")

    completion_pct: Mapped[float] = mapped_column(Float, default=0.0)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    admin_flags: Mapped[list] = mapped_column(JSON, default=list)
    validation_errors: Mapped[list] = mapped_column(JSON, default=list)

    fee_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    tc_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    fee_consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    fee_consent_channel: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    tc_consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    tc_consent_channel: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    duplicate_status: Mapped[str] = mapped_column(String(32), default="clear")  # clear|review|confirmed|merged|ignored
    human_review_status: Mapped[str] = mapped_column(String(32), default="pending")  # pending|approved|rejected|needs_info
    visibility: Mapped[str] = mapped_column(String(16), default="PRIVATE")  # PRIVATE|PUBLIC

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    messages: Mapped[list[ConversationMessage]] = relationship(back_populates="draft", cascade="all, delete-orphan")
    audit_logs: Mapped[list[AuditLog]] = relationship(back_populates="draft", cascade="all, delete-orphan")
    documents: Mapped[list[DocumentRecord]] = relationship(back_populates="draft", cascade="all, delete-orphan")


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("msg"))
    draft_id: Mapped[str] = mapped_column(ForeignKey("listing_drafts.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(32), default="web")
    direction: Mapped[str] = mapped_column(String(16))  # inbound|outbound|system
    sender: Mapped[str] = mapped_column(String(128), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    extracted_slots: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    draft: Mapped[ListingDraft] = relationship(back_populates="messages")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("audit"))
    draft_id: Mapped[Optional[str]] = mapped_column(ForeignKey("listing_drafts.id", ondelete="CASCADE"), index=True, nullable=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(32), default="system")
    status: Mapped[str] = mapped_column(String(32), default="ok")  # ok|error|retry|pending
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    draft: Mapped[Optional[ListingDraft]] = relationship(back_populates="audit_logs")


class PropertyCatalog(Base):
    __tablename__ = "property_catalog"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("prop"))
    prop_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    seller_name: Mapped[str] = mapped_column(String(128), default="")
    phone: Mapped[str] = mapped_column(String(32), default="")
    city: Mapped[str] = mapped_column(String(64), default="")
    locality: Mapped[str] = mapped_column(String(128), default="")
    society: Mapped[str] = mapped_column(String(128), default="")
    unit_number: Mapped[str] = mapped_column(String(64), default="")
    pincode: Mapped[str] = mapped_column(String(16), default="")
    property_type: Mapped[str] = mapped_column(String(32), default="")
    bhk: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    carpet_area: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DuplicateMatch(Base):
    __tablename__ = "duplicate_matches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("dup"))
    draft_id: Mapped[str] = mapped_column(ForeignKey("listing_drafts.id", ondelete="CASCADE"), index=True)
    matched_prop_id: Mapped[str] = mapped_column(String(32), index=True)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending|confirmed|merged|ignored
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DocumentRecord(Base):
    __tablename__ = "document_records"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("doc"))
    draft_id: Mapped[str] = mapped_column(ForeignKey("listing_drafts.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[str] = mapped_column(String(64), index=True)
    file_name: Mapped[str] = mapped_column(String(255), default="")
    content_type: Mapped[str] = mapped_column(String(128), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    storage_path: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(32), default="uploaded")  # uploaded|verified|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    draft: Mapped[ListingDraft] = relationship(back_populates="documents")


class LLMJob(Base):
    __tablename__ = "llm_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("llm"))
    draft_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    provider: Mapped[str] = mapped_column(String(32), default="agent_bridge")
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending|completed|failed|fallback
    request: Mapped[dict] = mapped_column(JSON, default=dict)
    response: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OnboardingEvent(Base):
    __tablename__ = "onboarding_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("evt"))
    user_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    prop_id: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)
    draft_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    channel: Mapped[str] = mapped_column(String(32), default="system")
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


import asyncio
from contextlib import asynccontextmanager

_settings = get_settings()
engine = create_async_engine(
    _settings.database_url,
    echo=False,
    future=True,
    connect_args={"timeout": 30, "check_same_thread": False},
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
write_lock = asyncio.Lock()


@asynccontextmanager
async def db_write_lock():
    async with write_lock:
        yield


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # SQLite concurrency tuning
        try:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        try:
            await conn.exec_driver_sql("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        # lightweight SQLite migrations for existing DBs
        try:
            await conn.exec_driver_sql("ALTER TABLE listing_drafts ADD COLUMN owner_user_id VARCHAR(128) DEFAULT ''")
        except Exception:
            pass
        try:
            await conn.exec_driver_sql("ALTER TABLE listing_drafts ADD COLUMN visibility VARCHAR(16) DEFAULT 'PRIVATE'")
        except Exception:
            pass
        try:
            await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_listing_drafts_owner_user_id ON listing_drafts(owner_user_id)")
        except Exception:
            pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session
