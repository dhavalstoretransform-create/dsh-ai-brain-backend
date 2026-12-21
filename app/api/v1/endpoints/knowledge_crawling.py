"""Website crawl endpoints (Stage 3.4).

Every route requires ``knowledge.manage`` explicitly (members, coaches and other read-only
roles are refused); the service functions check again. Approving or activating the source
remains the Stage 3.2 status endpoint, which requires ``knowledge.approve``.

Routes never start background work in the request: they only change database state. Crawling
is done by the separate worker process (``python -m app.workers.crawler``).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.api.deps import ClientDep, DbSession, require_permission
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.crawling import service
from app.modules.crawling.constants import PageStatus
from app.modules.crawling.schemas import (
    CrawlConfigResponse,
    CrawlConfigUpdate,
    CrawlJobAction,
    CrawlJobCreate,
    CrawlJobEventResponse,
    CrawlJobPage,
    CrawlJobResponse,
    CrawlPageList,
)
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge", tags=["knowledge crawling"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
IfMatch = Annotated[str | None, Header(max_length=200)]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]


@router.get("/sources/{source_id}/crawl-config", response_model=CrawlConfigResponse)
async def get_crawl_config(
    source_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, response: Response
) -> CrawlConfigResponse:
    config, source = await service.get_config(session, actor, source_id)
    response.headers["ETag"] = service.config_etag(config)
    return service.to_config_response(config, source)


@router.put("/sources/{source_id}/crawl-config", response_model=CrawlConfigResponse)
async def put_crawl_config(
    source_id: uuid.UUID,
    body: CrawlConfigUpdate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    response: Response,
    if_match: IfMatch = None,
) -> CrawlConfigResponse:
    config, source = await service.put_config(
        session, actor, source_id, body, if_match=if_match, client=client
    )
    response.headers["ETag"] = service.config_etag(config)
    return service.to_config_response(config, source)


@router.post(
    "/sources/{source_id}/crawl-jobs", response_model=CrawlJobResponse, status_code=status.HTTP_201_CREATED
)
async def create_crawl_job(
    source_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    body: CrawlJobCreate | None = None,
) -> CrawlJobResponse:
    job = await service.create_job(session, actor, source_id, start=bool(body and body.start), client=client)
    return service.to_job_response(job)


@router.get("/sources/{source_id}/crawl-jobs", response_model=CrawlJobPage)
async def list_crawl_jobs(
    source_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
) -> CrawlJobPage:
    return await service.list_jobs(session, actor, source_id, page=page, page_size=page_size)


@router.get("/sources/{source_id}/crawl-pages", response_model=CrawlPageList)
async def list_crawl_pages(
    source_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 50,
    crawl_status: PageStatus | None = None,
    job_id: uuid.UUID | None = None,
) -> CrawlPageList:
    return await service.list_pages(
        session, actor, source_id, page=page, page_size=page_size, crawl_status=crawl_status, job_id=job_id
    )


@router.get("/crawl-jobs/{job_id}", response_model=CrawlJobResponse)
async def get_crawl_job(job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession) -> CrawlJobResponse:
    return service.to_job_response(await service.get_job(session, actor, job_id))


@router.get("/crawl-jobs/{job_id}/events", response_model=list[CrawlJobEventResponse])
async def list_crawl_job_events(
    job_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> list[CrawlJobEventResponse]:
    return await service.job_events(session, actor, job_id)


@router.post("/crawl-jobs/{job_id}/{action}", response_model=CrawlJobResponse)
async def change_crawl_job(
    job_id: uuid.UUID, action: CrawlJobAction, actor: KnowledgeManager, session: DbSession, client: ClientDep
) -> CrawlJobResponse:
    return service.to_job_response(await service.change_job(session, actor, job_id, action, client=client))
