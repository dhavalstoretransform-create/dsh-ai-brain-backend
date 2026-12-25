"""Retrieval search (Stage 3.8.4): authorised semantic search over one agent's knowledge.

PostgreSQL is the authority at every step; Qdrant only proposes candidates. One request:

1. **Agent use** (``agent_policy.authorize_agent_use``): ``knowledge.read``, the agent exists and
   is active, and one of the user's roles is mapped to it. Any failure is the same 403. Nothing
   else is contacted before this succeeds.
2. **Input**: the query is normalised (``retrieval.query.normalize_query``, the same rules the
   query embedding service applies) and must be non-empty and within
   ``QUERY_EMBEDDING_MAX_QUERY_CHARS``; ``limit`` must be 1..``RETRIEVAL_MAX_LIMIT``.
3. **Collection**: the single registered collection of the configured embedding space
   (``indexing.collections.serving_collection``), never a name from the caller.
4. **Narrowing**: the sources and documents for which the agent has live ``retrieve``/``full``
   rules. They become a Qdrant payload filter when there are few enough; this only reduces wasted
   candidates. No such rule: an empty result, without embedding or searching.
   The read transaction ends here: no transaction stays open while other services are called.
5. **Query embedding** (Stage 3.8.3 ``QueryEmbeddingClient``): dimension, finite values, unit
   norm, model and revision are checked by the client; the vector's space key must equal the
   collection's.
6. **Qdrant**: the live collection must match its registered configuration
   (``check_compatible``, never created or changed here); one search for
   ``limit x RETRIEVAL_CANDIDATE_MULTIPLIER`` candidates (at most ``RETRIEVAL_MAX_CANDIDATES``)
   within ``RETRIEVAL_QDRANT_TIMEOUT_SECONDS``. A hit is a candidate only if its id is the
   deterministic point id of the chunk named in its payload, in this space, with payload version 1.
7. **PostgreSQL validation**, in one short transaction: agent use again (a mapping removed or an
   agent deactivated meanwhile counts), ``access.authorize_chunk_ids`` (active and approved
   source, document and current version; sensitivity within the ceiling; document rule over
   source rule; expiry; restricted needs a document rule; chunk of the version's verified indexing
   run in this collection), then provenance: the payload's document, version, chunking run and
   embedding run must be those of that verified run. Rejected candidates are dropped silently.
8. **Audit** (``retrieval.audit.record_retrieval_event``) in the same transaction as step 7: if
   the audit row cannot be written, no result is returned. Every request after authentication is
   audited (ok, denied, invalid, unavailable, rate_limited), with the HMAC of the normalised query,
   never the query itself.

Results keep Qdrant's similarity order (ties by point id) among the accepted candidates. There is
no second search: when PostgreSQL rejects many candidates, fewer than ``limit`` results come back,
and ``count`` is the number returned, not the number of matching chunks.
"""

import asyncio
import logging
import math
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import (
    InvalidInputError,
    PermissionDeniedError,
    RateLimitedError,
    ServiceUnavailableError,
)
from app.database.session import transaction
from app.integrations.query_embedding import (
    QueryEmbedding,
    QueryEmbeddingBusyError,
    QueryEmbeddingClient,
    QueryEmbeddingError,
)
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking.config import EMBEDDING_INPUT_VERSION
from app.modules.embeddings.vectors import space_key_for
from app.modules.indexing.collections import CollectionIncompatible, check_compatible, serving_collection
from app.modules.indexing.models import IndexingRunStatus, KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.indexing.points import MAX_HEADING_CHARS, MAX_HEADINGS, PAYLOAD_VERSION, point_id
from app.modules.knowledge.access import CONTENT_LEVELS, authorize_chunk_ids
from app.modules.knowledge.agent_policy import AgentUse, authorize_agent_use
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeChunk,
    KnowledgeDocument,
)
from app.modules.retrieval.audit import record_retrieval_event
from app.modules.retrieval.hashing import AuditKeyMissingError, QueryHasher
from app.modules.retrieval.models import KnowledgeRetrievalEvent, RetrievalEndpoint, RetrievalOutcome
from app.modules.retrieval.query import normalize_query
from app.modules.vector_store.base import SearchHit, VectorIndex, VectorStoreError

logger = logging.getLogger(__name__)

_PROVENANCE_FIELDS = ("document_id", "version_id", "chunking_run_id", "embedding_run_id")


class RetrievalUnavailableError(ServiceUnavailableError):
    code = "retrieval_unavailable"
    message = "Search is temporarily unavailable. Please try again shortly."


class RetrievalTimeoutError(RetrievalUnavailableError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    code = "retrieval_timeout"
    message = "Search took too long. Please try again."


class RetrievalAuditFailedError(ServiceUnavailableError):
    """The audit row could not be written: nothing is returned (fail closed)."""

    code = "retrieval_audit_unavailable"
    message = "Search is temporarily unavailable. Please try again shortly."


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    document_title: str
    source_url: str | None
    chunk_index: int
    heading_path: list[str]
    page_start: int | None
    page_end: int | None
    content: str
    score: float


@dataclass(frozen=True, slots=True)
class SearchResult:
    agent_key: str
    limit: int
    results: list[RetrievedChunk]


@dataclass(frozen=True, slots=True)
class Candidate:
    """A Qdrant hit whose id and payload are consistent (not yet authorised)."""

    chunk_id: uuid.UUID
    score: float
    payload: dict[str, str]  # the provenance fields, as strings


@dataclass(frozen=True, slots=True)
class Narrowing:
    source_ids: tuple[str, ...]
    document_ids: tuple[str, ...]
    applied: bool  # False: too many ids (or disabled), the search is not narrowed

    @property
    def nothing_retrievable(self) -> bool:
        return not self.source_ids and not self.document_ids

    def any_of(self) -> dict[str, list[str]] | None:
        if not self.applied:
            return None
        return {"source_id": list(self.source_ids), "document_id": list(self.document_ids)}


def candidate_limit(limit: int, settings: Settings) -> int:
    """Bounded over-fetching: ``limit x multiplier``, capped, never below ``limit``."""
    return max(limit, min(limit * settings.RETRIEVAL_CANDIDATE_MULTIPLIER, settings.RETRIEVAL_MAX_CANDIDATES))


def parse_candidates(hits: Sequence[SearchHit], space_key: str) -> tuple[list[Candidate], int]:
    """Consistent hits in similarity order (ties by point id), and how many were dropped.

    A hit is kept only if its payload has version 1, names this embedding space and a chunk,
    and its id is that chunk's deterministic point id in this space. Duplicates are dropped.
    Nothing here authorises anything: the payload only says which chunk to look up.
    """
    ordered = sorted(hits, key=lambda hit: (-hit.score if math.isfinite(hit.score) else math.inf, hit.id))
    kept: list[Candidate] = []
    seen: set[uuid.UUID] = set()
    for hit in ordered:
        candidate = _candidate(hit, space_key)
        if candidate is None or candidate.chunk_id in seen:
            continue
        seen.add(candidate.chunk_id)
        kept.append(candidate)
    return kept, len(hits) - len(kept)


def _candidate(hit: SearchHit, space_key: str) -> Candidate | None:
    payload = hit.payload if isinstance(hit.payload, dict) else {}
    if payload.get("payload_version") != PAYLOAD_VERSION or payload.get("space_key") != space_key:
        return None
    if not math.isfinite(hit.score):
        return None
    try:
        chunk_id = uuid.UUID(str(payload.get("chunk_id")))
        provenance = {name: str(uuid.UUID(str(payload.get(name)))) for name in _PROVENANCE_FIELDS}
    except ValueError:
        return None
    if hit.id != point_id(space_key, chunk_id):
        return None
    return Candidate(chunk_id=chunk_id, score=float(hit.score), payload=provenance)


async def agent_narrowing(
    session: AsyncSession, agent_id: uuid.UUID, settings: Settings, *, now: datetime | None = None
) -> Narrowing:
    """Sources and documents with a live content rule for the agent (a superset of what
    ``authorize_chunk_ids`` can accept, so narrowing never hides authorised content)."""
    now = now or datetime.now(UTC)
    rows = (
        await session.execute(
            select(KnowledgeAgentAccess.source_id, KnowledgeAgentAccess.document_id).where(
                KnowledgeAgentAccess.agent_id == agent_id,
                KnowledgeAgentAccess.access_level.in_([level.value for level in CONTENT_LEVELS]),
                or_(KnowledgeAgentAccess.expires_at.is_(None), KnowledgeAgentAccess.expires_at > now),
            )
        )
    ).all()
    sources = tuple(sorted({str(s) for s, _ in rows if s is not None}))
    documents = tuple(sorted({str(d) for _, d in rows if d is not None}))
    limit = settings.RETRIEVAL_FILTER_MAX_IDS
    return Narrowing(sources, documents, applied=0 < len(sources) + len(documents) <= limit)


def embedding_space(embedding: QueryEmbedding) -> str:
    return space_key_for(
        embedding.provider,
        embedding.model,
        embedding.model_revision,
        embedding.dimension,
        EMBEDDING_INPUT_VERSION,
    )


def _heading_path(chunk: KnowledgeChunk) -> list[str]:
    raw = (chunk.metadata_ or {}).get("heading_path") or []
    if not isinstance(raw, list):
        return []
    return [str(h)[:MAX_HEADING_CHARS] for h in raw[:MAX_HEADINGS]]


async def confirm_provenance(
    session: AsyncSession,
    collection_id: uuid.UUID,
    chunks: Sequence[KnowledgeChunk],
    candidates: dict[uuid.UUID, Candidate],
) -> list[tuple[KnowledgeChunk, KnowledgeDocument]]:
    """Authorised chunks whose Qdrant payload names their own document, version, chunking run and
    the embedding run of the version's verified indexing run in this collection (input order)."""
    if not chunks:
        return []
    versions = {chunk.version_id for chunk in chunks}
    runs = {
        version_id: (chunking_run_id, embedding_run_id)
        for version_id, chunking_run_id, embedding_run_id in (
            await session.execute(
                select(
                    KnowledgeIndexingRun.version_id,
                    KnowledgeIndexingRun.chunking_run_id,
                    KnowledgeIndexingRun.embedding_run_id,
                ).where(
                    KnowledgeIndexingRun.collection_id == collection_id,
                    KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
                    KnowledgeIndexingRun.version_id.in_(versions),
                )
            )
        ).all()
    }
    documents = {
        document.id: document
        for document in (
            await session.scalars(
                select(KnowledgeDocument).where(KnowledgeDocument.id.in_({c.document_id for c in chunks}))
            )
        ).all()
    }
    confirmed: list[tuple[KnowledgeChunk, KnowledgeDocument]] = []
    for chunk in chunks:
        run = runs.get(chunk.version_id)
        document = documents.get(chunk.document_id)
        if run is None or document is None:
            continue
        expected = {
            "document_id": str(chunk.document_id),
            "version_id": str(chunk.version_id),
            "chunking_run_id": str(chunk.chunking_run_id),
            "embedding_run_id": str(run[1]),
        }
        if run[0] != chunk.chunking_run_id or candidates[chunk.id].payload != expected:
            continue
        confirmed.append((chunk, document))
    return confirmed


@dataclass
class _Request:
    """Per-request audit context."""

    session: AsyncSession
    hasher: QueryHasher
    user_id: uuid.UUID
    query: str
    started: float
    agent_id: uuid.UUID | None = None
    collection_id: uuid.UUID | None = None
    k: int = 0

    def latency_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def event(self, outcome: RetrievalOutcome, **counts: Any) -> dict[str, Any]:
        return {
            "endpoint": RetrievalEndpoint.SEARCH,
            "outcome": outcome,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "collection_id": self.collection_id,
            "query": self.query,
            "k": self.k,
            "latency_ms": self.latency_ms(),
            **counts,
        }

    async def audit(self, outcome: RetrievalOutcome, reason: str) -> None:
        """Record a request that ends without results (its own transaction)."""
        logger.info(
            "retrieval.search outcome=%s reason=%s latency_ms=%s", outcome.value, reason, self.latency_ms()
        )
        try:
            async with transaction(self.session):
                await record_retrieval_event(self.session, self.hasher, **self.event(outcome))
        except AuditKeyMissingError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure to audit means no answer at all
            logger.error("retrieval.audit_failed error=%s", type(exc).__name__)
            raise RetrievalAuditFailedError() from None


USER_LIMIT_WINDOW_SECONDS = 60


async def _recent_requests(session: AsyncSession, user_id: uuid.UUID) -> int:
    """This user's searches in the last minute, from the audit rows every request writes.

    The audit table is shared by every API process, so the limit holds across processes. Requests
    already refused by this limit are not counted, so a client that keeps retrying is not locked out
    for longer than the window. Concurrent requests may each pass the check before any is recorded:
    the limit can be exceeded by the number of requests in flight at once.
    """
    since = func.now() - timedelta(seconds=USER_LIMIT_WINDOW_SECONDS)
    count = await session.scalar(
        select(func.count())
        .select_from(KnowledgeRetrievalEvent)
        .where(
            KnowledgeRetrievalEvent.user_id == user_id,
            KnowledgeRetrievalEvent.created_at >= since,
            KnowledgeRetrievalEvent.outcome != RetrievalOutcome.RATE_LIMITED.value,
        )
    )
    return count or 0


async def _end_read_transaction(session: AsyncSession) -> None:
    """Release the connection before calling other services (only reads happened so far)."""
    await session.rollback()


async def search(
    session: AsyncSession,
    settings: Settings,
    user: AuthenticatedUser,
    agent_key: str,
    query: str,
    limit: int | None,
    *,
    embedder: QueryEmbeddingClient | None,
    index: VectorIndex | None,
    hasher: QueryHasher,
) -> SearchResult:
    """Run one authorised search (see the module docstring). Raises an ``AppError`` otherwise."""
    if hasher.required and not hasher.configured:
        logger.error("retrieval.search outcome=unavailable reason=audit_key_missing")
        raise AuditKeyMissingError()
    request = _Request(session, hasher, user.id, normalize_query(query), time.perf_counter())

    # 0. Per-user rate limit, before any other work (one user must not exhaust the shared query
    # embedding queue or the database for everyone).
    per_minute = settings.RETRIEVAL_USER_REQUESTS_PER_MINUTE
    if per_minute and await _recent_requests(session, user.id) >= per_minute:
        await request.audit(RetrievalOutcome.RATE_LIMITED, "user_limit")
        raise RateLimitedError(USER_LIMIT_WINDOW_SECONDS, "Too many searches. Please wait and try again.")

    # 1. Agent use. Unknown, inactive, unmapped and unpermitted look the same to the caller.
    try:
        use: AgentUse = await authorize_agent_use(session, user, agent_key)
    except PermissionDeniedError:
        request.agent_id = await session.scalar(
            select(KnowledgeAgent.id).where(KnowledgeAgent.registry_key == agent_key)
        )
        await request.audit(RetrievalOutcome.DENIED, "agent_use")
        raise
    request.agent_id = use.agent_id

    # 2. Input.
    k = settings.RETRIEVAL_DEFAULT_LIMIT if limit is None else limit
    problem: InvalidInputError | None = None
    if not request.query:
        problem = InvalidInputError("query", "The query is empty.")
    elif len(request.query) > settings.QUERY_EMBEDDING_MAX_QUERY_CHARS:
        problem = InvalidInputError(
            "query", f"The query is longer than {settings.QUERY_EMBEDDING_MAX_QUERY_CHARS} characters."
        )
    elif not 1 <= k <= settings.RETRIEVAL_MAX_LIMIT:
        problem = InvalidInputError(
            "limit", f"The limit must be between 1 and {settings.RETRIEVAL_MAX_LIMIT}."
        )
    else:
        request.k = k
    if problem is not None:
        await request.audit(RetrievalOutcome.INVALID, "input")
        raise problem

    # 3. Collection, 4. narrowing; then no transaction stays open while other services work.
    collection = await _collection(session, settings)
    if collection is None or embedder is None or index is None:
        reason = "no_serving_collection" if collection is None else "not_configured"
        await request.audit(RetrievalOutcome.UNAVAILABLE, reason)
        raise RetrievalUnavailableError()
    request.collection_id = collection.id
    session.expunge(collection)  # keep its loaded values: the rollback below expires attached rows
    narrowing = await agent_narrowing(session, use.agent_id, settings)
    if narrowing.nothing_retrievable:
        return await _finish(request, agent_key, collection, [], {}, 0, k)
    await _end_read_transaction(session)

    # 5. Query embedding.
    try:
        embedding = await embedder.embed(request.query)
    except QueryEmbeddingBusyError:
        await request.audit(RetrievalOutcome.RATE_LIMITED, "embedding_busy")
        raise
    except InvalidInputError:
        await request.audit(RetrievalOutcome.INVALID, "embedding_input")
        raise
    except QueryEmbeddingError as exc:
        await request.audit(RetrievalOutcome.UNAVAILABLE, exc.code)
        raise
    if embedding_space(embedding) != collection.space_key:
        await request.audit(RetrievalOutcome.UNAVAILABLE, "embedding_space_mismatch")
        raise RetrievalUnavailableError()

    # 6. Qdrant (a collection that does not match its registered configuration is never searched).
    try:
        async with asyncio.timeout(settings.RETRIEVAL_QDRANT_TIMEOUT_SECONDS):
            info = await index.get_collection(collection.name)
            if info is None:
                raise CollectionIncompatible("collection_unavailable", "The collection does not exist.")
            check_compatible(info, collection)
            hits = await index.search(
                collection.name,
                embedding.vector,
                limit=candidate_limit(k, settings),
                any_of=narrowing.any_of(),
            )
    except TimeoutError:
        await request.audit(RetrievalOutcome.UNAVAILABLE, "qdrant_timeout")
        raise RetrievalTimeoutError() from None
    except VectorStoreError as exc:
        await request.audit(RetrievalOutcome.UNAVAILABLE, exc.code)
        if exc.code == "qdrant_timeout":
            raise RetrievalTimeoutError() from None
        raise RetrievalUnavailableError() from None
    except CollectionIncompatible as exc:
        await request.audit(RetrievalOutcome.UNAVAILABLE, exc.code)
        raise RetrievalUnavailableError() from None
    candidates, malformed = parse_candidates(hits, collection.space_key)

    # 7. PostgreSQL validation and 8. audit, in one transaction.
    return await _validate_and_finish(
        request, agent_key, user, collection, candidates, len(hits), malformed, k
    )


async def _collection(session: AsyncSession, settings: Settings) -> KnowledgeVectorCollection | None:
    if not settings.EMBEDDING_PROVIDER or not settings.EMBEDDING_MODEL or not settings.EMBEDDING_DIMENSIONS:
        return None
    return await serving_collection(
        session,
        provider=settings.EMBEDDING_PROVIDER,
        model=settings.EMBEDDING_MODEL,
        revision=settings.EMBEDDING_MODEL_REVISION,
        dimensions=settings.EMBEDDING_DIMENSIONS,
        input_version=EMBEDDING_INPUT_VERSION,
    )


async def _validate_and_finish(
    request: _Request,
    agent_key: str,
    user: AuthenticatedUser,
    collection: KnowledgeVectorCollection,
    candidates: list[Candidate],
    hit_count: int,
    malformed: int,
    k: int,
) -> SearchResult:
    session = request.session
    by_id = {candidate.chunk_id: candidate for candidate in candidates}
    try:
        use = await authorize_agent_use(session, user, agent_key)
    except PermissionDeniedError:
        await request.audit(RetrievalOutcome.DENIED, "agent_use_revoked")
        raise
    chunks = await authorize_chunk_ids(
        session, use.agent_id, [c.chunk_id for c in candidates], collection_id=collection.id
    )
    confirmed = await confirm_provenance(session, collection.id, chunks, by_id)
    rejected = malformed + (len(candidates) - len(chunks)) + (len(chunks) - len(confirmed))
    if len(chunks) != len(confirmed):
        logger.warning("retrieval.search provenance_mismatch count=%s", len(chunks) - len(confirmed))
    return await _finish(request, agent_key, collection, confirmed, by_id, hit_count, k, rejected=rejected)


async def _finish(
    request: _Request,
    agent_key: str,
    collection: KnowledgeVectorCollection,
    confirmed: Sequence[tuple[KnowledgeChunk, KnowledgeDocument]],
    by_id: dict[uuid.UUID, Candidate],
    hit_count: int,
    k: int,
    *,
    rejected: int = 0,
) -> SearchResult:
    session = request.session
    selected = list(confirmed)[:k]
    results = [
        RetrievedChunk(
            chunk_id=chunk.id,
            document_id=chunk.document_id,
            version_id=chunk.version_id,
            document_title=document.title,
            source_url=document.canonical_url,
            chunk_index=chunk.chunk_index,
            heading_path=_heading_path(chunk),
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            content=chunk.content,
            score=round(by_id[chunk.id].score, 6),
        )
        for chunk, document in selected
    ]
    event = request.event(
        RetrievalOutcome.OK,
        candidate_count=hit_count,
        authorized_count=len(confirmed),
        returned_chunk_ids=[r.chunk_id for r in results],
    )
    try:
        async with transaction(session):
            await record_retrieval_event(session, request.hasher, **event)
    except AuditKeyMissingError:
        raise
    except Exception as exc:  # noqa: BLE001 - no audit row, no answer
        logger.error("retrieval.audit_failed error=%s", type(exc).__name__)
        raise RetrievalAuditFailedError() from None
    logger.info(
        "retrieval.search outcome=ok agent=%s k=%s candidates=%s authorized=%s returned=%s rejected=%s "
        "latency_ms=%s",
        agent_key,
        k,
        hit_count,
        len(confirmed),
        len(results),
        rejected,
        event["latency_ms"],
    )
    return SearchResult(agent_key=agent_key, limit=k, results=results)
