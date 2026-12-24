"""Retrieval evaluation runner (Stage 3.8.6).

Runs every dataset question through the **production** path, unchanged:
``retrieval.search.search`` (Stage 3.8.2 authorisation, 3.8.3 query embedding, 3.8.4 Qdrant search,
PostgreSQL validation and audit), then ``rag.context.assemble_context`` (3.8.5). Nothing here
searches Qdrant itself or decides access: the embedder and index are only wrapped to time them.

Steps:
1. **Local only**: refuse a database that is not on this machine (Neon included).
2. **Prerequisites**: audit key, embedding settings, query embedding service ready, a serving
   collection that exists in Qdrant, and the evaluator may use the agent (``authorize_agent_use``).
   Nothing is activated or granted: an agent must be set up beforehand, deliberately.
3. **Label check** (read-only): every positive gold chunk must exist, belong to the labelled
   document, be in its document's current version with a verified indexing run in the serving
   collection, and be retrievable for the agent (``authorize_chunk_ids``). Questions with a label
   problem still run (for reliability and latency) but are excluded from quality aggregates.
4. **Index snapshot** before and after (collection row, verified indexing runs, Qdrant point
   count): a change marks the run inconsistent.
5. Per question: search, re-check the returned chunks with ``authorize_chunk_ids`` (any refusal is
   an ``unauthorized`` result, scored as not relevant), assemble the context, compute metrics.
   A failing query is recorded with its error code; the run continues.

Logs carry question ids, outcomes, counts and timings: never query text.
"""

import hashlib
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AppError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking.config import EMBEDDING_INPUT_VERSION
from app.modules.evaluation.context_eval import evaluate_context
from app.modules.evaluation.dataset import LoadedDataset, Question
from app.modules.evaluation.metrics import METRICS_VERSION, duplicate_count, relevant_set
from app.modules.evaluation.report import (
    QuestionResult,
    RetrievedRecord,
    build_report,
    context_record,
    question_metrics,
)
from app.modules.indexing.collections import serving_collection
from app.modules.indexing.models import IndexingRunStatus, KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.knowledge.access import authorize_chunk_ids
from app.modules.knowledge.agent_policy import authorize_agent_use
from app.modules.knowledge.models import KnowledgeChunk, KnowledgeDocument
from app.modules.rag.context import assemble_context, context_token_limit
from app.modules.retrieval import search as retrieval
from app.modules.retrieval.hashing import QueryHasher
from app.modules.users.models import User
from app.modules.users.service import _user_permissions_subquery, _user_roles_subquery, normalize_email
from app.modules.vector_store.base import VectorIndex

logger = logging.getLogger(__name__)

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
DEFAULT_K_VALUES = (1, 3, 5, 10)
LABEL_SEVERITY = ("ok", "inaccessible", "stale", "document_mismatch", "missing")

SessionFactory = Callable[[], AsyncSession]


class EvaluationPrerequisiteError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class EvaluationOptions:
    run_id: str
    k_values: tuple[int, ...] = DEFAULT_K_VALUES
    limit: int | None = None  # default: the largest K
    max_tokens: int | None = None  # default: the configured context budget
    relevance_threshold: int = 1
    include_sensitive: bool = False

    def resolved_limit(self) -> int:
        return self.limit if self.limit is not None else max(self.k_values)


@dataclass
class EvaluationRun:
    report: dict[str, Any]
    private: dict[str, Any] | None
    results: list[QuestionResult] = field(default_factory=list)


def ensure_local_database(settings: Settings) -> None:
    host = urlsplit(settings.DATABASE_URL.get_secret_value()).hostname or ""
    if host not in LOCAL_HOSTS:
        raise EvaluationPrerequisiteError(
            [f"the database is not on this machine ({host!r}); evaluation is local only"]
        )


def validate_options(options: EvaluationOptions, settings: Settings) -> list[str]:
    problems = []
    if not options.k_values or any(
        isinstance(k, bool) or not isinstance(k, int) or k < 1 for k in options.k_values
    ):
        problems.append("K values must be positive integers")
    elif len(set(options.k_values)) != len(options.k_values):
        problems.append("K values must be distinct")
    else:
        limit = options.resolved_limit()
        if not 1 <= limit <= settings.RETRIEVAL_MAX_LIMIT:
            problems.append(
                f"the retrieval limit must be 1..RETRIEVAL_MAX_LIMIT ({settings.RETRIEVAL_MAX_LIMIT})"
            )
        if max(options.k_values) > limit:
            problems.append("every K must be at most the retrieval limit")
    if options.relevance_threshold not in (1, 2, 3):
        problems.append("the relevance threshold must be 1, 2 or 3")
    if options.max_tokens is not None and (
        isinstance(options.max_tokens, bool)
        or not isinstance(options.max_tokens, int)
        or options.max_tokens < 1
    ):
        problems.append("max_tokens must be a positive integer")
    return problems


# --- Timing wrappers (behaviour unchanged) ---------------------------------------------------------------


class TimedEmbedder:
    """Delegates to the query embedding client and records each call's time and model identity."""

    def __init__(self, inner: Any):
        self._inner = inner
        self.elapsed_ms = 0.0
        self.identities: set[tuple[str, str, str | None, int]] = set()

    async def embed(self, query: str) -> Any:
        started = time.perf_counter()
        try:
            embedding = await self._inner.embed(query)
        finally:
            self.elapsed_ms += (time.perf_counter() - started) * 1000
        self.identities.add(
            (embedding.provider, embedding.model, embedding.model_revision, embedding.dimension)
        )
        return embedding

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TimedIndex:
    """Delegates to the vector index and records the time spent in it."""

    def __init__(self, inner: VectorIndex):
        self._inner = inner
        self.elapsed_ms = 0.0

    async def _timed(self, call: Any) -> Any:
        started = time.perf_counter()
        try:
            return await call
        finally:
            self.elapsed_ms += (time.perf_counter() - started) * 1000

    async def get_collection(self, name: str) -> Any:
        return await self._timed(self._inner.get_collection(name))

    async def search(self, name: str, vector: Sequence[float], **kwargs: Any) -> Any:
        return await self._timed(self._inner.search(name, vector, **kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# --- Evaluator -------------------------------------------------------------------------------------------


async def load_evaluator(session_factory: SessionFactory, email: str) -> AuthenticatedUser | None:
    """The active user with their real roles and permissions (the same lookups the API uses when it
    authenticates a request). No session or token is created."""
    async with session_factory() as session:
        row = (
            await session.execute(
                select(User, _user_roles_subquery(), _user_permissions_subquery()).where(
                    User.email == normalize_email(email), User.is_active.is_(True)
                )
            )
        ).one_or_none()
    if row is None:
        return None
    user, roles, permissions = row
    return AuthenticatedUser(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        is_verified=user.is_verified,
        last_login_at=user.last_login_at,
        roles=frozenset(roles or ()),
        permissions=frozenset(permissions or ()),
        session_id=uuid.uuid4(),  # not used by search
    )


# --- Prerequisites, labels, snapshots ---------------------------------------------------------------------


@dataclass(frozen=True)
class Prerequisites:
    agent_id: uuid.UUID
    collection: KnowledgeVectorCollection


async def check_prerequisites(
    session_factory: SessionFactory,
    settings: Settings,
    user: Any,
    agent_key: str,
    embedder: Any,
    index: VectorIndex | None,
) -> Prerequisites:
    problems: list[str] = []
    if settings.RETRIEVAL_AUDIT_HMAC_KEY is None:
        problems.append("RETRIEVAL_AUDIT_HMAC_KEY is not set (every search would be refused)")
    if not (settings.EMBEDDING_PROVIDER and settings.EMBEDDING_MODEL and settings.EMBEDDING_DIMENSIONS):
        problems.append("EMBEDDING_PROVIDER, EMBEDDING_MODEL and EMBEDDING_DIMENSIONS must be set")
    if embedder is None:
        problems.append("no query embedding client (QUERY_EMBEDDING_SERVICE_TOKEN missing?)")
    elif not await embedder.ready():
        problems.append(f"the query embedding service at {settings.QUERY_EMBEDDING_URL} is not ready")
    if index is None:
        problems.append("no vector index")
    if problems:
        raise EvaluationPrerequisiteError(problems)
    async with session_factory() as session:
        collection = await serving_collection(
            session,
            provider=settings.EMBEDDING_PROVIDER or "",
            model=settings.EMBEDDING_MODEL or "",
            revision=settings.EMBEDDING_MODEL_REVISION,
            dimensions=settings.EMBEDDING_DIMENSIONS or 0,
            input_version=EMBEDDING_INPUT_VERSION,
        )
        try:
            use = await authorize_agent_use(session, user, agent_key)
        except PermissionDeniedError:
            use = None
        if collection is not None:
            session.expunge(collection)
    if collection is None:
        problems.append("no active registered collection for the configured embedding space")
    elif index is not None and await index.get_collection(collection.name) is None:
        problems.append("the registered collection does not exist in Qdrant")
    if use is None:
        problems.append(
            "the evaluator may not use this agent: it must exist, be active and be mapped to one of the "
            "evaluator's roles (set up deliberately; evaluation never activates or maps agents)"
        )
    if problems:
        raise EvaluationPrerequisiteError(problems)
    assert use is not None and collection is not None
    return Prerequisites(agent_id=use.agent_id, collection=collection)


async def verify_labels(
    session: AsyncSession, agent_id: uuid.UUID, collection_id: uuid.UUID, questions: Sequence[Question]
) -> dict[str, tuple[str, dict[str, int]]]:
    """Per question: the worst label status of its positive gold chunks, and problem counts."""
    wanted = {
        label.chunk_id: label.document_id
        for q in questions
        for label in q.relevant_chunks
        if label.grade >= 1
    }
    chunk_status: dict[uuid.UUID, str] = {}
    if wanted:
        ids = list(wanted)
        rows = {
            row.id: row
            for row in (
                await session.execute(
                    select(
                        KnowledgeChunk.id,
                        KnowledgeChunk.document_id,
                        KnowledgeChunk.version_id,
                        KnowledgeChunk.chunking_run_id,
                    ).where(KnowledgeChunk.id.in_(ids))
                )
            ).all()
        }
        verified = exists().where(
            KnowledgeIndexingRun.version_id == KnowledgeChunk.version_id,
            KnowledgeIndexingRun.chunking_run_id == KnowledgeChunk.chunking_run_id,
            KnowledgeIndexingRun.collection_id == collection_id,
            KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
        )
        serving = set(
            (
                await session.scalars(
                    select(KnowledgeChunk.id)
                    .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
                    .where(
                        KnowledgeChunk.id.in_(ids),
                        KnowledgeDocument.current_version_id == KnowledgeChunk.version_id,
                        verified,
                    )
                )
            ).all()
        )
        allowed = {
            c.id for c in await authorize_chunk_ids(session, agent_id, ids, collection_id=collection_id)
        }
        for chunk_id, document_id in wanted.items():
            row = rows.get(chunk_id)
            if row is None:
                chunk_status[chunk_id] = "missing"
            elif row.document_id != document_id:
                chunk_status[chunk_id] = "document_mismatch"
            elif chunk_id not in serving:
                chunk_status[chunk_id] = "stale"
            elif chunk_id not in allowed:
                chunk_status[chunk_id] = "inaccessible"
            else:
                chunk_status[chunk_id] = "ok"
    out: dict[str, tuple[str, dict[str, int]]] = {}
    for question in questions:
        statuses = [chunk_status[label.chunk_id] for label in question.relevant_chunks if label.grade >= 1]
        problems: dict[str, int] = {}
        for status in statuses:
            if status != "ok":
                problems[status] = problems.get(status, 0) + 1
        worst = max(statuses, key=LABEL_SEVERITY.index) if statuses else "ok"
        out[question.id] = (worst, problems)
    return out


async def index_snapshot(
    session: AsyncSession, index: VectorIndex, collection_id: uuid.UUID
) -> dict[str, Any]:
    row = await session.get(KnowledgeVectorCollection, collection_id, populate_existing=True)
    runs = (
        await session.execute(
            select(KnowledgeIndexingRun.id, KnowledgeIndexingRun.version_id, KnowledgeIndexingRun.status)
            .where(
                KnowledgeIndexingRun.collection_id == collection_id,
                KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
            )
            .order_by(KnowledgeIndexingRun.id)
        )
    ).all()
    digest = hashlib.sha256("\n".join(f"{r.id}:{r.version_id}:{r.status}" for r in runs).encode()).hexdigest()
    info = await index.get_collection(row.name) if row is not None else None
    return {
        "collection_id": str(collection_id),
        "status": row.status if row else None,
        "config_version": row.config_version if row else None,
        "verified_runs": len(runs),
        "verified_runs_digest": digest,
        "points_count": info.points_count if info else None,
    }


# --- Configuration ------------------------------------------------------------------------------------------


def capture_configuration(
    settings: Settings,
    collection: KnowledgeVectorCollection,
    options: EvaluationOptions,
    agent_key: str,
    roles: frozenset[str],
    points_count: int | None,
) -> dict[str, Any]:
    """Every setting that affects the numbers; explicitly listed, so no secret can slip in."""
    return {
        "agent_key": agent_key,
        "evaluator_roles": sorted(roles),
        "embedding": {
            "provider": settings.EMBEDDING_PROVIDER,
            "model": settings.EMBEDDING_MODEL,
            "revision": settings.EMBEDDING_MODEL_REVISION,
            "dimensions": settings.EMBEDDING_DIMENSIONS,
            "input_version": EMBEDDING_INPUT_VERSION,
        },
        "collection": {
            "id": str(collection.id),
            "name": collection.name,
            "space_key": collection.space_key,
            "config_version": collection.config_version,
            "distance": collection.distance,
            "normalization": collection.normalization,
            "points_count": points_count,
        },
        "retrieval": {
            "limit": options.resolved_limit(),
            "k_values": list(options.k_values),
            "relevance_threshold": options.relevance_threshold,
            "candidate_multiplier": settings.RETRIEVAL_CANDIDATE_MULTIPLIER,
            "max_candidates": settings.RETRIEVAL_MAX_CANDIDATES,
            "filter_max_ids": settings.RETRIEVAL_FILTER_MAX_IDS,
            "qdrant_timeout_seconds": settings.RETRIEVAL_QDRANT_TIMEOUT_SECONDS,
            "max_query_chars": settings.QUERY_EMBEDDING_MAX_QUERY_CHARS,
        },
        "context": {
            "tokenizer": settings.CONTEXT_TOKENIZER,
            "tokenizer_fallback": settings.CONTEXT_TOKENIZER_FALLBACK,
            "max_tokens": context_token_limit(settings, options.max_tokens),
            "window_tokens": settings.CONTEXT_WINDOW_TOKENS,
            "reserved_tokens": settings.CONTEXT_RESERVED_TOKENS,
            "truncation": settings.CONTEXT_TRUNCATION,
            "min_truncated_tokens": settings.CONTEXT_MIN_TRUNCATED_TOKENS,
            "dedup_shingle_words": settings.CONTEXT_DEDUP_SHINGLE_WORDS,
            "dedup_jaccard": settings.CONTEXT_DEDUP_JACCARD,
            "dedup_containment": settings.CONTEXT_DEDUP_CONTAINMENT,
        },
        "metrics_version": METRICS_VERSION,
    }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --- Run --------------------------------------------------------------------------------------------------


async def _evaluate_question(
    question: Question,
    *,
    session_factory: SessionFactory,
    settings: Settings,
    user: Any,
    agent_key: str,
    embedder: TimedEmbedder,
    index: TimedIndex,
    hasher: QueryHasher,
    prerequisites: Prerequisites,
    options: EvaluationOptions,
    result: QuestionResult,
) -> dict[str, Any] | None:
    """Fill ``result``; return the private details (or None)."""
    embedder.elapsed_ms = index.elapsed_ms = 0.0
    started = time.perf_counter()
    try:
        async with session_factory() as session:
            found = await retrieval.search(
                session,
                settings,
                user,
                agent_key,
                question.query,
                options.resolved_limit(),
                embedder=embedder,  # type: ignore[arg-type]
                index=index,
                hasher=hasher,
            )
    except AppError as exc:
        result.outcome, result.error_code = "failed", exc.code
        return None
    retrieval_ms = (time.perf_counter() - started) * 1000

    ids = [item.chunk_id for item in found.results]
    async with session_factory() as session:  # an independent re-check with the production rules
        allowed = {
            c.id
            for c in await authorize_chunk_ids(
                session, prerequisites.agent_id, ids, collection_id=prerequisites.collection.id
            )
        }
    grades = question.graded_chunks()
    # An unauthorised result is never credited: it is replaced by a placeholder id in the ranked
    # lists below (the gold set, and so the recall denominator, stays complete).
    unauthorized = {cid for cid in ids if cid not in allowed}
    result.retrieved = [
        RetrievedRecord(
            rank=rank,
            chunk_id=str(item.chunk_id),
            document_id=str(item.document_id),
            score=item.score,
            grade=grades.get(item.chunk_id),
            authorized=item.chunk_id in allowed,
        )
        for rank, item in enumerate(found.results, start=1)
    ]
    result.unauthorized = sum(1 for cid in ids if cid in unauthorized)
    result.duplicates = duplicate_count(ids)
    result.top_score = found.results[0].score if found.results else None

    started = time.perf_counter()
    context = assemble_context(found, settings, max_tokens=options.max_tokens)
    context_ms = (time.perf_counter() - started) * 1000

    relevant = (
        relevant_set(grades, options.relevance_threshold) - unauthorized if question.answerable else None
    )
    result.context = context_record(evaluate_context(context, found.results, relevant))
    if question.answerable and result.label_status == "ok":
        authorized_ranked = [cid if cid in allowed else uuid.UUID(int=0) for cid in ids]
        documents = [
            item.document_id if item.chunk_id in allowed else uuid.UUID(int=0) for item in found.results
        ]
        relevant_documents = {
            label.document_id
            for label in question.relevant_chunks
            if label.grade >= options.relevance_threshold
        } | {
            label.document_id
            for label in question.relevant_documents
            if label.grade >= options.relevance_threshold
        }
        if relevant_set(grades, options.relevance_threshold):
            result.metrics = question_metrics(
                authorized_ranked,
                documents,
                grades,
                relevant_documents,
                options.k_values,
                options.relevance_threshold,
            )
        else:
            result.label_status = "below_threshold"
    result.latency_ms = {
        "embedding_ms": embedder.elapsed_ms,
        "qdrant_ms": index.elapsed_ms,
        "retrieval_ms": retrieval_ms,
        "context_ms": context_ms,
        "total_ms": retrieval_ms + context_ms,
    }
    if not options.include_sensitive:
        return None
    return {
        "question_id": question.id,
        "query": question.query,
        "retrieved": [
            {
                "rank": rank,
                "chunk_id": str(item.chunk_id),
                "score": item.score,
                "grade": grades.get(item.chunk_id),
                "title": item.document_title,
                "source_url": item.source_url,
                "heading_path": item.heading_path,
                "content_preview": " ".join(item.content.split())[:300],
            }
            for rank, item in enumerate(found.results, start=1)
        ],
        "context_status": context.status.value,
    }


async def run_evaluation(
    loaded: LoadedDataset,
    *,
    session_factory: SessionFactory,
    settings: Settings,
    user: Any,
    agent_key: str,
    embedder: Any,
    index: VectorIndex | None,
    hasher: QueryHasher,
    options: EvaluationOptions,
    software: dict[str, Any],
) -> EvaluationRun:
    """Evaluate ``loaded`` (see the module docstring). Raises ``EvaluationPrerequisiteError``
    before any query when the run cannot be meaningful or safe."""
    ensure_local_database(settings)
    problems = validate_options(options, settings)
    if problems:
        raise EvaluationPrerequisiteError(problems)
    created_at = _now()
    prerequisites = await check_prerequisites(session_factory, settings, user, agent_key, embedder, index)
    assert index is not None
    questions = loaded.dataset.questions
    async with session_factory() as session:
        labels = await verify_labels(session, prerequisites.agent_id, prerequisites.collection.id, questions)
        before = await index_snapshot(session, index, prerequisites.collection.id)

    timed_embedder, timed_index = TimedEmbedder(embedder), TimedIndex(index)
    results: list[QuestionResult] = []
    private: list[dict[str, Any]] = []
    cold_pending = True
    for question in questions:
        status, label_problems = labels[question.id]
        result = QuestionResult(
            question_id=question.id,
            category=question.category.value,
            answerable=question.answerable,
            label_status=status,
            label_problems=label_problems,
        )
        details = await _evaluate_question(
            question,
            session_factory=session_factory,
            settings=settings,
            user=user,
            agent_key=agent_key,
            embedder=timed_embedder,
            index=timed_index,
            hasher=hasher,
            prerequisites=prerequisites,
            options=options,
            result=result,
        )
        if result.outcome == "evaluated" and cold_pending:
            result.cold, cold_pending = True, False
        results.append(result)
        if details is not None:
            private.append(details)
        logger.info(
            "evaluation.question id=%s outcome=%s error=%s results=%s labels=%s ms=%.0f",
            question.id,
            result.outcome,
            result.error_code,
            len(result.retrieved),
            result.label_status,
            result.latency_ms.get("total_ms", 0.0),
        )

    async with session_factory() as session:
        after = await index_snapshot(session, index, prerequisites.collection.id)
    expected_identity = (
        settings.EMBEDDING_PROVIDER,
        settings.EMBEDDING_MODEL,
        settings.EMBEDDING_MODEL_REVISION,
        settings.EMBEDDING_DIMENSIONS,
    )
    identities = sorted(timed_embedder.identities, key=str)
    consistency = {
        "index_before": before,
        "index_after": after,
        "index_unchanged": before == after,
        "embedding_identities": [list(i) for i in identities],
        "embedding_identity_consistent": all(i == expected_identity for i in identities),
    }
    dataset = loaded.dataset
    report = build_report(
        run_id=options.run_id,
        created_at=created_at,
        finished_at=_now(),
        dataset={
            "dataset_version": dataset.dataset_version,
            "schema_version": dataset.schema_version,
            "checksum": loaded.checksum,
            "synthetic": dataset.synthetic,
            "validated_by_recorded": bool(dataset.validated_by),
            "questions": len(questions),
            "answerable": sum(q.answerable for q in questions),
            "unanswerable": sum(not q.answerable for q in questions),
        },
        software=software,
        configuration=capture_configuration(
            settings,
            prerequisites.collection,
            options,
            agent_key,
            frozenset(user.roles),
            before["points_count"],
        ),
        consistency=consistency,
        results=results,
        k_values=options.k_values,
    )
    sensitive = None
    if options.include_sensitive:
        sensitive = {
            "run_id": options.run_id,
            "warning": "Contains query text and document excerpts. Keep local.",
            "questions": private,
        }
    return EvaluationRun(report=report, private=sensitive, results=results)
