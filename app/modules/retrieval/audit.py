"""Retrieval audit: record one event per retrieval request, and purge expired events.

``record_retrieval_event`` is the only writer of ``knowledge_retrieval_events``; the Stage 3.8.3
retrieval endpoints call it for every request, including denied and failed ones. It never stores
the query: only the HMAC digest, the key id and the character count (``hashing.QueryHasher``).
When the audit is required and no key is configured it raises ``AuditKeyMissingError`` (503), so
retrieval fails closed instead of running unaudited.

``purge_expired`` is the only way rows leave the table (decision D6). It runs from the operator
script ``python -m scripts.purge_retrieval_events``, never from the API. It sets two
transaction-local settings that the database trigger checks, and the trigger itself refuses any
row younger than the retention period (and any period under 30 days). Each purge is recorded in
the Stage 2 audit log (``knowledge.retrieval_events_purged``).
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import AuditEvent, record_event
from app.modules.retrieval.hashing import AuditKeyMissingError, QueryHasher
from app.modules.retrieval.models import (
    MAX_LOGGED_CHUNK_IDS,
    MIN_RETENTION_DAYS,
    KnowledgeRetrievalEvent,
    RetrievalEndpoint,
    RetrievalOutcome,
)

logger = logging.getLogger(__name__)

PURGE_BATCH_SIZE = 5000


async def record_retrieval_event(
    session: AsyncSession,
    hasher: QueryHasher,
    *,
    endpoint: RetrievalEndpoint,
    outcome: RetrievalOutcome,
    user_id: uuid.UUID | None,
    agent_id: uuid.UUID | None = None,
    collection_id: uuid.UUID | None = None,
    query: str | None = None,
    k: int = 0,
    candidate_count: int = 0,
    authorized_count: int = 0,
    returned_chunk_ids: Sequence[uuid.UUID] = (),
    latency_ms: int = 0,
) -> KnowledgeRetrievalEvent:
    """Add one audit row to the caller's transaction. The query text is hashed and dropped."""
    if hasher.required and not hasher.configured:
        raise AuditKeyMissingError()
    digest = hasher.digest(query) if query is not None else None
    returned = list(returned_chunk_ids)
    event = KnowledgeRetrievalEvent(
        user_id=user_id,
        agent_id=agent_id,
        endpoint=endpoint.value,
        collection_id=collection_id,
        query_hmac=digest.hmac_hex if digest else None,
        query_key_id=digest.key_id if digest else None,
        query_chars=digest.chars if digest else (len(query) if query is not None else 0),
        k=k,
        candidate_count=candidate_count,
        authorized_count=authorized_count,
        returned_count=len(returned),
        returned_chunk_ids=returned[:MAX_LOGGED_CHUNK_IDS],
        latency_ms=max(0, latency_ms),
        outcome=outcome.value,
    )
    session.add(event)
    await session.flush()
    return event


@dataclass(frozen=True, slots=True)
class PurgeResult:
    retention_days: int
    cutoff: datetime
    deleted: int


async def _cutoff(session: AsyncSession, retention_days: int) -> datetime:
    """The database clock minus the retention period, minus one minute of margin, so that every
    row selected here is also past the trigger's own check (same clock, no app-server skew)."""
    return await session.scalar(
        text("SELECT clock_timestamp() - make_interval(days => :days) - interval '1 minute'"),
        {"days": retention_days},
    )


async def count_expired(session: AsyncSession, retention_days: int) -> int:
    cutoff = await _cutoff(session, retention_days)
    return (
        await session.scalar(
            select(func.count())
            .select_from(KnowledgeRetrievalEvent)
            .where(KnowledgeRetrievalEvent.created_at < cutoff)
        )
        or 0
    )


async def purge_expired(
    session: AsyncSession, retention_days: int, *, batch_size: int = PURGE_BATCH_SIZE
) -> PurgeResult:
    """Delete events older than ``retention_days`` in the caller's transaction, and audit it.

    The database trigger re-checks every row against the same period, so a row inside its
    retention period can never be deleted, even if this code were wrong.
    """
    if retention_days < MIN_RETENTION_DAYS:
        raise ValueError(f"retention_days must be at least {MIN_RETENTION_DAYS}")
    cutoff = await _cutoff(session, retention_days)
    await session.execute(text("SELECT set_config('dsh.retrieval_events_purge', 'on', true)"))
    await session.execute(
        text("SELECT set_config('dsh.retrieval_events_retention_days', :days, true)"),
        {"days": str(retention_days)},
    )
    deleted = 0
    while True:
        batch = (
            select(KnowledgeRetrievalEvent.id)
            .where(KnowledgeRetrievalEvent.created_at < cutoff)
            .order_by(KnowledgeRetrievalEvent.created_at)
            .limit(batch_size)
            .scalar_subquery()
        )
        result = await session.execute(
            delete(KnowledgeRetrievalEvent)
            .where(KnowledgeRetrievalEvent.id.in_(batch))
            .execution_options(synchronize_session=False)
        )
        deleted += result.rowcount or 0
        if (result.rowcount or 0) < batch_size:
            break
    await session.execute(text("SELECT set_config('dsh.retrieval_events_purge', 'off', true)"))
    record_event(
        session,
        AuditEvent.RETRIEVAL_EVENTS_PURGED,
        details={"deleted": deleted, "retention_days": retention_days, "cutoff": cutoff.isoformat()},
    )
    logger.info("retrieval_events.purged deleted=%s retention_days=%s", deleted, retention_days)
    return PurgeResult(retention_days=retention_days, cutoff=cutoff, deleted=deleted)
