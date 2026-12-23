"""ORM models: embedding runs and chunk embeddings (Stage 3.6).

* ``knowledge_embedding_runs``: one successful embedding of one chunking run in one *embedding
  space*. A space is provider + model + dimensions + embedding-input version: vectors from
  different spaces are never comparable, so they are never mixed. One run per (chunking run,
  space): repeating a request reuses it. A newer run for the same version and space makes the
  previous one ``superseded``; exactly one run per version and space is ``current``.
* ``knowledge_chunk_embeddings``: one vector per embeddable chunk of the run, stored as
  little-endian float32 bytes (``bytea``, 4 bytes per dimension; not JSONB) with its SHA-256,
  and the SHA-256 of the exact input text that was embedded. Rows are append-only.

The database keeps every embedding inside its own run: composite foreign keys tie a row to its
embedding run's chunking run and to a chunk of that same chunking run.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.chunking.models import RunStatus
from app.modules.knowledge.constants import sql_in

_SHA256 = "~ '^[0-9a-f]{64}$'"


class KnowledgeEmbeddingRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_embedding_runs"
    __table_args__ = (
        CheckConstraint(sql_in("status", RunStatus), name="status_valid"),
        CheckConstraint("(status = 'superseded') = (superseded_at IS NOT NULL)", name="superseded_recorded"),
        CheckConstraint("dimensions BETWEEN 1 AND 65536", name="dimensions_range"),
        CheckConstraint(
            "chunk_count >= 0 AND embedded_count >= 0 AND reused_count >= 0 "
            "AND embedded_count + reused_count = chunk_count",
            name="counts_consistent",
        ),
        CheckConstraint(
            "input_tokens >= 0 AND request_count >= 0 AND retry_count >= 0 AND failed_batch_count >= 0 "
            "AND (provider_tokens IS NULL OR provider_tokens >= 0) AND duration_ms >= 0",
            name="usage_non_negative",
        ),
        CheckConstraint("estimated_cost IS NULL OR estimated_cost >= 0", name="cost_non_negative"),
        CheckConstraint("space_key ~ '^[a-z0-9][a-z0-9._:/-]{2,199}$'", name="space_key_format"),
        CheckConstraint("normalization IN ('l2')", name="normalization_valid"),
        ForeignKeyConstraint(
            ["chunking_run_id", "version_id"],
            ["knowledge_chunking_runs.id", "knowledge_chunking_runs.version_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("chunking_run_id", "space_key", name="uq_knowledge_embedding_runs_run_space"),
        UniqueConstraint("id", "chunking_run_id", name="uq_knowledge_embedding_runs_id_run_id"),
        Index(
            "uq_knowledge_embedding_runs_one_current",
            "version_id",
            "space_key",
            unique=True,
            postgresql_where=text("status = 'current'"),
        ),
        Index("ix_knowledge_embedding_runs_job_id", "job_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="RESTRICT"))
    chunking_run_id: Mapped[uuid.UUID] = mapped_column()
    version_id: Mapped[uuid.UUID] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default=RunStatus.CURRENT.value)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(100))
    dimensions: Mapped[int] = mapped_column(Integer)
    space_key: Mapped[str] = mapped_column(String(200))
    input_version: Mapped[str] = mapped_column(String(16))
    # Exact weights when the provider knows them (Hugging Face commit hash); tokenizer that
    # counted ``input_tokens``; how vectors were normalised (``vectors.NORMALIZATION``).
    model_revision: Mapped[str | None] = mapped_column(String(64))
    tokenizer: Mapped[str] = mapped_column(String(128))
    normalization: Mapped[str] = mapped_column(String(16))
    chunk_count: Mapped[int] = mapped_column(Integer)
    embedded_count: Mapped[int] = mapped_column(Integer)  # vectors requested from the provider
    reused_count: Mapped[int] = mapped_column(Integer)  # identical input already embedded in this space
    input_tokens: Mapped[int] = mapped_column(BigInteger)  # counted locally (tokenizer)
    provider_tokens: Mapped[int | None] = mapped_column(BigInteger)  # as reported by the provider
    request_count: Mapped[int] = mapped_column(Integer)
    retry_count: Mapped[int] = mapped_column(Integer)
    failed_batch_count: Mapped[int] = mapped_column(Integer)
    estimated_cost: Mapped[float | None] = mapped_column(Numeric(14, 6))
    price_per_million_tokens: Mapped[float | None] = mapped_column(Numeric(14, 6))
    duration_ms: Mapped[int] = mapped_column(Integer)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeChunkEmbedding(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "knowledge_chunk_embeddings"
    __table_args__ = (
        CheckConstraint("dimensions BETWEEN 1 AND 65536", name="dimensions_range"),
        CheckConstraint("octet_length(vector) = dimensions * 4", name="vector_length_matches"),
        CheckConstraint(f"input_sha256 {_SHA256}", name="input_sha256_format"),
        CheckConstraint(f"vector_sha256 {_SHA256}", name="vector_sha256_format"),
        ForeignKeyConstraint(
            ["embedding_run_id", "chunking_run_id"],
            ["knowledge_embedding_runs.id", "knowledge_embedding_runs.chunking_run_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["chunk_id", "chunking_run_id"],
            ["knowledge_chunks.id", "knowledge_chunks.chunking_run_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("embedding_run_id", "chunk_id", name="uq_knowledge_chunk_embeddings_run_chunk"),
        # Reuse lookups: the same input text already embedded in the same space.
        Index("ix_knowledge_chunk_embeddings_space_input", "space_key", "input_sha256"),
        Index("ix_knowledge_chunk_embeddings_chunk_id", "chunk_id"),
    )

    embedding_run_id: Mapped[uuid.UUID] = mapped_column()
    chunking_run_id: Mapped[uuid.UUID] = mapped_column()
    chunk_id: Mapped[uuid.UUID] = mapped_column()
    space_key: Mapped[str] = mapped_column(String(200))
    dimensions: Mapped[int] = mapped_column(Integer)
    input_sha256: Mapped[str] = mapped_column(String(64))
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    vector_sha256: Mapped[str] = mapped_column(String(64))
    reused: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
