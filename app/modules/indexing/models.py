"""ORM models: vector collections and indexing runs (Stage 3.7).

PostgreSQL is the source of truth; Qdrant is a derived index that can be rebuilt from it.

* ``knowledge_vector_collections``: one row per embedding space and Qdrant collection, with the
  configuration the collection must have (the same values are stored as Qdrant collection
  metadata). The name is derived by the server, never taken from a client.
* ``knowledge_indexing_runs``: the indexing of one embedding run into one collection: status,
  counts and timings. No per-point table is needed: the expected points follow from the
  embedding rows, and point IDs are deterministic (``app.modules.indexing.points.point_id``).

Indexing status is separate from version approval, extraction, chunking and embedding status.
A verified run never activates a version or an agent.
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


class CollectionStatus(StrEnum):
    ACTIVE = "active"
    RETIRED = "retired"  # kept for history; no new indexing


class IndexingRunStatus(StrEnum):
    INDEXING = "indexing"  # points are being written (or a worker crashed while writing)
    VERIFIED = "verified"  # every expected point was read back and matched
    FAILED = "failed"  # stopped permanently; points may exist partially (cleanup can remove them)
    SUPERSEDED = "superseded"  # a newer verified run of the same version and collection exists
    DELETING = "deleting"  # cleanup in progress
    DELETED = "deleted"  # points removed from Qdrant; row kept for history


# Allowed run status changes (the worker and cleanup follow these; tests cover them).
INDEXING_RUN_TRANSITIONS: dict[IndexingRunStatus, frozenset[IndexingRunStatus]] = {
    IndexingRunStatus.INDEXING: frozenset({IndexingRunStatus.VERIFIED, IndexingRunStatus.FAILED}),
    IndexingRunStatus.VERIFIED: frozenset(
        {IndexingRunStatus.SUPERSEDED, IndexingRunStatus.DELETING, IndexingRunStatus.INDEXING}
    ),
    IndexingRunStatus.FAILED: frozenset({IndexingRunStatus.INDEXING, IndexingRunStatus.DELETING}),
    IndexingRunStatus.SUPERSEDED: frozenset({IndexingRunStatus.DELETING, IndexingRunStatus.INDEXING}),
    IndexingRunStatus.DELETING: frozenset({IndexingRunStatus.DELETED}),
    IndexingRunStatus.DELETED: frozenset({IndexingRunStatus.INDEXING}),
}


class KnowledgeVectorCollection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_vector_collections"
    __table_args__ = (
        CheckConstraint(sql_in("status", CollectionStatus), name="status_valid"),
        CheckConstraint("name ~ '^[a-z][a-z0-9_-]{2,99}$'", name="name_format"),
        CheckConstraint("space_key ~ '^[a-z0-9][a-z0-9._:/-]{2,199}$'", name="space_key_format"),
        CheckConstraint("dimensions BETWEEN 1 AND 65536", name="dimensions_range"),
        CheckConstraint("distance IN ('cosine')", name="distance_valid"),
        CheckConstraint("normalization IN ('l2')", name="normalization_valid"),
        CheckConstraint("config_version >= 1", name="config_version_positive"),
    )

    name: Mapped[str] = mapped_column(String(100), unique=True)
    space_key: Mapped[str] = mapped_column(String(200), unique=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(100))
    model_revision: Mapped[str | None] = mapped_column(String(64))
    dimensions: Mapped[int] = mapped_column(Integer)
    distance: Mapped[str] = mapped_column(String(16))
    normalization: Mapped[str] = mapped_column(String(16))
    input_version: Mapped[str] = mapped_column(String(16))
    config_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default=CollectionStatus.ACTIVE.value)
    qdrant_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_summary: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")


class KnowledgeIndexingRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_indexing_runs"
    __table_args__ = (
        CheckConstraint(sql_in("status", IndexingRunStatus), name="status_valid"),
        CheckConstraint(
            "point_count >= 0 AND upserted_count >= 0 AND verified_count >= 0 AND missing_count >= 0 "
            "AND failed_count >= 0 AND deleted_count >= 0 AND batch_count >= 0 AND retry_count >= 0 "
            "AND qdrant_ms >= 0 AND duration_ms >= 0",
            name="counts_non_negative",
        ),
        CheckConstraint("batch_size >= 1", name="batch_size_positive"),
        CheckConstraint(
            "status <> 'verified' OR (verified_at IS NOT NULL AND verified_count = point_count)",
            name="verified_recorded",
        ),
        CheckConstraint("(status = 'superseded') = (superseded_at IS NOT NULL)", name="superseded_recorded"),
        CheckConstraint("status <> 'deleted' OR deleted_at IS NOT NULL", name="deleted_recorded"),
        # The embedding run and its chunking run belong together, and the chunking run to the version.
        ForeignKeyConstraint(
            ["embedding_run_id", "chunking_run_id"],
            ["knowledge_embedding_runs.id", "knowledge_embedding_runs.chunking_run_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["chunking_run_id", "version_id"],
            ["knowledge_chunking_runs.id", "knowledge_chunking_runs.version_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "embedding_run_id", "collection_id", name="uq_knowledge_indexing_runs_embedding_collection"
        ),
        # At most one verified (serving) run per version and collection.
        Index(
            "uq_knowledge_indexing_runs_one_verified",
            "version_id",
            "collection_id",
            unique=True,
            postgresql_where=text("status = 'verified'"),
        ),
        Index("ix_knowledge_indexing_runs_collection_status", "collection_id", "status"),
        Index("ix_knowledge_indexing_runs_job_id", "job_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="RESTRICT"))
    embedding_run_id: Mapped[uuid.UUID] = mapped_column()
    chunking_run_id: Mapped[uuid.UUID] = mapped_column()
    version_id: Mapped[uuid.UUID] = mapped_column()
    collection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_vector_collections.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(16), default=IndexingRunStatus.INDEXING.value)
    point_count: Mapped[int] = mapped_column(Integer, default=0)  # expected points
    upserted_count: Mapped[int] = mapped_column(Integer, default=0)
    verified_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    deleted_count: Mapped[int] = mapped_column(Integer, default=0)
    batch_size: Mapped[int] = mapped_column(Integer, default=1)
    batch_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    qdrant_ms: Mapped[int] = mapped_column(Integer, default=0)  # time spent in Qdrant calls
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
