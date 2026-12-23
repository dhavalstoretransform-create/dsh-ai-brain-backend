"""Content extraction endpoints (Stage 3.5).

Every route requires ``knowledge.manage`` explicitly; the service functions check again.
Routes only change database state (jobs, audit rows): extraction runs in the separate worker
process (``python -m app.workers.extractor``), never in a request handler.

Extracted text is returned only by ``GET /knowledge/extractions/{id}/output``: verified against
its recorded SHA-256, as an attachment, never rendered (``nosniff``, sandbox CSP, ``no-store``),
and audited.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import ClientDep, DbSession, require_permission
from app.api.v1.endpoints.knowledge_documents import Storage
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.extraction import service
from app.modules.extraction.schemas import (
    ExtractionJobAction,
    ExtractionJobCreate,
    ExtractionJobEventResponse,
    ExtractionJobPage,
    ExtractionJobResponse,
    ExtractionPage,
    ExtractionResponse,
    TextKind,
)
from app.modules.extraction.types import ExtractionStatus
from app.modules.ingestion.models import JobStatus
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge", tags=["knowledge extraction"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]


@router.post(
    "/documents/{document_id}/versions/{version_id}/extractions",
    response_model=ExtractionJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_version_extraction(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: ExtractionJobCreate | None = None,
) -> ExtractionJobResponse:
    body = body or ExtractionJobCreate()
    job = await service.request_version_extraction(
        session, actor, document_id, version_id, start=body.start, priority=body.priority, client=client
    )
    return service.to_job_response(job)


@router.post(
    "/sources/{source_id}/crawl-pages/{page_id}/extractions",
    response_model=ExtractionJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_page_extraction(
    source_id: uuid.UUID,
    page_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: ExtractionJobCreate | None = None,
) -> ExtractionJobResponse:
    body = body or ExtractionJobCreate()
    job = await service.request_page_extraction(
        session, actor, source_id, page_id, start=body.start, priority=body.priority, client=client
    )
    return service.to_job_response(job)


@router.get("/extraction-jobs", response_model=ExtractionJobPage)
async def list_extraction_jobs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    job_status: Annotated[JobStatus | None, Query(alias="status")] = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    page_id: uuid.UUID | None = None,
) -> ExtractionJobPage:
    return await service.list_jobs(
        session,
        actor,
        page=page,
        page_size=page_size,
        status=job_status,
        source_id=source_id,
        version_id=version_id,
        page_id=page_id,
    )


@router.get("/extraction-jobs/{job_id}", response_model=ExtractionJobResponse)
async def get_extraction_job(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> ExtractionJobResponse:
    return service.to_job_response(await service.get_job(session, actor, job_id))


@router.get("/extraction-jobs/{job_id}/events", response_model=list[ExtractionJobEventResponse])
async def list_extraction_job_events(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> list[ExtractionJobEventResponse]:
    return await service.job_events(session, actor, job_id)


@router.post("/extraction-jobs/{job_id}/{action}", response_model=ExtractionJobResponse)
async def change_extraction_job(
    job_id: uuid.UUID,
    action: ExtractionJobAction,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
) -> ExtractionJobResponse:
    return service.to_job_response(await service.change_job(session, actor, job_id, action, client=client))


@router.get("/extractions", response_model=ExtractionPage)
async def list_extractions(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    page_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    extraction_status: Annotated[ExtractionStatus | None, Query(alias="status")] = None,
) -> ExtractionPage:
    return await service.list_extractions(
        session,
        actor,
        page=page,
        page_size=page_size,
        source_id=source_id,
        document_id=document_id,
        version_id=version_id,
        page_id=page_id,
        job_id=job_id,
        status=extraction_status.value if extraction_status else None,
    )


@router.get("/extractions/{extraction_id}", response_model=ExtractionResponse)
async def get_extraction(
    extraction_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> ExtractionResponse:
    return service.to_extraction_response(await service.get_extraction(session, actor, extraction_id))


@router.get("/extractions/{extraction_id}/output")
async def download_extraction_output(
    extraction_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    storage: Storage,
    kind: Annotated[TextKind, Query()] = "normalized",
) -> Response:
    """Raw text, normalised text or the metadata document, for human review only."""
    row, data = await service.read_extraction_output(
        session, actor, extraction_id, kind, storage, client=client
    )
    extension = "json" if kind == "metadata" else "txt"
    return Response(
        content=data,
        media_type=service.TEXT_MEDIA_TYPES[kind],
        headers={
            "Content-Disposition": f'attachment; filename="extraction-{row.id}-{kind}.{extension}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "no-store",
            "X-Content-SHA256": {
                "raw": row.raw_text_sha256,
                "normalized": row.normalized_text_sha256,
                "metadata": row.metadata_sha256,
            }[kind]
            or "",
        },
    )
