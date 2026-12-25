"""Indexing workers (Stage 3.7): ``indexing``, ``deletion`` (cleanup) and ``reindex``
(reconciliation) jobs, all on the shared PostgreSQL queue (``LeasedJobWorker``: skip-locked
claims, leases, heartbeats, fenced commits, retries with backoff).

Qdrant writes are external side effects: they cannot join the PostgreSQL transaction. The
design therefore makes every write safe to repeat and records success only after reading back:

1. Re-check that the embedding run may be indexed (``policy.check_indexable``).
2. Register the space's collection (PostgreSQL) and create or verify it in Qdrant.
3. Fenced commit: the indexing run is ``indexing``, owned by this job.
4. Per batch (``INDEXING_BATCH_SIZE`` points, read and verified from PostgreSQL): upsert with
   ``wait=true``, read the points back with vectors and payloads and compare them; a fenced
   progress commit follows each batch, so a cancelled job or a lost lease stops here.
5. Fenced commit: supersede the version's previous verified run in this collection, mark this
   run ``verified``, record the chunks' point IDs, move the version to ``indexed`` (never to
   ``active``), complete the job, audit.

Crash after an upsert and before step 5: the job is retried or taken over; deterministic point
IDs make the repeated upsert overwrite the same points; step 5 happens after verification.
A job is never completed because an upsert returned: only verified points count.

Transient Qdrant errors (unavailable, timeout, 5xx) are retried inside the job
(``INDEXING_MAX_ATTEMPTS``) and then by the job queue; permanent ones (credentials, bad
request, incompatible collection, invalid vectors) fail the job at once.

Never logged: chunk text, vectors, payload values, Qdrant credentials.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError
from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.embeddings.models import KnowledgeChunkEmbedding, KnowledgeEmbeddingRun
from app.modules.indexing import collections as coll
from app.modules.indexing import policy
from app.modules.indexing.loader import (
    BuiltPoint,
    PointRejected,
    RunContext,
    count_embeddings,
    load_page,
    point_ids,
)
from app.modules.indexing.models import (
    IndexingRunStatus,
    KnowledgeIndexingRun,
    KnowledgeVectorCollection,
)
from app.modules.indexing.points import point_id, point_matches
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import ACTIVE_JOB_STATUSES, IngestionJob, JobEventType, JobType
from app.modules.ingestion.worker import FailureHook, JobFailure, LeasedJobWorker
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import AuditEntity, ChunkIndexingStatus, VersionStatus
from app.modules.knowledge.models import KnowledgeChunk, KnowledgeDocumentVersion
from app.modules.vector_store.base import VectorIndex, VectorRecord, VectorStoreError

logger = logging.getLogger("app.indexer")
T = TypeVar("T")
_SAMPLE = 20  # sample IDs kept per reconciliation category
_SCROLL_PAGE = 256
# Pipeline statuses a version passes through to reach 'indexed' (Stage 3.1 transitions).
_TO_INDEXED: dict[str, tuple[VersionStatus, ...]] = {
    VersionStatus.APPROVED.value: (
        VersionStatus.INGESTION_PENDING,
        VersionStatus.PROCESSING,
        VersionStatus.INDEXED,
    ),
    VersionStatus.FAILED.value: (
        VersionStatus.INGESTION_PENDING,
        VersionStatus.PROCESSING,
        VersionStatus.INDEXED,
    ),
    VersionStatus.INGESTION_PENDING.value: (VersionStatus.PROCESSING, VersionStatus.INDEXED),
    VersionStatus.PROCESSING.value: (VersionStatus.INDEXED,),
}


@dataclass(frozen=True, slots=True)
class IndexingLimits:
    batch_size: int = 128
    max_attempts: int = 3
    max_points_per_job: int = 200_000
    collection_prefix: str = "dsh_kms"
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 10.0


@dataclass(slots=True)
class Stats:
    qdrant_ms: int = 0
    retries: int = 0
    batches: int = 0
    upserted: int = 0
    verified: int = 0
    repaired: int = 0


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid_param(job: IngestionJob, name: str) -> uuid.UUID:
    try:
        return uuid.UUID(str((job.parameters or {}).get(name)))
    except ValueError:
        raise JobFailure("invalid_job", f"The job has no valid {name}.") from None


class _IndexWorkerBase(LeasedJobWorker):
    """Qdrant access with in-job retries, plus helpers shared by the three job types."""

    logger = logger

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        index: VectorIndex,
        *,
        limits: IndexingLimits | None = None,
        **kwargs: Any,
    ):
        super().__init__(session_factory, **kwargs)
        self._index = index
        self._limits = limits or IndexingLimits()

    async def _qdrant(self, job_id: uuid.UUID, stats: Stats, work: Callable[[], Awaitable[T]]) -> T:
        """Run one Qdrant operation under heartbeats; retry transient errors with backoff."""
        attempt = 0
        while True:
            attempt += 1
            started = time.monotonic()
            try:
                return await self._with_heartbeat(job_id, work())
            except VectorStoreError as exc:
                if not exc.retryable or attempt >= self._limits.max_attempts:
                    self.log_event("qdrant_failed", job_id=str(job_id), code=exc.code, attempts=attempt)
                    raise JobFailure(exc.code, exc.message[:500], retryable=exc.retryable) from None
                stats.retries += 1
                delay = min(
                    self._limits.backoff_base_seconds * 2 ** (attempt - 1), self._limits.backoff_max_seconds
                )
                self.log_event("qdrant_retry", job_id=str(job_id), code=exc.code, attempt=attempt)
                await asyncio.sleep(delay)
            finally:
                stats.qdrant_ms += int((time.monotonic() - started) * 1000)

    async def _ensure_collection(
        self, job_id: uuid.UUID, stats: Stats, row: KnowledgeVectorCollection
    ) -> coll.EnsureResult:
        try:
            result = await self._qdrant(job_id, stats, lambda: coll.ensure_in_index(self._index, row))
        except coll.CollectionIncompatible as exc:
            self.log_event("collection_incompatible", job_id=str(job_id), collection=row.name, code=exc.code)
            raise JobFailure(exc.code, exc.message) from None
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, job_id)
            locked = await session.get(KnowledgeVectorCollection, row.id, with_for_update=True)
            assert locked is not None
            locked.qdrant_verified_at = _now()
            if result.recreated_missing:
                jobs._event(
                    session,
                    job,
                    JobEventType.WARNING,
                    message="registered collection was missing in Qdrant; created again empty",
                    details={"collection": row.name},
                )
                record_knowledge_event(
                    session,
                    "vector_collection.recreated_missing",
                    AuditEntity.INGESTION_JOB,
                    job_id,
                    actor_id=None,
                    new_values={"collection_id": row.id, "collection": row.name},
                )
        if result.created:
            self.log_event("collection_created", job_id=str(job_id), collection=row.name)
        return result

    async def _write_points(
        self,
        job_id: uuid.UUID,
        stats: Stats,
        collection: str,
        points: Sequence[BuiltPoint],
        *,
        check_first: bool = False,
    ) -> None:
        """Upsert ``points`` and verify them by reading back; one repair attempt for mismatches.

        ``check_first``: read first and upsert only points that are missing or differ (used when
        re-checking an already verified run and for reconciliation repairs)."""
        pending = list(points)
        if check_first:
            pending = await self._mismatched(job_id, stats, collection, pending)
            stats.verified += len(points) - len(pending)
            stats.repaired += len(pending)
        for attempt in range(2):
            if not pending:
                return
            records = [VectorRecord(p.id, p.vector, p.payload) for p in pending]
            await self._qdrant(job_id, stats, lambda r=records: self._index.upsert(collection, r))
            stats.upserted += len(pending)
            bad = await self._mismatched(job_id, stats, collection, pending)
            stats.verified += len(pending) - len(bad)
            if bad and attempt == 0:
                self.log_event("verification_retry", job_id=str(job_id), mismatched=len(bad))
            pending = bad
        if pending:
            raise JobFailure(
                "verification_failed",
                f"{len(pending)} point(s) could not be read back as written.",
                retryable=True,
            )

    async def _mismatched(
        self, job_id: uuid.UUID, stats: Stats, collection: str, points: Sequence[BuiltPoint]
    ) -> list[BuiltPoint]:
        stored = await self._qdrant(
            job_id, stats, lambda: self._index.retrieve(collection, [p.id for p in points], with_vectors=True)
        )
        by_id = {s.id: s for s in stored}
        return [
            p
            for p in points
            if (s := by_id.get(p.id)) is None or not point_matches(s.payload, s.vector, p.payload, p.vector)
        ]

    async def _reject(self, job_id: uuid.UUID, version_id: uuid.UUID, exc: PointRejected) -> JobFailure:
        async with self._sessions() as session, session.begin():
            record_knowledge_event(
                session,
                "indexing.point_rejected",
                AuditEntity.VERSION,
                version_id,
                actor_id=None,
                new_values={"job_id": job_id, "code": exc.code, "chunk_id": exc.chunk_id},
            )
        self.log_event("point_rejected", job_id=str(job_id), code=exc.code, chunk_id=str(exc.chunk_id))
        return JobFailure(exc.code, exc.message)


class IndexingWorker(_IndexWorkerBase):
    job_type = JobType.INDEXING
    event_prefix = "indexing"

    async def _process(self, job_id: uuid.UUID) -> None:
        started = time.monotonic()
        stats = Stats()
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None or job.version_id is None:
                raise JobFailure("invalid_job", "The job has no document version.")
            try:
                ctx = await RunContext.load(session, _uuid_param(job, "embedding_run_id"))
            except PointRejected as exc:
                raise JobFailure(exc.code, exc.message) from None
            if ctx.embedding_run.version_id != job.version_id:  # never another version's vectors
                raise JobFailure(
                    "embedding_run_not_found", "The embedding run does not belong to this version."
                )
            await self._recheck(session, ctx)
            expected = await count_embeddings(session, ctx.embedding_run.id)
            if expected != ctx.embedding_run.chunk_count or expected == 0:
                raise JobFailure("embedding_incomplete", "The embedding run has missing vectors.")
            if expected > self._limits.max_points_per_job:
                raise JobFailure("point_budget_exceeded", f"{expected} points exceed the per-job limit.")
            try:
                row = await coll.get_or_register(session, ctx.embedding_run, self._limits.collection_prefix)
            except coll.CollectionIncompatible as exc:
                raise JobFailure(exc.code, exc.message) from None
        await self._ensure_collection(job_id, stats, row)
        run_id, reverify = await self._begin(job_id, ctx, row, expected)

        last_index = -1
        while True:
            async with self._sessions() as session:
                try:
                    page = await load_page(
                        session, ctx, after_index=last_index, limit=self._limits.batch_size
                    )
                except PointRejected as exc:
                    raise await self._reject(job_id, ctx.embedding_run.version_id, exc) from None
            if not page:
                break
            await self._write_points(job_id, stats, row.name, page, check_first=reverify)
            stats.batches += 1
            last_index = page[-1].chunk_index
            await self._progress(job_id, run_id, stats, expected)
        if stats.verified != expected:
            raise JobFailure("verification_failed", "Not every expected point was verified.", retryable=True)
        duration = int((time.monotonic() - started) * 1000)
        await self._finish(job_id, run_id, ctx, row, stats, expected, duration, reverify)

    async def _recheck(self, session: AsyncSession, ctx: RunContext) -> None:
        erun = await session.get(KnowledgeEmbeddingRun, ctx.embedding_run.id, populate_existing=True)
        crun = await session.get(KnowledgeChunkingRun, ctx.chunking_run.id, populate_existing=True)
        assert erun is not None and crun is not None
        try:
            await policy.check_indexable(session, erun, crun)
        except ConflictError as exc:
            raise JobFailure("input_not_eligible", exc.message[:200]) from None

    async def _begin(
        self, job_id: uuid.UUID, ctx: RunContext, row: KnowledgeVectorCollection, expected: int
    ) -> tuple[uuid.UUID, bool]:
        """Fenced: create or take over the indexing run. Returns (run id, re-verify mode)."""
        erun = ctx.embedding_run
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            # Share lock: a reconcile deletion batch holds this row exclusively while it re-checks which
            # points are live, so a run created here is either visible to that re-check or writes its
            # points only after the batch is deleted.
            await session.get(KnowledgeVectorCollection, row.id, with_for_update={"read": True})
            run = await session.scalar(
                select(KnowledgeIndexingRun)
                .where(
                    KnowledgeIndexingRun.embedding_run_id == erun.id,
                    KnowledgeIndexingRun.collection_id == row.id,
                )
                .with_for_update()
            )
            reverify = False  # existing points are checked before anything is written
            serving = False  # the run keeps serving retrieval while it is re-checked
            if run is None:
                run = KnowledgeIndexingRun(
                    id=uuid.uuid4(),
                    job_id=job_id,
                    embedding_run_id=erun.id,
                    chunking_run_id=erun.chunking_run_id,
                    version_id=erun.version_id,
                    collection_id=row.id,
                    status=IndexingRunStatus.INDEXING.value,
                )
                session.add(run)
            elif run.status == IndexingRunStatus.DELETING:
                raise JobFailure(
                    "indexing_run_busy",
                    "The indexing run's points are being deleted; finish or retry the cleanup first.",
                )
            else:
                serving = run.status == IndexingRunStatus.VERIFIED
                # A superseded run (its chunking configuration was chosen again) still has its points:
                # re-check them instead of rewriting, and serve again only once verified.
                reverify = serving or run.status == IndexingRunStatus.SUPERSEDED
                if not serving:
                    run.status = IndexingRunStatus.INDEXING.value
                    run.superseded_at = None  # only 'superseded' rows carry it (database check)
                run.job_id = job_id
            run.point_count = expected
            run.batch_size = self._limits.batch_size
            run.started_at = _now()
            run.last_error_code = None
            if not serving:
                run.upserted_count = run.verified_count = run.missing_count = run.failed_count = 0
                run.batch_count = run.retry_count = run.qdrant_ms = run.duration_ms = 0
            await session.flush()
            run_id = run.id
        self.log_event("run_started", job_id=str(job_id), indexing_run_id=str(run_id), points=expected)
        return run_id, reverify

    async def _progress(self, job_id: uuid.UUID, run_id: uuid.UUID, stats: Stats, expected: int) -> None:
        """Fenced progress commit after each batch (stops a cancelled job or a lost lease)."""
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, job_id)
            run = await session.get(KnowledgeIndexingRun, run_id, with_for_update=True)
            assert run is not None
            if run.status == IndexingRunStatus.INDEXING:
                run.upserted_count = min(stats.upserted, 2**31 - 1)
                run.verified_count = min(stats.verified, expected)
                run.batch_count, run.retry_count, run.qdrant_ms = (
                    stats.batches,
                    stats.retries,
                    stats.qdrant_ms,
                )
            percent = min(99, stats.verified * 100 // max(expected, 1))
            if percent // 25 > job.progress_percent // 25:
                await jobs.report_progress(session, None, job_id, percent, "points verified")
            else:
                job.progress_percent = percent

    async def _finish(
        self,
        job_id: uuid.UUID,
        run_id: uuid.UUID,
        ctx: RunContext,
        row: KnowledgeVectorCollection,
        stats: Stats,
        expected: int,
        duration_ms: int,
        reverify: bool,
    ) -> None:
        async with self._sessions() as session:
            ids = await point_ids(session, ctx.embedding_run)
        now = _now()
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            await self._recheck(session, ctx)
            run = await session.get(KnowledgeIndexingRun, run_id, with_for_update=True)
            assert run is not None
            superseded = await session.execute(
                update(KnowledgeIndexingRun)
                .where(
                    KnowledgeIndexingRun.version_id == run.version_id,
                    KnowledgeIndexingRun.collection_id == run.collection_id,
                    KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
                    KnowledgeIndexingRun.id != run.id,
                )
                .values(status=IndexingRunStatus.SUPERSEDED.value, superseded_at=now)
                .returning(KnowledgeIndexingRun.id)
                .execution_options(synchronize_session=False)
            )
            superseded_ids = [str(i) for i in superseded.scalars()]
            await session.flush()  # free the one-verified-run slot first
            run.status = IndexingRunStatus.VERIFIED.value
            run.point_count = run.verified_count = expected
            run.upserted_count = min(stats.upserted, 2**31 - 1)
            run.missing_count = run.failed_count = 0
            run.batch_count, run.retry_count, run.qdrant_ms = stats.batches, stats.retries, stats.qdrant_ms
            run.duration_ms = duration_ms
            run.verified_at = now
            run.details = {"repaired": stats.repaired, "reverified": reverify, "collection": row.name}
            await session.flush()
            model = ctx.embedding_run.model + (
                f"@{ctx.embedding_run.model_revision[:12]}" if ctx.embedding_run.model_revision else ""
            )
            await session.execute(
                update(KnowledgeChunk),
                [
                    {
                        "id": chunk_id,
                        "indexing_status": ChunkIndexingStatus.INDEXED.value,
                        "qdrant_collection": row.name,
                        "qdrant_point_id": uuid.UUID(pid),
                        "embedding_model": model[:100],
                        "indexed_at": now,
                    }
                    for pid, chunk_id in ids.items()
                ],
            )
            version_changes = await self._advance_version(session, run.version_id)
            summary = {
                "indexing_run_id": str(run.id),
                "collection_id": str(row.id),
                "collection": row.name,
                "points": expected,
                "verified": expected,
                "upserted": stats.upserted,
                "repaired": stats.repaired,
                "reverified": reverify,
                "batches": stats.batches,
                "retries": stats.retries,
                "qdrant_ms": stats.qdrant_ms,
                "duration_ms": duration_ms,
                "superseded_runs": superseded_ids,
                "version_status": version_changes,
            }
            await jobs.complete_job(session, None, job_id, result_summary=summary)
            record_knowledge_event(
                session,
                "indexing.completed",
                AuditEntity.VERSION,
                run.version_id,
                actor_id=None,
                new_values={"job_id": job_id, **summary},
            )
        self.log_event(
            "completed",
            job_id=str(job_id),
            indexing_run_id=str(run_id),
            collection=row.name,
            points=expected,
            upserted=stats.upserted,
            retries=stats.retries,
            qdrant_ms=stats.qdrant_ms,
            duration_ms=duration_ms,
        )

    async def _advance_version(self, session: AsyncSession, version_id: uuid.UUID) -> list[str]:
        """Move the version along the existing pipeline path to 'indexed'. Never to 'active':
        activation stays a separate decision by a ``knowledge.approve`` holder."""
        version = await session.get(KnowledgeDocumentVersion, version_id)
        assert version is not None
        path = _TO_INDEXED.get(version.status, ())
        for target in path:
            await knowledge.set_pipeline_status(session, None, version_id, target)
        return [t.value for t in path]

    async def _fail(self, job_id: uuid.UUID, failure: JobFailure, *, hook: FailureHook | None = None) -> None:
        async def mark(session: AsyncSession, job: IngestionJob, retried: bool) -> None:
            run = await session.scalar(
                select(KnowledgeIndexingRun).where(KnowledgeIndexingRun.job_id == job.id).with_for_update()
            )
            if run is not None and run.status == IndexingRunStatus.INDEXING:
                run.last_error_code = failure.code
                if not retried:  # final: the run stops; cleanup may remove partial points
                    run.status = IndexingRunStatus.FAILED.value
            if hook is not None:
                await hook(session, job, retried)

        await super()._fail(job_id, failure, hook=mark)


class CleanupWorker(_IndexWorkerBase):
    """``deletion`` jobs: delete the points of one indexing run, allowed by ``policy.cleanup_refusal``."""

    job_type = JobType.DELETION
    event_prefix = "cleanup"

    async def _process(self, job_id: uuid.UUID) -> None:
        started = time.monotonic()
        stats = Stats()
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None:
                raise JobFailure("invalid_job", "The job does not exist.")
            run_id = _uuid_param(job, "indexing_run_id")
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            run = await session.get(KnowledgeIndexingRun, run_id, with_for_update=True)
            if run is None or run.version_id != job.version_id:
                raise JobFailure(
                    "indexing_run_not_found", "The indexing run does not belong to this version."
                )
            refusal = await policy.cleanup_refusal(session, run)
            if refusal is not None:
                raise JobFailure("cleanup_not_allowed", refusal)
            row = await session.get(KnowledgeVectorCollection, run.collection_id)
            erun = await session.get(KnowledgeEmbeddingRun, run.embedding_run_id)
            assert row is not None and erun is not None
            if run.status != IndexingRunStatus.DELETING:
                run.details = {**(run.details or {}), "status_before_cleanup": run.status}
                if run.superseded_at is not None:
                    run.details["superseded_at"] = run.superseded_at.isoformat()
            run.status = IndexingRunStatus.DELETING.value
            run.superseded_at = None  # only 'superseded' rows carry it (database check)
            run.job_id = job_id
            ids = await point_ids(session, erun)
        collection, pids = row.name, list(ids)
        info = await self._qdrant(job_id, stats, lambda: self._index.get_collection(collection))
        if info is not None:
            size = self._limits.batch_size
            for start in range(0, len(pids), size):
                batch = pids[start : start + size]
                await self._qdrant(job_id, stats, lambda b=batch: self._index.delete(collection, b))
                left = await self._qdrant(
                    job_id, stats, lambda b=batch: self._index.retrieve(collection, b, with_vectors=False)
                )
                if left:
                    raise JobFailure("delete_not_verified", "Some points are still present.", retryable=True)
                stats.batches += 1
                await self._hold(job_id)
        duration = int((time.monotonic() - started) * 1000)
        now = _now()
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            run = await session.get(KnowledgeIndexingRun, run_id, with_for_update=True)
            assert run is not None
            run.status = IndexingRunStatus.DELETED.value
            run.deleted_at = now
            run.deleted_count = len(pids)
            run.details = {**(run.details or {}), "deleted_qdrant_ms": stats.qdrant_ms}
            await session.execute(
                update(KnowledgeChunk)
                .where(
                    KnowledgeChunk.id.in_(list(ids.values())),
                    KnowledgeChunk.qdrant_collection == collection,
                    KnowledgeChunk.indexing_status == ChunkIndexingStatus.INDEXED.value,
                )
                .values(indexing_status=ChunkIndexingStatus.DELETED.value)
                .execution_options(synchronize_session=False)
            )
            summary = {
                "indexing_run_id": str(run_id),
                "collection": collection,
                "deleted": len(pids),
                "collection_missing": info is None,
                "qdrant_ms": stats.qdrant_ms,
                "retries": stats.retries,
                "duration_ms": duration,
            }
            await jobs.complete_job(session, None, job_id, result_summary=summary)
            record_knowledge_event(
                session,
                "indexing.points_deleted",
                AuditEntity.VERSION,
                run.version_id,
                actor_id=None,
                new_values={"job_id": job_id, **summary},
            )
        self.log_event("completed", job_id=str(job_id), indexing_run_id=str(run_id), deleted=len(pids))


@dataclass(slots=True)
class _Expected:
    run_id: uuid.UUID
    run_status: str
    embedding_run_id: uuid.UUID
    chunk_id: uuid.UUID
    vector_sha256: str


@dataclass(slots=True)
class Report:
    expected: int = 0
    present: int = 0
    missing: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    deleted_still_present: list[str] = field(default_factory=list)
    incomplete_run_points: int = 0
    superseded_points: int = 0
    stale_runs: list[str] = field(default_factory=list)
    collection_missing: bool = False
    incompatible: str | None = None
    repaired: int = 0
    deleted: int = 0
    kept_live: int = 0  # deletion candidates a run started accounting for after the comparison

    def summary(self) -> dict[str, Any]:
        return {
            "expected_points": self.expected,
            "present_points": self.present,
            "missing": len(self.missing),
            "mismatched": len(self.mismatched),
            "unexpected": len(self.unexpected),
            "deleted_still_present": len(self.deleted_still_present),
            "incomplete_run_points": self.incomplete_run_points,
            "superseded_points": self.superseded_points,
            "stale_indexing_runs": self.stale_runs[:_SAMPLE],
            "collection_missing": self.collection_missing,
            "incompatible": self.incompatible,
            "repaired": self.repaired,
            "deleted": self.deleted,
            "kept_live": self.kept_live,
            "samples": {
                "missing": self.missing[:_SAMPLE],
                "mismatched": self.mismatched[:_SAMPLE],
                "unexpected": self.unexpected[:_SAMPLE],
                "deleted_still_present": self.deleted_still_present[:_SAMPLE],
            },
        }


_PRESENT = {IndexingRunStatus.VERIFIED.value, IndexingRunStatus.SUPERSEDED.value}
_GONE = {IndexingRunStatus.DELETED.value, IndexingRunStatus.DELETING.value}


class ReconcileWorker(_IndexWorkerBase):
    """``reindex`` jobs (mode ``reconcile``): compare PostgreSQL with one collection.

    Detects missing points, checksum mismatches, unexpected points, points of deleted runs,
    points of superseded runs or versions, partial points of failed runs, stale ``indexing``
    runs and an incompatible or missing collection. ``repair`` re-writes missing and mismatched
    points of verified and superseded runs (never deletes). ``delete_unexpected`` (requested by a
    ``knowledge.approve`` holder) deletes points no run accounts for and points of deleted runs;
    points of verified or superseded runs are never deleted here.
    """

    job_type = JobType.REINDEX
    event_prefix = "reconcile"

    async def _process(self, job_id: uuid.UUID) -> None:
        started = time.monotonic()
        stats = Stats()
        report = Report()
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None or job.collection_id is None:
                raise JobFailure("invalid_job", "The job names no collection.")
            params = job.parameters or {}
            repair = bool(params.get("repair"))
            delete_unexpected = bool(params.get("delete_unexpected"))
            row = await session.get(KnowledgeVectorCollection, job.collection_id)
            if row is None:  # pragma: no cover - FK
                raise JobFailure("collection_not_found", "The collection is not registered.")
            expected = await self._expected(session, row)
            report.stale_runs = await self._stale_runs(session, row)
            report.superseded_points = await self._superseded_points(session, row)
        report.expected = sum(1 for e in expected.values() if e.run_status in _PRESENT)

        info = await self._qdrant(job_id, stats, lambda: self._index.get_collection(row.name))
        if info is None:
            report.collection_missing = True
            report.missing = [pid for pid, e in expected.items() if e.run_status in _PRESENT]
        else:
            try:
                coll.check_compatible(info, row)
            except coll.CollectionIncompatible as exc:
                report.incompatible = exc.message
            if report.incompatible is None:
                await self._compare(job_id, stats, row.name, expected, report)
        if report.incompatible is None and repair and (report.missing or report.mismatched):
            if info is None:
                await self._ensure_collection(job_id, stats, row)
            await self._repair(job_id, stats, row, expected, report)
        if report.incompatible is None and info is not None and delete_unexpected:
            await self._delete_unaccounted(
                job_id, stats, row, report.unexpected + report.deleted_still_present, report
            )
        duration = int((time.monotonic() - started) * 1000)
        summary = {
            **report.summary(),
            "collection": row.name,
            "repair": repair,
            "delete_unexpected": delete_unexpected,
            "qdrant_ms": stats.qdrant_ms,
            "retries": stats.retries,
            "duration_ms": duration,
        }
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            locked = await session.get(KnowledgeVectorCollection, row.id, with_for_update=True)
            assert locked is not None
            locked.last_reconciled_at = _now()
            locked.reconcile_summary = summary
            await jobs.complete_job(session, None, job_id, result_summary=summary)
            record_knowledge_event(
                session,
                "vector_collection.reconciled",
                AuditEntity.INGESTION_JOB,
                job_id,
                actor_id=None,
                new_values={
                    "collection_id": row.id,
                    **{k: v for k, v in summary.items() if k != "samples"},
                },
            )
        self.log_event(
            "completed",
            job_id=str(job_id),
            collection=row.name,
            missing=len(report.missing),
            mismatched=len(report.mismatched),
            unexpected=len(report.unexpected),
            repaired=report.repaired,
            deleted=report.deleted,
        )

    async def _delete_unaccounted(
        self,
        job_id: uuid.UUID,
        stats: Stats,
        row: KnowledgeVectorCollection,
        doomed: list[str],
        report: Report,
    ) -> None:
        """Delete points no live run accounts for, re-checking PostgreSQL batch by batch.

        The comparison is a snapshot. Since it was taken, an indexing run may have started, or re-indexed
        the chunks of a deleted run (point ids are deterministic per chunk, so they are the same ids).
        Each batch is re-checked while this job holds the collection row exclusively; ``IndexWorker._begin``
        takes the row in share mode before creating or taking over a run, so every run that can write
        points is either seen by the re-check or starts after the batch is gone (and writes its own points).
        """
        size = self._limits.batch_size
        for start in range(0, len(doomed), size):
            batch = doomed[start : start + size]
            async with self._sessions() as session, session.begin():
                await self._checkpoint(session, job_id)
                await session.get(KnowledgeVectorCollection, row.id, with_for_update=True)
                live = await self._live_point_ids(session, row)
                safe = [pid for pid in batch if pid not in live]
                report.kept_live += len(batch) - len(safe)
                if safe:
                    await self._qdrant(job_id, stats, lambda b=safe: self._index.delete(row.name, b))
                    report.deleted += len(safe)
            await self._hold(job_id)

    async def _live_point_ids(self, session: AsyncSession, row: KnowledgeVectorCollection) -> set[str]:
        """Point ids of every run in the collection whose points are not being or already deleted."""
        chunk_ids = await session.scalars(
            select(KnowledgeChunkEmbedding.chunk_id)
            .join(
                KnowledgeIndexingRun,
                KnowledgeIndexingRun.embedding_run_id == KnowledgeChunkEmbedding.embedding_run_id,
            )
            .where(
                KnowledgeIndexingRun.collection_id == row.id, KnowledgeIndexingRun.status.not_in(list(_GONE))
            )
        )
        return {point_id(row.space_key, cid) for cid in chunk_ids}

    async def _expected(self, session: AsyncSession, row: KnowledgeVectorCollection) -> dict[str, _Expected]:
        rows = await session.execute(
            select(
                KnowledgeIndexingRun.id,
                KnowledgeIndexingRun.status,
                KnowledgeChunkEmbedding.embedding_run_id,
                KnowledgeChunkEmbedding.chunk_id,
                KnowledgeChunkEmbedding.vector_sha256,
            )
            .join(
                KnowledgeChunkEmbedding,
                KnowledgeChunkEmbedding.embedding_run_id == KnowledgeIndexingRun.embedding_run_id,
            )
            .where(KnowledgeIndexingRun.collection_id == row.id)
        )
        return {
            point_id(row.space_key, chunk_id): _Expected(run_id, status, erun_id, chunk_id, vsha)
            for run_id, status, erun_id, chunk_id, vsha in rows
        }

    async def _stale_runs(self, session: AsyncSession, row: KnowledgeVectorCollection) -> list[str]:
        rows = await session.scalars(
            select(KnowledgeIndexingRun.id)
            .join(IngestionJob, IngestionJob.id == KnowledgeIndexingRun.job_id)
            .where(
                KnowledgeIndexingRun.collection_id == row.id,
                KnowledgeIndexingRun.status.in_(
                    [IndexingRunStatus.INDEXING.value, IndexingRunStatus.DELETING.value]
                ),
                IngestionJob.status.not_in([s.value for s in ACTIVE_JOB_STATUSES]),
            )
        )
        return [str(r) for r in rows]

    async def _superseded_points(self, session: AsyncSession, row: KnowledgeVectorCollection) -> int:
        """Points kept for runs that no longer serve: superseded runs, or verified runs of
        superseded / archived versions (removable with a cleanup job)."""
        runs = await session.execute(
            select(
                KnowledgeIndexingRun.status, KnowledgeIndexingRun.point_count, KnowledgeDocumentVersion.status
            )
            .join(KnowledgeDocumentVersion, KnowledgeDocumentVersion.id == KnowledgeIndexingRun.version_id)
            .where(
                KnowledgeIndexingRun.collection_id == row.id, KnowledgeIndexingRun.status.in_(list(_PRESENT))
            )
        )
        total = 0
        for run_status, points, version_status in runs:
            if run_status == IndexingRunStatus.SUPERSEDED or version_status in (
                VersionStatus.SUPERSEDED,
                VersionStatus.ARCHIVED,
            ):
                total += points
        return total

    async def _compare(
        self, job_id: uuid.UUID, stats: Stats, name: str, expected: dict[str, _Expected], report: Report
    ) -> None:
        seen: set[str] = set()
        offset: str | None = None
        fields = ("vector_sha256", "embedding_run_id", "chunk_id")
        while True:
            page, offset = await self._qdrant(
                job_id,
                stats,
                lambda o=offset: self._index.scroll(
                    name, limit=_SCROLL_PAGE, offset=o, payload_fields=fields
                ),
            )
            for point in page:
                seen.add(point.id)
                entry = expected.get(point.id)
                if entry is None:
                    report.unexpected.append(point.id)
                elif entry.run_status in _GONE:
                    report.deleted_still_present.append(point.id)
                elif entry.run_status not in _PRESENT:
                    report.incomplete_run_points += 1
                else:
                    report.present += 1
                    payload = point.payload
                    if (
                        payload.get("vector_sha256") != entry.vector_sha256
                        or payload.get("embedding_run_id") != str(entry.embedding_run_id)
                        or payload.get("chunk_id") != str(entry.chunk_id)
                    ):
                        report.mismatched.append(point.id)
            await self._hold(job_id)
            if offset is None:
                break
        report.missing = [pid for pid, e in expected.items() if e.run_status in _PRESENT and pid not in seen]

    async def _repair(
        self,
        job_id: uuid.UUID,
        stats: Stats,
        row: KnowledgeVectorCollection,
        expected: dict[str, _Expected],
        report: Report,
    ) -> None:
        by_run: dict[uuid.UUID, set[uuid.UUID]] = {}
        for pid in report.missing + report.mismatched:
            entry = expected[pid]
            by_run.setdefault(entry.embedding_run_id, set()).add(entry.chunk_id)
        for embedding_run_id, chunk_ids in by_run.items():
            async with self._sessions() as session:
                ctx = await RunContext.load(session, embedding_run_id)
            last_index = -1
            while True:
                async with self._sessions() as session:
                    try:
                        page = await load_page(
                            session,
                            ctx,
                            after_index=last_index,
                            limit=self._limits.batch_size,
                            chunk_ids=chunk_ids,
                        )
                    except PointRejected as exc:
                        raise await self._reject(job_id, ctx.embedding_run.version_id, exc) from None
                if not page:
                    break
                await self._write_points(job_id, stats, row.name, page)
                report.repaired += len(page)
                last_index = page[-1].chunk_index
                await self._hold(job_id)
