"""Embedding jobs and runs (Stage 3.6): request, control, list, read.

* Every function requires ``knowledge.manage``. Vectors are never returned by the API.
* A request only writes rows; the worker (``python -m app.workers.embedder``) calls the
  provider. Embedding generation never runs in a request handler.
* Only the *current* chunking run of an eligible version can be embedded, and only when an
  embedding provider is configured. One active embedding job per version (409 otherwise).
"""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, NotFoundError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking import service as chunking
from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.chunking.schemas import (
    EmbeddingRunPage,
    EmbeddingRunResponse,
    JobEventResponse,
    ProcessingJobPage,
    ProcessingJobResponse,
)
from app.modules.embeddings.models import KnowledgeEmbeddingRun
from app.modules.extraction.service import check_version_eligible
from app.modules.ingestion import control
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, JobStatus, JobType

LABEL = "embedding"


def to_run_response(run: KnowledgeEmbeddingRun) -> EmbeddingRunResponse:
    return EmbeddingRunResponse.model_validate(run, from_attributes=True)


async def request_embedding(
    session: AsyncSession,
    actor: AuthenticatedUser,
    chunking_run_id: uuid.UUID,
    *,
    provider_configured: bool,
    start: bool = True,
    priority: int = 100,
    index: bool = False,
    client: ClientInfo | None = None,
) -> IngestionJob:
    control.require_manage(actor)
    run = await session.get(KnowledgeChunkingRun, chunking_run_id)
    if run is None:
        raise NotFoundError("Chunking run not found.")
    source, document, version = await chunking.load_version(
        session, run.document_id, run.version_id, lock=True
    )
    check_version_eligible(source, document, version)
    if run.status != RunStatus.CURRENT:
        raise ConflictError("Only the version's current chunking run can be embedded.")
    if not provider_configured:
        raise ConflictError("No embedding provider is configured.")
    await control.ensure_no_active(session, JobType.EMBEDDING, run.version_id, LABEL)
    job = await jobs.create_job(
        session,
        actor,
        JobType.EMBEDDING,
        source_id=run.source_id,
        document_id=run.document_id,
        version_id=run.version_id,
        priority=priority,
        parameters={"chunking_run_id": str(run.id), "index": index},
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    control.audit_job(session, "embedding_job.created", job, actor, client)
    await control.commit_new_job(session, LABEL)
    await session.refresh(job)
    return job


async def get_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> IngestionJob:
    return await control.get_job(session, actor, job_id, JobType.EMBEDDING, LABEL)


async def list_jobs(session: AsyncSession, actor: AuthenticatedUser, **filters: Any) -> ProcessingJobPage:
    rows, total = await control.list_jobs(session, actor, JobType.EMBEDDING, **filters)
    return ProcessingJobPage(
        items=[ProcessingJobResponse.model_validate(j, from_attributes=True) for j in rows],
        total=total,
        page=filters["page"],
        page_size=filters["page_size"],
    )


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID
) -> list[JobEventResponse]:
    rows = await control.job_events(session, actor, job_id, JobType.EMBEDDING, LABEL)
    return [JobEventResponse.model_validate(e, from_attributes=True) for e in rows]


async def change_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    job_id: uuid.UUID,
    action: control.JobAction,
    *,
    client: ClientInfo | None = None,
) -> IngestionJob:
    return await control.change_job(
        session,
        actor,
        job_id,
        JobType.EMBEDDING,
        LABEL,
        action,
        recheck=chunking.recheck_version,
        client=client,
    )


async def list_runs(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    version_id: uuid.UUID | None = None,
    chunking_run_id: uuid.UUID | None = None,
    space_key: str | None = None,
    status: str | None = None,
) -> EmbeddingRunPage:
    control.require_manage(actor)
    conditions: list[Any] = []
    for column, value in (
        (KnowledgeEmbeddingRun.version_id, version_id),
        (KnowledgeEmbeddingRun.chunking_run_id, chunking_run_id),
        (KnowledgeEmbeddingRun.space_key, space_key),
        (KnowledgeEmbeddingRun.status, status),
    ):
        if value is not None:
            conditions.append(column == value)
    total = await session.scalar(select(func.count()).select_from(KnowledgeEmbeddingRun).where(*conditions))
    rows = await session.scalars(
        select(KnowledgeEmbeddingRun)
        .where(*conditions)
        .order_by(KnowledgeEmbeddingRun.created_at.desc(), KnowledgeEmbeddingRun.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return EmbeddingRunPage(
        items=[to_run_response(r) for r in rows], total=total or 0, page=page, page_size=page_size
    )


async def get_run(
    session: AsyncSession, actor: AuthenticatedUser, run_id: uuid.UUID
) -> KnowledgeEmbeddingRun:
    control.require_manage(actor)
    run = await session.get(KnowledgeEmbeddingRun, run_id)
    if run is None:
        raise NotFoundError("Embedding run not found.")
    return run
