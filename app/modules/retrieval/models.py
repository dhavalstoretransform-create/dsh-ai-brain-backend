"""Retrieval audit log (Stage 3.8.2). Written by the Stage 3.8.3 retrieval endpoints.

One row per search or context request. Never the query text (D5: HMAC-SHA256 digest, key id and
character count only), never chunk text or vectors, at most 20 returned chunk ids.

Append-only during retention (D6), enforced by the ``kms_retrieval_events_guard`` trigger:
* UPDATE is refused, except the ``user_id`` FK clearing itself when that user is deleted;
* DELETE is refused, except inside the controlled purge (``retrieval.audit.purge_expired``), which
  sets transaction-local flags, and only for rows older than the retention period (30 days or more).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, UUIDPrimaryKeyMixin
from app.modules.knowledge.constants import sql_in

MAX_LOGGED_CHUNK_IDS = 20
MIN_RETENTION_DAYS = 30  # also enforced by the database trigger


class RetrievalEndpoint(StrEnum):
    SEARCH = "search"
    CONTEXT = "context"


class RetrievalOutcome(StrEnum):
    OK = "ok"
    DENIED = "denied"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    INVALID = "invalid"


class KnowledgeRetrievalEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "knowledge_retrieval_events"
    __table_args__ = (
        CheckConstraint(sql_in("endpoint", RetrievalEndpoint), name="endpoint_valid"),
        CheckConstraint(sql_in("outcome", RetrievalOutcome), name="outcome_valid"),
        CheckConstraint("query_hmac IS NULL OR query_hmac ~ '^[0-9a-f]{64}$'", name="query_hmac_format"),
        CheckConstraint(
            "query_key_id IS NULL OR query_key_id ~ '^[a-z0-9][a-z0-9_-]{0,31}$'", name="query_key_id_format"
        ),
        CheckConstraint("(query_hmac IS NULL) = (query_key_id IS NULL)", name="query_hmac_has_key_id"),
        CheckConstraint(
            "query_chars >= 0 AND k >= 0 AND candidate_count >= 0 AND authorized_count >= 0 "
            "AND returned_count >= 0 AND latency_ms >= 0",
            name="counts_non_negative",
        ),
        CheckConstraint("authorized_count <= candidate_count", name="authorized_within_candidates"),
        CheckConstraint("returned_count <= authorized_count", name="returned_within_authorized"),
        CheckConstraint(
            f"cardinality(returned_chunk_ids) <= {MAX_LOGGED_CHUNK_IDS}", name="returned_chunk_ids_bounded"
        ),
        CheckConstraint(
            "cardinality(returned_chunk_ids) <= returned_count", name="returned_chunk_ids_counted"
        ),
        Index("ix_knowledge_retrieval_events_created_at", "created_at"),
        Index("ix_knowledge_retrieval_events_agent_created", "agent_id", "created_at"),
        Index("ix_knowledge_retrieval_events_user_created", "user_id", "created_at"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    agent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("knowledge_agents.id", ondelete="RESTRICT"))
    endpoint: Mapped[str] = mapped_column(String(16))
    collection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_vector_collections.id", ondelete="RESTRICT")
    )
    query_hmac: Mapped[str | None] = mapped_column(String(64))
    query_key_id: Mapped[str | None] = mapped_column(String(32))
    query_chars: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    k: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    candidate_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    authorized_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    returned_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    returned_chunk_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), default=list, server_default=text("'{}'::uuid[]")
    )
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    outcome: Mapped[str] = mapped_column(String(16))
