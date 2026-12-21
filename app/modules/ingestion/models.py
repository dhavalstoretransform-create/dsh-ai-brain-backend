"""ORM models: ingestion jobs and their append-only event history.

Stage 3.1 records and tracks jobs only. Nothing here crawls, transcribes, embeds or writes to
Qdrant. ``error_message`` and event messages are operator-facing summaries: never put
extracted document text, credentials or provider responses in them.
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
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.knowledge.constants import sql_in


class JobType(StrEnum):
    SOURCE_DISCOVERY = "source_discovery"
    DOCUMENT_FETCH = "document_fetch"
    TEXT_EXTRACTION = "text_extraction"
    CHUNKING = "chunking"
    EMBEDDING = "embedding"
    INDEXING = "indexing"
    REINDEX = "reindex"
    DELETION = "deletion"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_JOB_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})

JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.FAILED: frozenset({JobStatus.QUEUED}),  # retry, while retries remain
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


class JobEventType(StrEnum):
    CREATED = "created"
    STATUS_CHANGED = "status_changed"
    PROGRESS = "progress"
    RETRY_SCHEDULED = "retry_scheduled"
    WARNING = "warning"
    ERROR = "error"


class IngestionJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        CheckConstraint(sql_in("job_type", JobType), name="job_type_valid"),
        CheckConstraint(sql_in("status", JobStatus), name="status_valid"),
        CheckConstraint("num_nonnulls(source_id, document_id, version_id) >= 1", name="has_target"),
        CheckConstraint("version_id IS NULL OR document_id IS NOT NULL", name="version_needs_document"),
        CheckConstraint("progress_percent BETWEEN 0 AND 100", name="progress_range"),
        CheckConstraint("retry_count >= 0 AND max_retries >= 0", name="retries_non_negative"),
        CheckConstraint("retry_count <= max_retries", name="retries_within_limit"),
        CheckConstraint("status <> 'running' OR started_at IS NOT NULL", name="running_started"),
        CheckConstraint(
            "status NOT IN ('succeeded', 'failed', 'cancelled') OR finished_at IS NOT NULL",
            name="terminal_finished",
        ),
        CheckConstraint("status <> 'failed' OR error_code IS NOT NULL", name="failure_has_code"),
        CheckConstraint(
            "finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at", name="time_order"
        ),
        # Keeps version_id inside document_id.
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            ondelete="RESTRICT",
        ),
        Index("ix_ingestion_jobs_status_priority_created_at", "status", "priority", "created_at"),
        Index("ix_ingestion_jobs_version_id", "version_id"),
    )

    job_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(
        String(16), default=JobStatus.QUEUED.value, server_default=JobStatus.QUEUED.value
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="RESTRICT"), index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="RESTRICT"), index=True
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column()
    priority: Mapped[int] = mapped_column(SmallInteger, default=100, server_default="100")
    progress_percent: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    retry_count: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    max_retries: Mapped[int] = mapped_column(SmallInteger, default=3, server_default="3")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_id: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    parameters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    result_summary: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    requested_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class IngestionJobEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only history of one job (UPDATE/DELETE rejected by trigger)."""

    __tablename__ = "ingestion_job_events"
    __table_args__ = (
        CheckConstraint(sql_in("event_type", JobEventType), name="event_type_valid"),
        CheckConstraint(
            f"from_status IS NULL OR {sql_in('from_status', JobStatus)}", name="from_status_valid"
        ),
        CheckConstraint(f"to_status IS NULL OR {sql_in('to_status', JobStatus)}", name="to_status_valid"),
        Index("ix_ingestion_job_events_job_id_created_at", "job_id", "created_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="RESTRICT"))
    event_type: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text, default="", server_default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
