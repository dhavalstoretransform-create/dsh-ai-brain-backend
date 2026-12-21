"""Knowledge source registration endpoints (Stage 3.2).

Every route declares its permission explicitly (default deny). The service functions check
again, so a future caller cannot skip it:

* ``knowledge.manage``  register, list, read, update, validate URL, manage references
* ``knowledge.approve`` change a source's lifecycle status

Bearer-token endpoints: no CSRF check is needed (browsers never attach the header themselves).
Detail responses carry an ``ETag``. Send it back in ``If-Match``:

* PATCH: optional; 412 if the source changed since.
* status changes: mandatory (428 if missing or ``*``, 412 if stale), so an approval or rejection
  only ever applies to the version the approver reviewed.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.api.deps import ClientDep, DbSession, SettingsDep, require_permission
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import sources as service
from app.modules.knowledge.constants import SensitivityLevel, SourceStatus, SourceType, TrustLevel
from app.modules.knowledge.models import KnowledgeSource
from app.modules.knowledge.schemas import (
    ReferenceCreate,
    ReferencePage,
    ReferenceResponse,
    SortOrder,
    SourceCreate,
    SourceDetail,
    SourcePage,
    SourceSort,
    SourceStatusChange,
    SourceUpdate,
    SourceValidationResponse,
)
from app.modules.knowledge.url_validation import UrlValidator, get_url_validator
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge/sources", tags=["knowledge sources"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
KnowledgeApprover = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_APPROVE))]
Validator = Annotated[UrlValidator, Depends(get_url_validator)]
IfMatch = Annotated[str | None, Header(max_length=200)]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def _detail(response: Response, source: KnowledgeSource) -> SourceDetail:
    response.headers["ETag"] = service.etag(source)
    return service.to_detail(source)


@router.post("", response_model=SourceDetail, status_code=status.HTTP_201_CREATED)
async def register_source(
    body: SourceCreate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    settings: SettingsDep,
    response: Response,
) -> SourceDetail:
    source = await service.register_source(session, actor, body, client)
    response.headers["Location"] = f"{settings.API_V1_PREFIX}{router.prefix}/{source.id}"
    return _detail(response, source)


@router.get("", response_model=SourcePage)
async def list_sources(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    search: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    source_type: SourceType | None = None,
    status_filter: Annotated[SourceStatus | None, Query(alias="status")] = None,
    sensitivity_level: SensitivityLevel | None = None,
    trust_level: TrustLevel | None = None,
    sort: SourceSort = "created_at",
    order: SortOrder = "desc",
) -> SourcePage:
    return await service.list_sources(
        session,
        actor,
        page=page,
        page_size=page_size,
        search=search,
        source_type=source_type,
        status_filter=status_filter,
        sensitivity_level=sensitivity_level,
        trust_level=trust_level,
        sort=sort,
        order=order,
    )


@router.get("/{source_id}", response_model=SourceDetail)
async def get_source(
    source_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, response: Response
) -> SourceDetail:
    return _detail(response, await service.get_source(session, actor, source_id))


@router.patch("/{source_id}", response_model=SourceDetail)
async def update_source(
    source_id: uuid.UUID,
    body: SourceUpdate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    response: Response,
    if_match: IfMatch = None,
) -> SourceDetail:
    source = await service.update_source(session, actor, source_id, body, if_match=if_match, client=client)
    return _detail(response, source)


@router.post("/{source_id}/status", response_model=SourceDetail)
async def change_source_status(
    source_id: uuid.UUID,
    body: SourceStatusChange,
    actor: KnowledgeApprover,
    session: DbSession,
    client: ClientDep,
    response: Response,
    if_match: IfMatch = None,
) -> SourceDetail:
    source = await service.change_source_status(
        session, actor, source_id, body, if_match=if_match, client=client
    )
    return _detail(response, source)


@router.post("/{source_id}/validate", response_model=SourceValidationResponse)
async def validate_source_url(
    source_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, client: ClientDep, validator: Validator
) -> SourceValidationResponse:
    return await service.validate_source_url(session, actor, source_id, validator, client)


@router.post("/{source_id}/references", response_model=ReferenceResponse, status_code=status.HTTP_201_CREATED)
async def register_reference(
    source_id: uuid.UUID,
    body: ReferenceCreate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
) -> ReferenceResponse:
    return await service.register_reference(session, actor, source_id, body, client)


@router.get("/{source_id}/references", response_model=ReferencePage)
async def list_references(
    source_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
) -> ReferencePage:
    return await service.list_references(session, actor, source_id, page=page, page_size=page_size)
