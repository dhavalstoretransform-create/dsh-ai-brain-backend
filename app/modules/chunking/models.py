"""ORM model: chunking runs (Stage 3.6).

A run is one successful chunking of one extraction of one document version with one
configuration. Its chunks are ``knowledge_chunks`` rows that point back to it.

* Idempotent: one run per (extraction, configuration hash). Re-chunking the same extraction
  with the same configuration reuses the run; anything else creates a new run.
* History: runs and their chunks are never deleted or rewritten (database triggers). A newer
  run makes the previous one ``superseded``; exactly one run per version is ``current``.
* Provenance kept on the run, not copied onto every chunk: source, document, version,
  extraction (and through it the source URL, extractor and normaliser versions), strategy and
  its version, tokenizer and the full configuration with its hash.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.knowledge.constants import sql_in

_SHA256 = "~ '^[0-9a-f]{64}$'"


class RunStatus(StrEnum):
    CURRENT = "current"
    SUPERSEDED = "superseded"


class KnowledgeChunkingRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_chunking_runs"
    __table_args__ = (
        CheckConstraint(sql_in("status", RunStatus), name="status_valid"),
        CheckConstraint(f"config_hash {_SHA256}", name="config_hash_sha256"),
        CheckConstraint("(status = 'superseded') = (superseded_at IS NOT NULL)", name="superseded_recorded"),
        CheckConstraint(
            "chunk_count >= 0 AND embeddable_count >= 0 AND parent_count >= 0 AND total_tokens >= 0 "
            "AND embeddable_count + parent_count = chunk_count",
            name="counts_consistent",
        ),
        CheckConstraint("duration_ms >= 0", name="duration_non_negative"),
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            ondelete="RESTRICT",
        ),
        # The extraction must be an extraction of this same version.
        ForeignKeyConstraint(
            ["extraction_id", "version_id"],
            ["knowledge_extractions.id", "knowledge_extractions.version_id"],
            ondelete="RESTRICT",
        ),
        # Idempotency: one run per extraction and configuration.
        UniqueConstraint("extraction_id", "config_hash", name="uq_knowledge_chunking_runs_extraction_config"),
        # Targets of composite FKs that keep chunks and embeddings inside their run and version.
        UniqueConstraint("id", "version_id", name="uq_knowledge_chunking_runs_id_version_id"),
        # Exactly one current run per version.
        Index(
            "uq_knowledge_chunking_runs_one_current",
            "version_id",
            unique=True,
            postgresql_where=text("status = 'current'"),
        ),
        Index("ix_knowledge_chunking_runs_version_created", "version_id", "created_at"),
        Index("ix_knowledge_chunking_runs_source_id", "source_id"),
        Index("ix_knowledge_chunking_runs_job_id", "job_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="RESTRICT"))
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="RESTRICT"))
    document_id: Mapped[uuid.UUID] = mapped_column()
    version_id: Mapped[uuid.UUID] = mapped_column()
    extraction_id: Mapped[uuid.UUID] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default=RunStatus.CURRENT.value)
    strategy: Mapped[str] = mapped_column(String(32))
    strategy_version: Mapped[str] = mapped_column(String(16))
    tokenizer: Mapped[str] = mapped_column(String(128))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    config_hash: Mapped[str] = mapped_column(String(64))
    chunk_count: Mapped[int] = mapped_column(Integer)
    embeddable_count: Mapped[int] = mapped_column(Integer)
    parent_count: Mapped[int] = mapped_column(Integer)
    total_tokens: Mapped[int] = mapped_column(Integer)  # embeddable chunks only
    offsets_reliable: Mapped[bool] = mapped_column()
    warnings: Mapped[list[str]] = mapped_column(JSONB, default=list)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
