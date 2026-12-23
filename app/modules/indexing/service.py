"""Indexing jobs, runs, collections and version activation (Stage 3.7).

* Every function requires ``knowledge.manage``. Cleanup jobs, reconciliation with
  ``delete_unexpected`` and version activation also require ``knowledge.approve``.
* Requests only write rows (jobs, audit). Qdrant is written by the indexer worker
  (``python -m app.workers.indexer``), never in a request handler. The only Qdrant call made
  by the API is the read-only, time-bounded collection statistics.
* Collection names, point IDs and payloads are derived by the server; clients only name rows
  (embedding runs, indexing runs, collections) that are checked against PostgreSQL.
"""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError, ServiceUnavailableError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking import service as chunking
from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.chunking.schemas import JobEventResponse, ProcessingJobPage, ProcessingJobResponse
from app.modules.embeddings.models import KnowledgeEmbeddingRun
from app.modules.indexing import policy
from app.modules.indexing.models import IndexingRunStatus, KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.indexing.schemas import (
    IndexingRunPage,
    IndexingRunResponse,
    VectorCollectionPage,
    VectorCollectionResponse,
    VectorCollectionStats,
    VersionActivationResponse,
)
from app.modules.ingestion import control
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import ACTIVE_JOB_STATUSES, IngestionJob, JobStatus, JobType
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.constants import VersionStatus
from app.modules.knowledge.models import KnowledgeDocumentVersion
from app.modules.users.permissions import Permissions
from app.modules.vector_store.base import VectorIndex, VectorStoreError

# Job families: (job type, label used in messages and audit actions).
FAMILIES: dict[str, tuple[JobType, str]] = {
    "indexing": (JobType.INDEXING, "indexing"),
    "cleanup": (JobType.DELETION, "cleanup"),
    "reconcile": (JobType.REINDEX, "reconciliation"),
}


def _require_approve(actor: AuthenticatedUser) -> None:
    if not actor.has_permission(Permissions.KNOWLEDGE_APPROVE):
        raise PermissionDeniedError()


def to_run_response(run: KnowledgeIndexingRun) -> IndexingRunResponse:
    return IndexingRunResponse.model_validate(run, from_attributes=True)


def to_collection_response(row: KnowledgeVectorCollection) -> VectorCollectionResponse:
    return VectorCollectionResponse.model_validate(row, from_attributes=True)


# --- Requests -----------------------------------------------------------------------------------


async def _indexable_run(
    session: AsyncSession, embedding_run_id: uuid.UUID
) -> tuple[KnowledgeEmbeddingRun, KnowledgeChunkingRun]:
    erun = await session.get(KnowledgeEmbeddingRun, embedding_run_id)
    if erun is None:
        raise NotFoundError("Embedding run not found.")
    crun = await session.get(KnowledgeChunkingRun, erun.chunking_run_id)
    if crun is None:  # pragma: no cover - FK
        raise NotFoundError()
    await chunking.load_version(session, crun.document_id, crun.version_id, lock=True)
    await policy.check_indexable(session, erun, crun)
    return erun, crun


async def request_indexing(
    session: AsyncSession,
    actor: AuthenticatedUser,
    embedding_run_id: uuid.UUID,
    *,
    start: bool = True,
    priority: int = 100,
    client: ClientInfo | None = None,
) -> IngestionJob:
    control.require_manage(actor)
    erun, crun = await _indexable_run(session, embedding_run_id)
    await control.ensure_no_active(session, JobType.INDEXING, erun.version_id, "indexing")
    job = await jobs.create_job(
        session,
        actor,
        JobType.INDEXING,
        source_id=crun.source_id,
        document_id=crun.document_id,
        version_id=erun.version_id,
        priority=priority,
        parameters={"embedding_run_id": str(erun.id)},
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    control.audit_job(session, "indexing_job.created", job, actor, client)
    await control.commit_new_job(session, "indexing")
    await session.refresh(job)
    return job


async def queue_indexing_after_embedding(
    session: AsyncSession, embedding_job: IngestionJob, embedding_run: KnowledgeEmbeddingRun
) -> None:
    """Worker chaining (``index=true``): queue indexing unless one is already active."""
    active = await session.scalar(
        select(IngestionJob.id).where(
            IngestionJob.version_id == embedding_run.version_id,
            IngestionJob.job_type == JobType.INDEXING.value,
            IngestionJob.status.in_([s.value for s in ACTIVE_JOB_STATUSES]),
        )
    )
    if active is not None:
        return
    await jobs.create_job(
        session,
        None,
        JobType.INDEXING,
        source_id=embedding_job.source_id,
        document_id=embedding_job.document_id,
        version_id=embedding_run.version_id,
        priority=embedding_job.priority,
        parameters={"embedding_run_id": str(embedding_run.id), "requested_by_job": str(embedding_job.id)},
        initial_status=JobStatus.QUEUED,
        requested_by_id=embedding_job.requested_by_id,
    )


async def request_cleanup(
    session: AsyncSession,
    actor: AuthenticatedUser,
    indexing_run_id: uuid.UUID,
    *,
    start: bool = True,
    priority: int = 100,
    client: ClientInfo | None = None,
) -> IngestionJob:
    control.require_manage(actor)
    _require_approve(actor)  # deletes points
    run = await session.get(KnowledgeIndexingRun, indexing_run_id)
    if run is None:
        raise NotFoundError("Indexing run not found.")
    refusal = await policy.cleanup_refusal(session, run)
    if refusal is not None:
        raise ConflictError(refusal)
    version = await session.get(KnowledgeDocumentVersion, run.version_id)
    assert version is not None
    await control.ensure_no_active(session, JobType.DELETION, run.version_id, "cleanup")
    job = await jobs.create_job(
        session,
        actor,
        JobType.DELETION,
        document_id=version.document_id,
        version_id=run.version_id,
        collection_id=run.collection_id,
        priority=priority,
        parameters={"indexing_run_id": str(run.id)},
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    control.audit_job(session, "cleanup_job.created", job, actor, client)
    await control.commit_new_job(session, "cleanup")
    await session.refresh(job)
    return job


async def request_reconcile(
    session: AsyncSession,
    actor: AuthenticatedUser,
    collection_id: uuid.UUID,
    *,
    repair: bool = False,
    delete_unexpected: bool = False,
    start: bool = True,
    priority: int = 100,
    client: ClientInfo | None = None,
) -> IngestionJob:
    control.require_manage(actor)
    if delete_unexpected:
        _require_approve(actor)  # destructive policy
    row = await session.get(KnowledgeVectorCollection, collection_id)
    if row is None:
        raise NotFoundError("Vector collection not found.")
    active = await session.scalar(
        select(IngestionJob.id).where(
            IngestionJob.collection_id == collection_id,
            IngestionJob.job_type == JobType.REINDEX.value,
            IngestionJob.status.in_([s.value for s in ACTIVE_JOB_STATUSES]),
        )
    )
    if active is not None:
        raise ConflictError("A reconciliation job for this collection is already pending, queued or running.")
    job = await jobs.create_job(
        session,
        actor,
        JobType.REINDEX,
        collection_id=collection_id,
        priority=priority,
        parameters={"mode": "reconcile", "repair": repair, "delete_unexpected": delete_unexpected},
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    control.audit_job(session, "reconcile_job.created", job, actor, client)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(
            "A reconciliation job for this collection is already pending, queued or running."
        ) from None
    await session.refresh(job)
    return job


# --- Job control (three families) ---------------------------------------------------------------


async def _recheck_indexing(session: AsyncSession, job: IngestionJob) -> None:
    try:
        embedding_run_id = uuid.UUID(str((job.parameters or {}).get("embedding_run_id")))
    except ValueError:
        raise ConflictError("The job names no embedding run.") from None
    await _indexable_run(session, embedding_run_id)


async def _recheck_cleanup(session: AsyncSession, job: IngestionJob) -> None:
    run = await session.get(
        KnowledgeIndexingRun, uuid.UUID(str((job.parameters or {}).get("indexing_run_id")))
    )
    if run is None:
        raise NotFoundError("Indexing run not found.")
    refusal = await policy.cleanup_refusal(session, run)
    if refusal is not None:
        raise ConflictError(refusal)


async def _recheck_reconcile(session: AsyncSession, job: IngestionJob) -> None:
    if job.collection_id is None or await session.get(KnowledgeVectorCollection, job.collection_id) is None:
        raise NotFoundError("Vector collection not found.")


_RECHECKS = {"indexing": _recheck_indexing, "cleanup": _recheck_cleanup, "reconcile": _recheck_reconcile}


async def get_job(
    session: AsyncSession, actor: AuthenticatedUser, family: str, job_id: uuid.UUID
) -> IngestionJob:
    job_type, label = FAMILIES[family]
    return await control.get_job(session, actor, job_id, job_type, label)


async def list_jobs(
    session: AsyncSession, actor: AuthenticatedUser, family: str, **filters: Any
) -> ProcessingJobPage:
    job_type, _ = FAMILIES[family]
    rows, total = await control.list_jobs(session, actor, job_type, **filters)
    return ProcessingJobPage(
        items=[ProcessingJobResponse.model_validate(j, from_attributes=True) for j in rows],
        total=total,
        page=filters["page"],
        page_size=filters["page_size"],
    )


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, family: str, job_id: uuid.UUID
) -> list[JobEventResponse]:
    job_type, label = FAMILIES[family]
    rows = await control.job_events(session, actor, job_id, job_type, label)
    return [JobEventResponse.model_validate(e, from_attributes=True) for e in rows]


async def change_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    family: str,
    job_id: uuid.UUID,
    action: control.JobAction,
    *,
    client: ClientInfo | None = None,
) -> IngestionJob:
    job_type, label = FAMILIES[family]
    if family == "cleanup" or (family == "reconcile" and action != "cancel"):
        job = await control.get_job(session, actor, job_id, job_type, label)
        if family == "cleanup" or (job.parameters or {}).get("delete_unexpected"):
            _require_approve(actor)  # starting or retrying a deletion needs approval rights
    return await control.change_job(
        session, actor, job_id, job_type, label, action, recheck=_RECHECKS[family], client=client
    )


# --- Runs and collections -----------------------------------------------------------------------


async def list_runs(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    version_id: uuid.UUID | None = None,
    embedding_run_id: uuid.UUID | None = None,
    collection_id: uuid.UUID | None = None,
    status: IndexingRunStatus | None = None,
) -> IndexingRunPage:
    control.require_manage(actor)
    conditions: list[Any] = []
    for column, value in (
        (KnowledgeIndexingRun.version_id, version_id),
        (KnowledgeIndexingRun.embedding_run_id, embedding_run_id),
        (KnowledgeIndexingRun.collection_id, collection_id),
        (KnowledgeIndexingRun.status, status.value if status else None),
    ):
        if value is not None:
            conditions.append(column == value)
    total = await session.scalar(select(func.count()).select_from(KnowledgeIndexingRun).where(*conditions))
    rows = await session.scalars(
        select(KnowledgeIndexingRun)
        .where(*conditions)
        .order_by(KnowledgeIndexingRun.created_at.desc(), KnowledgeIndexingRun.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return IndexingRunPage(
        items=[to_run_response(r) for r in rows], total=total or 0, page=page, page_size=page_size
    )


async def get_run(session: AsyncSession, actor: AuthenticatedUser, run_id: uuid.UUID) -> KnowledgeIndexingRun:
    control.require_manage(actor)
    run = await session.get(KnowledgeIndexingRun, run_id)
    if run is None:
        raise NotFoundError("Indexing run not found.")
    return run


async def list_collections(
    session: AsyncSession, actor: AuthenticatedUser, *, page: int, page_size: int
) -> VectorCollectionPage:
    control.require_manage(actor)
    total = await session.scalar(select(func.count()).select_from(KnowledgeVectorCollection))
    rows = await session.scalars(
        select(KnowledgeVectorCollection)
        .order_by(KnowledgeVectorCollection.created_at, KnowledgeVectorCollection.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return VectorCollectionPage(
        items=[to_collection_response(r) for r in rows], total=total or 0, page=page, page_size=page_size
    )


async def get_collection(
    session: AsyncSession, actor: AuthenticatedUser, collection_id: uuid.UUID
) -> KnowledgeVectorCollection:
    control.require_manage(actor)
    row = await session.get(KnowledgeVectorCollection, collection_id)
    if row is None:
        raise NotFoundError("Vector collection not found.")
    return row


async def collection_stats(
    session: AsyncSession, actor: AuthenticatedUser, collection_id: uuid.UUID, index: VectorIndex
) -> VectorCollectionStats:
    row = await get_collection(session, actor, collection_id)
    present = [IndexingRunStatus.VERIFIED.value, IndexingRunStatus.SUPERSEDED.value]
    expected = await session.scalar(
        select(func.coalesce(func.sum(KnowledgeIndexingRun.point_count), 0)).where(
            KnowledgeIndexingRun.collection_id == row.id, KnowledgeIndexingRun.status.in_(present)
        )
    )
    verified_runs = await session.scalar(
        select(func.count())
        .select_from(KnowledgeIndexingRun)
        .where(
            KnowledgeIndexingRun.collection_id == row.id,
            KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
        )
    )
    try:
        info = await index.get_collection(row.name)
    except VectorStoreError:
        raise ServiceUnavailableError() from None
    return VectorCollectionStats(
        collection_id=row.id,
        name=row.name,
        exists=info is not None,
        status=info.status if info else None,
        points_count=info.points_count if info else None,
        indexed_vectors_count=info.indexed_vectors_count if info else None,
        expected_points=int(expected or 0),
        verified_runs=int(verified_runs or 0),
    )


# --- Activation ---------------------------------------------------------------------------------


async def activate_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    client: ClientInfo | None = None,
) -> VersionActivationResponse:
    """Make an indexed version the document's active (retrievable) version. A manual decision by
    a ``knowledge.approve`` holder, allowed only when the version's current chunks are verified
    in Qdrant. Supersedes the previous active version (its points stay until cleanup). Agents
    are not changed."""
    control.require_manage(actor)
    _require_approve(actor)
    _source, document, version = await chunking.load_version(session, document_id, version_id, lock=True)
    current_run = await session.scalar(
        select(KnowledgeChunkingRun.id).where(
            KnowledgeChunkingRun.version_id == version.id,
            KnowledgeChunkingRun.status == RunStatus.CURRENT.value,
        )
    )
    verified = None
    if current_run is not None:
        verified = await session.scalar(
            select(KnowledgeIndexingRun.id).where(
                KnowledgeIndexingRun.chunking_run_id == current_run,
                KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
            )
        )
    if verified is None:
        raise ConflictError("The version's current chunks are not verified in a vector collection.")
    if version.status != VersionStatus.INDEXED:
        raise ConflictError(f"Only an indexed version can be activated (this one is '{version.status}').")
    previous = document.current_version_id
    version = await knowledge.activate_version(session, actor, version_id, client=client)
    await session.commit()
    await session.refresh(document)
    await session.refresh(version)
    return VersionActivationResponse(
        document_id=document.id,
        version_id=version.id,
        version_status=version.status,
        document_status=document.status,
        current_version_id=document.current_version_id,
        superseded_version_id=previous if previous != version.id else None,
    )
