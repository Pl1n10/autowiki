"""AutoWiki Worker — Database models and async engine."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Column, Text, Integer, DateTime, Index, text, UniqueConstraint
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from pgvector.sqlalchemy import Vector

from config import get_settings, REQUIRED_EMBEDDING_DIMENSIONS

settings = get_settings()

engine = create_async_engine(
    settings.database_url,
    pool_size=5,
    max_overflow=5,
    echo=False,
)

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "doc_version", "chunk_index",
                         name="uq_chunk_per_version"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(Text, nullable=False, index=True)
    document_title = Column(Text, nullable=False)
    document_url = Column(Text, nullable=False)
    collection_name = Column(Text)
    chunk_index = Column(Integer, nullable=False)
    chunk_text = Column(Text, nullable=False)
    heading = Column(Text)
    content_hash = Column(Text, nullable=False, index=True)
    doc_version = Column(Integer, nullable=False, default=1)
    embedding = Column(Vector(REQUIRED_EMBEDDING_DIMENSIONS))
    # IMPORTANT: default=dict (callable), NOT default={} (shared mutable object).
    # Using default={} means all rows share the same dict instance in memory,
    # causing cross-row mutation bugs.
    # Attribute is named metadata_ because "metadata" is reserved by SQLAlchemy
    # Declarative; the DB column is still named "metadata".
    metadata_ = Column("metadata", JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))


class IndexingLog(Base):
    __tablename__ = "indexing_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(Text, nullable=False)
    event_type = Column(Text, nullable=False)
    status = Column(Text, nullable=False, default="pending")
    error_message = Column(Text)
    chunks_created = Column(Integer, default=0)
    chunks_deleted = Column(Integer, default=0)
    started_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


async def get_session() -> AsyncSession:
    async with async_session() as session:
        yield session
