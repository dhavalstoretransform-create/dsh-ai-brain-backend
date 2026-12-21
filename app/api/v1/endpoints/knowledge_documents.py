"""Knowledge document endpoints (Stage 3.3).

Every route declares its permission explicitly (default deny); the service checks again.

* ``knowledge.manage``  register, list, read, update, archive, upload, download, submit for approval
* ``knowledge.approve`` approve / reject / request changes (and lowering sensitivity, in the service)

Uploads are raw request bodies (``fetch(url, {method: "POST", body: file})``), streamed to a
private temporary file. The file name travels in ``X-Filename`` (percent-encode non-ASCII),
an optional ``X-Content-SHA256`` is verified, and the Content-Type header is ignored: the
format is detected from the bytes. No endpoint activates a version or touches agents.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.api.deps import ClientDep, DbSession, SettingsDep, require_permission
from app.core.exceptions import AppError
from app.integrations.storage import create_storage
from app.integrations.storage.base import FileStorage
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import documents as service
from app.modules.knowledge.constants import DocumentStatus, DocumentType, SensitivityLevel
from app.modules.knowledge.models import KnowledgeDocument
from app.modules.knowledge.schemas import (
    ApprovalEntry,
    ChangeSummary,
    DocumentCreate,
    DocumentDetail,
    DocumentPage,
    DocumentSort,
    DocumentUpdate,
    SortOrder,
    UploadResponse,
    VersionDecision,
    VersionPage,
    VersionResponse,
    VersionSubmit,
)
from app.modules.knowledge.sources import etag
from app.modules.knowledge.uploads import (
    parse_checksum,
    receive_upload,
    rejection_reason,
    sanitize_filename,
)
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge/documents", tags=["knowledge documents"])

KnowledgeManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_MANAGE))]
KnowledgeApprover = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.KNOWLEDGE_APPROVE))]
IfMatch = Annotated[str | None, Header(max_length=200)]
Page = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def get_storage(settings: SettingsDep) -> FileStorage:
    return create_storage(settings)


Storage = Annotated[FileStorage, Depends(get_storage)]


def _detail(response: Response, document: KnowledgeDocument) -> DocumentDetail:
    response.headers["ETag"] = etag(document)  # type: ignore[arg-type]  # same id/updated_at contract
    return service.to_detail(document)


@router.post("", response_model=DocumentDetail, status_code=status.HTTP_201_CREATED)
async def register_document(
    body: DocumentCreate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    settings: SettingsDep,
    response: Response,
) -> DocumentDetail:
    document = await service.register_document(session, actor, body, client)
    response.headers["Location"] = f"{settings.API_V1_PREFIX}{router.prefix}/{document.id}"
    return _detail(response, document)


@router.get("", response_model=DocumentPage)
async def list_documents(
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
    search: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    source_id: uuid.UUID | None = None,
    document_type: DocumentType | None = None,
    status_filter: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    sensitivity_level: SensitivityLevel | None = None,
    sort: DocumentSort = "created_at",
    order: SortOrder = "desc",
) -> DocumentPage:
    return await service.list_documents(
        session,
        actor,
        page=page,
        page_size=page_size,
        search=search,
        source_id=source_id,
        document_type=document_type,
        status_filter=status_filter,
        sensitivity_level=sensitivity_level,
        sort=sort,
        order=order,
    )


@router.get("/{document_id}", response_model=DocumentDetail)
async def get_document(
    document_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, response: Response
) -> DocumentDetail:
    return _detail(response, await service.get_document(session, actor, document_id))


@router.patch("/{document_id}", response_model=DocumentDetail)
async def update_document(
    document_id: uuid.UUID,
    body: DocumentUpdate,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    response: Response,
    if_match: IfMatch = None,
) -> DocumentDetail:
    document = await service.update_document(
        session, actor, document_id, body, if_match=if_match, client=client
    )
    return _detail(response, document)


@router.post("/{document_id}/archive", response_model=DocumentDetail)
async def archive_document(
    document_id: uuid.UUID, actor: KnowledgeManager, session: DbSession, client: ClientDep, response: Response
) -> DocumentDetail:
    return _detail(response, await service.archive_document(session, actor, document_id, client))


@router.post("/{document_id}/upload", response_model=UploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_document_file(
    document_id: uuid.UUID,
    request: Request,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    settings: SettingsDep,
    storage: Storage,
    x_filename: Annotated[str | None, Header(max_length=1024)] = None,
    x_content_sha256: Annotated[str | None, Header(max_length=128)] = None,
    content_length: Annotated[int | None, Header(ge=0)] = None,
    change_summary: Annotated[ChangeSummary, Query()] = "",
) -> UploadResponse:
    await service.prepare_upload(session, actor, document_id)  # 404/409 before reading the body
    try:
        received = await receive_upload(
            request.stream(),
            filename=sanitize_filename(x_filename),
            max_bytes=settings.UPLOAD_MAX_BYTES,
            declared_length=content_length,
            expected_sha256=parse_checksum(x_content_sha256),
        )
    except AppError as error:
        await service.record_upload_rejected(session, actor, document_id, rejection_reason(error), client)
        raise
    try:
        return await service.store_upload(
            session, actor, document_id, received, storage, change_summary=change_summary, client=client
        )
    finally:
        received.discard()


@router.get("/{document_id}/versions", response_model=VersionPage)
async def list_versions(
    document_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    page: Page = 1,
    page_size: PageSize = 20,
) -> VersionPage:
    return await service.list_versions(session, actor, document_id, page=page, page_size=page_size)


@router.get("/{document_id}/versions/{version_id}", response_model=VersionResponse)
async def get_version(
    document_id: uuid.UUID, version_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> VersionResponse:
    return service.to_version(await service.get_version(session, actor, document_id, version_id))


def _content_disposition(filename: str | None, extension: str) -> str:
    name = filename or f"document.{extension}"
    fallback = "".join(ch if ch.isascii() and ch.isprintable() and ch not in '"\\;' else "_" for ch in name)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/{document_id}/versions/{version_id}/content")
async def download_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
    storage: Storage,
) -> StreamingResponse:
    """Download for human review only: always an attachment, never rendered by the browser."""
    version, content = await service.open_version_content(
        session, actor, document_id, version_id, storage, client
    )

    async def body() -> AsyncIterator[bytes]:
        async for chunk in content:
            yield chunk

    extension = (version.metadata_ or {}).get("detected_format", "bin")
    return StreamingResponse(
        body(),
        media_type=version.mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": _content_disposition(version.original_filename, str(extension)),
            "Content-Length": str(version.file_size_bytes),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "no-store",
            "X-Content-SHA256": version.content_hash,
        },
    )


@router.post("/{document_id}/versions/{version_id}/submit", response_model=VersionResponse)
async def submit_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    body: VersionSubmit,
    actor: KnowledgeManager,
    session: DbSession,
    client: ClientDep,
) -> VersionResponse:
    version = await service.submit_version(
        session, actor, document_id, version_id, comment=body.comment, client=client
    )
    return service.to_version(version)


@router.post("/{document_id}/versions/{version_id}/decision", response_model=VersionResponse)
async def decide_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    body: VersionDecision,
    actor: KnowledgeApprover,
    session: DbSession,
    client: ClientDep,
) -> VersionResponse:
    version = await service.decide_version(
        session, actor, document_id, version_id, body.decision, comment=body.comment, client=client
    )
    return service.to_version(version)


@router.get("/{document_id}/versions/{version_id}/approvals", response_model=list[ApprovalEntry])
async def list_approvals(
    document_id: uuid.UUID, version_id: uuid.UUID, actor: KnowledgeManager, session: DbSession
) -> list[ApprovalEntry]:
    return await service.list_approvals(session, actor, document_id, version_id)
