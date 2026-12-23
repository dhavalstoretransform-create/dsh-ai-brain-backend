"""Chunking jobs and runs (Stage 3.6): request, control, list, read.

* Every function requires ``knowledge.manage``. Chunk text is pre-indexing working material.
* A request only writes rows (a ``chunking`` ingestion job and an audit entry); the separate
  worker (``python -m app.workers.chunker``) does the work.
* Eligibility is the Stage 3.5 rule (approved, not archived/rejected/superseded version of a
  non-archived document of a non-rejected/archived source) plus a successful extraction of
  that version. The request pins that extraction and the configuration into the job, so a
  queued job is reproducible.
* One active chunking job per version (partial unique index): repeated submissions get 409.
* Nothing here approves, activates, embeds, indexes or changes a version's status.
"""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking.config import ChunkingConfig
from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.chunking.schemas import (
    ChunkingRunPage,
    ChunkingRunResponse,
    ChunkPage,
    ChunkResponse,
    JobEventResponse,
    ProcessingJobPage,
    ProcessingJobResponse,
)
from app.modules.extraction.models import KnowledgeExtraction
from app.modules.extraction.service import check_version_eligible
from app.modules.extraction.types import ExtractionStatus
from app.modules.ingestion import control
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, JobStatus, JobType
from app.modules.knowledge.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)

LABEL = "chunking"


def to_job_response(job: IngestionJob) -> ProcessingJobResponse:
    return ProcessingJobResponse.model_validate(job, from_attributes=True)


def to_run_response(run: KnowledgeChunkingRun) -> ChunkingRunResponse:
    return ChunkingRunResponse.model_validate(run, from_attributes=True)


def to_chunk_response(chunk: KnowledgeChunk) -> ChunkResponse:
    path = (chunk.metadata_ or {}).get("heading_path") or []
    data = {
        name: getattr(chunk, name)
        for name in ChunkResponse.model_fields
        if name not in ("heading_path", "metadata")
    }
    return ChunkResponse(heading_path=[str(p) for p in path], metadata_=chunk.metadata_ or {}, **data)


async def load_version(
    session: AsyncSession, document_id: uuid.UUID, version_id: uuid.UUID, *, lock: bool = False
) -> tuple[KnowledgeSource, KnowledgeDocument, KnowledgeDocumentVersion]:
    statement = select(KnowledgeDocument).where(KnowledgeDocument.id == document_id)
    document = (
        await session.execute(statement.with_for_update() if lock else statement)
    ).scalar_one_or_none()
    if document is None:
        raise NotFoundError("Knowledge document not found.")
    version = await session.get(KnowledgeDocumentVersion, version_id)
    if version is None or version.document_id != document_id:  # never reach another document's version
        raise NotFoundError("Document version not found.")
    source = await session.get(KnowledgeSource, document.source_id)
    if source is None:  # pragma: no cover - FK guarantees it
        raise NotFoundError()
    return source, document, version


async def latest_extraction(session: AsyncSession, version_id: uuid.UUID) -> KnowledgeExtraction:
    """The newest extraction of the version that produced text (status ``succeeded``)."""
    row = await session.scalar(
        select(KnowledgeExtraction)
        .where(
            KnowledgeExtraction.version_id == version_id,
            KnowledgeExtraction.status == ExtractionStatus.SUCCEEDED.value,
        )
        .order_by(KnowledgeExtraction.created_at.desc(), KnowledgeExtraction.id)
        .limit(1)
    )
    if row is None:
        raise ConflictError("This version has no successful extraction yet; extract it first.")
    return row


async def recheck_version(session: AsyncSession, job: IngestionJob) -> None:
    if job.document_id is None or job.version_id is None:
        raise NotFoundError()
    source, document, version = await load_version(session, job.document_id, job.version_id)
    check_version_eligible(source, document, version)


async def request_chunking(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    config: ChunkingConfig,
    *,
    start: bool = True,
    priority: int = 100,
    embed: bool = False,
    index: bool = False,
    client: ClientInfo | None = None,
) -> IngestionJob:
    control.require_manage(actor)
    if index and not embed:
        raise InvalidInputError("index", "Indexing follows embedding: set embed as well.")
    source, document, version = await load_version(session, document_id, version_id, lock=True)
    check_version_eligible(source, document, version)
    extraction = await latest_extraction(session, version_id)
    await control.ensure_no_active(session, JobType.CHUNKING, version_id, LABEL)
    job = await jobs.create_job(
        session,
        actor,
        JobType.CHUNKING,
        source_id=source.id,
        document_id=document_id,
        version_id=version_id,
        priority=priority,
        parameters={
            "extraction_id": str(extraction.id),
            "config": config.snapshot(),
            "config_hash": config.config_hash,
            "embed": embed,
            "index": index,
        },
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    control.audit_job(session, "chunking_job.created", job, actor, client)
    await control.commit_new_job(session, LABEL)
    await session.refresh(job)
    return job


# --- Jobs ---------------------------------------------------------------------------------------


async def get_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> IngestionJob:
    return await control.get_job(session, actor, job_id, JobType.CHUNKING, LABEL)


async def list_jobs(session: AsyncSession, actor: AuthenticatedUser, **filters: Any) -> ProcessingJobPage:
    rows, total = await control.list_jobs(session, actor, JobType.CHUNKING, **filters)
    return ProcessingJobPage(
        items=[to_job_response(j) for j in rows],
        total=total,
        page=filters["page"],
        page_size=filters["page_size"],
    )


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID
) -> list[JobEventResponse]:
    rows = await control.job_events(session, actor, job_id, JobType.CHUNKING, LABEL)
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
        session, actor, job_id, JobType.CHUNKING, LABEL, action, recheck=recheck_version, client=client
    )


# --- Runs and chunks ----------------------------------------------------------------------------


async def list_runs(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    status: str | None = None,
) -> ChunkingRunPage:
    control.require_manage(actor)
    conditions: list[Any] = []
    for column, value in (
        (KnowledgeChunkingRun.source_id, source_id),
        (KnowledgeChunkingRun.document_id, document_id),
        (KnowledgeChunkingRun.version_id, version_id),
        (KnowledgeChunkingRun.status, status),
    ):
        if value is not None:
            conditions.append(column == value)
    total = await session.scalar(select(func.count()).select_from(KnowledgeChunkingRun).where(*conditions))
    rows = await session.scalars(
        select(KnowledgeChunkingRun)
        .where(*conditions)
        .order_by(KnowledgeChunkingRun.created_at.desc(), KnowledgeChunkingRun.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return ChunkingRunPage(
        items=[to_run_response(r) for r in rows], total=total or 0, page=page, page_size=page_size
    )


async def get_run(session: AsyncSession, actor: AuthenticatedUser, run_id: uuid.UUID) -> KnowledgeChunkingRun:
    control.require_manage(actor)
    run = await session.get(KnowledgeChunkingRun, run_id)
    if run is None:
        raise NotFoundError("Chunking run not found.")
    return run


async def list_chunks(
    session: AsyncSession, actor: AuthenticatedUser, run_id: uuid.UUID, *, page: int, page_size: int
) -> ChunkPage:
    run = await get_run(session, actor, run_id)
    condition = KnowledgeChunk.chunking_run_id == run.id
    total = await session.scalar(select(func.count()).select_from(KnowledgeChunk).where(condition))
    rows = await session.scalars(
        select(KnowledgeChunk)
        .where(condition)
        .order_by(KnowledgeChunk.chunk_index)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return ChunkPage(
        items=[to_chunk_response(c) for c in rows], total=total or 0, page=page, page_size=page_size
    )
