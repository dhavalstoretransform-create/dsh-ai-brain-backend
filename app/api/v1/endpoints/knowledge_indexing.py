"""Qdrant indexing endpoints (Stage 3.7).

Every route requires ``knowledge.manage``; cleanup, destructive reconciliation and version
activation also need ``knowledge.approve`` (checked in the service). Routes only write jobs and
audit rows: the indexer worker (``python -m app.workers.indexer``) talks to Qdrant. The only
Qdrant call here is the read-only collection statistics, bounded by ``QDRANT_TIMEOUT_SECONDS``.
Responses never contain vectors, payloads, the Qdrant URL or credentials.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import ClientDep, DbSession, SettingsDep, require_permission
from app.integrations.qdrant.client import QdrantConnection, get_qdrant
from app.integrations.qdrant.index import QdrantVectorIndex
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking.schemas import JobEventResponse, ProcessingJobPage, ProcessingJobResponse
from app.modules.indexing import service as indexing
from app.modules.indexing.models import IndexingRunStatus
from app.modules.indexing.schemas import (
    CleanupJobCreate,
    IndexingJobCreate,
    IndexingRunPage,
    IndexingRunResponse,
    ReconcileJobCreate,
    VectorCollectionPage,
    VectorCollectionResponse,
    VectorCollectionStats,
    VersionActivationResponse,
)
from app.modules.ingestion.control import JobAction
from app.modules.ingestion.models import JobStatus
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge", tags=["knowledge vector indexing"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]
StatusFilter = Annotated[JobStatus | None, Query(alias="status")]
RunStatusFilter = Annotated[IndexingRunStatus | None, Query(alias="status")]


def _job(job: object) -> ProcessingJobResponse:
    return ProcessingJobResponse.model_validate(job, from_attributes=True)


# --- Requests -----------------------------------------------------------------------------------


@router.post(
    "/embedding-runs/{run_id}/indexing-jobs",
    response_model=ProcessingJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_indexing(
    run_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: IndexingJobCreate | None = None,
) -> ProcessingJobResponse:
    body = body or IndexingJobCreate()
    job = await indexing.request_indexing(
        session, actor, run_id, start=body.start, priority=body.priority, client=client
    )
    return _job(job)


@router.post(
    "/indexing-runs/{run_id}/cleanup-jobs",
    response_model=ProcessingJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_cleanup(
    run_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: CleanupJobCreate | None = None,
) -> ProcessingJobResponse:
    body = body or CleanupJobCreate()
    job = await indexing.request_cleanup(
        session, actor, run_id, start=body.start, priority=body.priority, client=client
    )
    return _job(job)


@router.post(
    "/vector-collections/{collection_id}/reconcile-jobs",
    response_model=ProcessingJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_reconcile(
    collection_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: ReconcileJobCreate | None = None,
) -> ProcessingJobResponse:
    body = body or ReconcileJobCreate()
    job = await indexing.request_reconcile(
        session,
        actor,
        collection_id,
        repair=body.repair,
        delete_unexpected=body.delete_unexpected,
        start=body.start,
        priority=body.priority,
        client=client,
    )
    return _job(job)


@router.post(
    "/documents/{document_id}/versions/{version_id}/activate",
    response_model=VersionActivationResponse,
)
async def activate_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
) -> VersionActivationResponse:
    return await indexing.activate_version(session, actor, document_id, version_id, client=client)


# --- Job families: indexing-jobs, cleanup-jobs, reconcile-jobs -----------------------------------


def _register_family(path: str, family: str) -> None:
    async def list_family_jobs(
        actor: KnowledgeManager,
        session: DbSession,
        page: Page = 1,
        page_size: PageSize = 20,
        job_status: StatusFilter = None,
        source_id: uuid.UUID | None = None,
        version_id: uuid.UUID | None = None,
    ) -> ProcessingJobPage:
        return await indexing.list_jobs(
            session,
            actor,
            family,
            page=page,
            page_size=page_size,
            status=job_status,
            source_id=source_id,
            version_id=version_id,
        )

    async def get_family_job(
        job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
    ) -> ProcessingJobResponse:
        return _job(await indexing.get_job(session, actor, family, job_id))

    async def list_family_job_events(
        job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
    ) -> list[JobEventResponse]:
        return await indexing.job_events(session, actor, family, job_id)

    async def change_family_job(
        job_id: uuid.UUID, action: JobAction, actor: KnowledgeManager, session: DbSession, client: ClientDep
    ) -> ProcessingJobResponse:
        return _job(await indexing.change_job(session, actor, family, job_id, action, client=client))

    name = family.replace("-", "_")
    router.add_api_route(
        f"/{path}",
        list_family_jobs,
        methods=["GET"],
        response_model=ProcessingJobPage,
        name=f"list_{name}_jobs",
    )
    router.add_api_route(
        f"/{path}/{{job_id}}",
        get_family_job,
        methods=["GET"],
        response_model=ProcessingJobResponse,
        name=f"get_{name}_job",
    )
    router.add_api_route(
        f"/{path}/{{job_id}}/events",
        list_family_job_events,
        methods=["GET"],
        response_model=list[JobEventResponse],
        name=f"list_{name}_job_events",
    )
    router.add_api_route(
        f"/{path}/{{job_id}}/{{action}}",
        change_family_job,
        methods=["POST"],
        response_model=ProcessingJobResponse,
        name=f"change_{name}_job",
    )


for _path, _family in (
    ("indexing-jobs", "indexing"),
    ("cleanup-jobs", "cleanup"),
    ("reconcile-jobs", "reconcile"),
):
    _register_family(_path, _family)


# --- Runs and collections -----------------------------------------------------------------------


@router.get("/indexing-runs", response_model=IndexingRunPage)
async def list_indexing_runs(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    version_id: uuid.UUID | None = None,
    embedding_run_id: uuid.UUID | None = None,
    collection_id: uuid.UUID | None = None,
    run_status: RunStatusFilter = None,
) -> IndexingRunPage:
    return await indexing.list_runs(
        session,
        actor,
        page=page,
        page_size=page_size,
        version_id=version_id,
        embedding_run_id=embedding_run_id,
        collection_id=collection_id,
        status=run_status,
    )


@router.get("/indexing-runs/{run_id}", response_model=IndexingRunResponse)
async def get_indexing_run(
    run_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> IndexingRunResponse:
    return indexing.to_run_response(await indexing.get_run(session, actor, run_id))


@router.get("/vector-collections", response_model=VectorCollectionPage)
async def list_vector_collections(
    actor: KnowledgeManager, session: DbSession, page: Page = 1, page_size: PageSize = 20
) -> VectorCollectionPage:
    return await indexing.list_collections(session, actor, page=page, page_size=page_size)


@router.get("/vector-collections/{collection_id}", response_model=VectorCollectionResponse)
async def get_vector_collection(
    collection_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> VectorCollectionResponse:
    return indexing.to_collection_response(await indexing.get_collection(session, actor, collection_id))


@router.get("/vector-collections/{collection_id}/stats", response_model=VectorCollectionStats)
async def get_vector_collection_stats(
    collection_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    settings: SettingsDep,
    qdrant: Annotated[QdrantConnection, Depends(get_qdrant)],
) -> VectorCollectionStats:
    index = QdrantVectorIndex(qdrant.client, timeout_seconds=settings.QDRANT_TIMEOUT_SECONDS)
    return await indexing.collection_stats(session, actor, collection_id, index)
