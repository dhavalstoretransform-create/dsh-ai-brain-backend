"""Chunking and embedding endpoints (Stage 3.6).

Every route requires ``knowledge.manage``; the service functions check again. Routes only
change database state (jobs, audit rows): chunking and embedding run in separate worker
processes (``python -m app.workers.chunker`` / ``app.workers.embedder``), never in a request
handler. Vectors and provider details beyond the model identity are never returned.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import ClientDep, DbSession, SettingsDep, require_permission
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking import service as chunking
from app.modules.chunking.config import ChunkingConfig
from app.modules.chunking.models import RunStatus
from app.modules.chunking.schemas import (
    ChunkingJobCreate,
    ChunkingRunPage,
    ChunkingRunResponse,
    ChunkPage,
    EmbeddingJobCreate,
    EmbeddingRunPage,
    EmbeddingRunResponse,
    JobEventResponse,
    ProcessingJobPage,
    ProcessingJobResponse,
)
from app.modules.embeddings import service as embeddings
from app.modules.ingestion.control import JobAction
from app.modules.ingestion.models import JobStatus
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge", tags=["knowledge chunking and embeddings"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]
StatusFilter = Annotated[JobStatus | None, Query(alias="status")]
RunStatusFilter = Annotated[RunStatus | None, Query(alias="status")]


# --- Chunking -----------------------------------------------------------------------------------


@router.post(
    "/documents/{document_id}/versions/{version_id}/chunking-jobs",
    response_model=ProcessingJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_chunking(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    settings: SettingsDep,
    body: ChunkingJobCreate | None = None,
) -> ProcessingJobResponse:
    body = body or ChunkingJobCreate()
    job = await chunking.request_chunking(
        session,
        actor,
        document_id,
        version_id,
        ChunkingConfig.from_settings(settings),
        start=body.start,
        priority=body.priority,
        embed=body.embed,
        index=body.index,
        client=client,
    )
    return chunking.to_job_response(job)


@router.get("/chunking-jobs", response_model=ProcessingJobPage)
async def list_chunking_jobs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    job_status: StatusFilter = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> ProcessingJobPage:
    return await chunking.list_jobs(
        session,
        actor,
        page=page,
        page_size=page_size,
        status=job_status,
        source_id=source_id,
        version_id=version_id,
    )


@router.get("/chunking-jobs/{job_id}", response_model=ProcessingJobResponse)
async def get_chunking_job(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> ProcessingJobResponse:
    return chunking.to_job_response(await chunking.get_job(session, actor, job_id))


@router.get("/chunking-jobs/{job_id}/events", response_model=list[JobEventResponse])
async def list_chunking_job_events(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> list[JobEventResponse]:
    return await chunking.job_events(session, actor, job_id)


@router.post("/chunking-jobs/{job_id}/{action}", response_model=ProcessingJobResponse)
async def change_chunking_job(
    job_id: uuid.UUID, action: JobAction, actor: KnowledgeManager, session: DbSession, client: ClientDep
) -> ProcessingJobResponse:
    return chunking.to_job_response(await chunking.change_job(session, actor, job_id, action, client=client))


@router.get("/chunking-runs", response_model=ChunkingRunPage)
async def list_chunking_runs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    run_status: RunStatusFilter = None,
) -> ChunkingRunPage:
    return await chunking.list_runs(
        session,
        actor,
        page=page,
        page_size=page_size,
        source_id=source_id,
        document_id=document_id,
        version_id=version_id,
        status=run_status.value if run_status else None,
    )


@router.get("/chunking-runs/{run_id}", response_model=ChunkingRunResponse)
async def get_chunking_run(
    run_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> ChunkingRunResponse:
    return chunking.to_run_response(await chunking.get_run(session, actor, run_id))


@router.get("/chunking-runs/{run_id}/chunks", response_model=ChunkPage)
async def list_run_chunks(
    run_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, page: Page = 1, page_size: PageSize = 50
) -> ChunkPage:
    return await chunking.list_chunks(session, actor, run_id, page=page, page_size=page_size)


# --- Embeddings ---------------------------------------------------------------------------------


@router.post(
    "/chunking-runs/{run_id}/embedding-jobs",
    response_model=ProcessingJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_embedding(
    run_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    settings: SettingsDep,
    body: EmbeddingJobCreate | None = None,
) -> ProcessingJobResponse:
    body = body or EmbeddingJobCreate()
    job = await embeddings.request_embedding(
        session,
        actor,
        run_id,
        provider_configured=bool((settings.EMBEDDING_PROVIDER or "").strip()),
        index=body.index,
        start=body.start,
        priority=body.priority,
        client=client,
    )
    return chunking.to_job_response(job)


@router.get("/embedding-jobs", response_model=ProcessingJobPage)
async def list_embedding_jobs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    job_status: StatusFilter = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> ProcessingJobPage:
    return await embeddings.list_jobs(
        session,
        actor,
        page=page,
        page_size=page_size,
        status=job_status,
        source_id=source_id,
        version_id=version_id,
    )


@router.get("/embedding-jobs/{job_id}", response_model=ProcessingJobResponse)
async def get_embedding_job(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> ProcessingJobResponse:
    return chunking.to_job_response(await embeddings.get_job(session, actor, job_id))


@router.get("/embedding-jobs/{job_id}/events", response_model=list[JobEventResponse])
async def list_embedding_job_events(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> list[JobEventResponse]:
    return await embeddings.job_events(session, actor, job_id)


@router.post("/embedding-jobs/{job_id}/{action}", response_model=ProcessingJobResponse)
async def change_embedding_job(
    job_id: uuid.UUID, action: JobAction, actor: KnowledgeManager, session: DbSession, client: ClientDep
) -> ProcessingJobResponse:
    return chunking.to_job_response(
        await embeddings.change_job(session, actor, job_id, action, client=client)
    )


@router.get("/embedding-runs", response_model=EmbeddingRunPage)
async def list_embedding_runs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    version_id: uuid.UUID | None = None,
    chunking_run_id: uuid.UUID | None = None,
    space_key: Annotated[str | None, Query(max_length=200)] = None,
    run_status: RunStatusFilter = None,
) -> EmbeddingRunPage:
    return await embeddings.list_runs(
        session,
        actor,
        page=page,
        page_size=page_size,
        version_id=version_id,
        chunking_run_id=chunking_run_id,
        space_key=space_key,
        status=run_status.value if run_status else None,
    )


@router.get("/embedding-runs/{run_id}", response_model=EmbeddingRunResponse)
async def get_embedding_run(
    run_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> EmbeddingRunResponse:
    return embeddings.to_run_response(await embeddings.get_run(session, actor, run_id))
