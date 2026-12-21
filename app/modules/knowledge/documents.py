"""Knowledge documents (Stage 3.3): register, list, read, update, archive, upload, versions, review.

Rules:

* Every function checks the caller's permission (the endpoints check too). ``knowledge.manage``
  covers document work, uploads and downloads. ``knowledge.approve`` covers approval decisions
  and *lowering* a document's sensitivity (which widens who may see it).
* Versions, approvals, numbering and archiving reuse the Stage 3.1 workflow in ``service``. There
  is no second approval implementation. Nothing here approves, activates or indexes anything.
* Documents attach only to sources that are not ``rejected`` or ``archived``. Files cannot be
  uploaded to ``reference_only`` sources, whose content is never captured.
* A version is the immutable capture of one uploaded file (SHA-256, size, detected type, safe
  name, generated storage key). Re-uploading identical bytes to the same document is refused.
  The same bytes in *another* document are reported, never merged.
* Document metadata edits do not touch versions or their approvals, because approval is bound to
  a version's content hash. The one metadata change that affects exposure, lowering
  ``sensitivity_level``, needs ``knowledge.approve``.
"""

import hashlib
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import (
    AppError,
    ConflictError,
    InvalidInputError,
    NotFoundError,
    PermissionDeniedError,
)
from app.integrations.storage.base import FileStorage, ObjectNotFoundError, generate_object_key
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import service
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import (
    SENSITIVITY_RANK,
    ApprovalStatus,
    AuditEntity,
    DocumentStatus,
    IngestionMethod,
    SourceStatus,
)
from app.modules.knowledge.models import (
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)
from app.modules.knowledge.schemas import (
    ApprovalEntry,
    DocumentCreate,
    DocumentDetail,
    DocumentPage,
    DocumentSummary,
    DocumentUpdate,
    UploadResponse,
    VersionPage,
    VersionResponse,
)
from app.modules.knowledge.sources import _check_if_match, _ensure_owner
from app.modules.knowledge.uploads import ReceivedFile
from app.modules.knowledge.url_validation import check_url
from app.modules.users.permissions import Permissions

logger = logging.getLogger(__name__)

ELIGIBLE_SOURCE_STATUSES = frozenset(
    {SourceStatus.PENDING_REVIEW, SourceStatus.APPROVED, SourceStatus.ACTIVE, SourceStatus.PAUSED}
)
NO_UPLOAD_METHODS = frozenset({IngestionMethod.REFERENCE_ONLY})
STORAGE_PREFIX = "documents"
SCAN_NOT_SCANNED = "not_scanned"  # no malware scanner is configured yet (see the Stage 3.3 doc)
_NOT_NULL_FIELDS = frozenset({"title", "document_type", "language", "sensitivity_level", "metadata"})
_SORT_COLUMNS = {
    "created_at": KnowledgeDocument.created_at,
    "updated_at": KnowledgeDocument.updated_at,
    "title": KnowledgeDocument.title,
}


class FileIntegrityError(AppError):
    status_code = 500
    code = "file_integrity_error"
    message = "The stored file failed its integrity check and was not returned."


def _require(actor: AuthenticatedUser, permission: Permissions) -> None:
    if not actor.has_permission(permission):
        raise PermissionDeniedError()


async def _commit(session: AsyncSession, conflict_message: str) -> None:
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(conflict_message) from None


# --- Mapping ------------------------------------------------------------------------------------


def to_detail(document: KnowledgeDocument) -> DocumentDetail:
    return DocumentDetail(
        id=document.id,
        source_id=document.source_id,
        title=document.title,
        document_type=document.document_type,
        status=document.status,
        sensitivity_level=document.sensitivity_level,
        current_version_id=document.current_version_id,
        external_id=document.external_id,
        canonical_url=document.canonical_url,
        updated_at=document.updated_at,
        parent_document_id=document.parent_document_id,
        language=document.language,
        published_at=document.published_at,
        archived_at=document.archived_at,
        owner_user_id=document.owner_user_id,
        created_by_id=document.created_by_id,
        updated_by_id=document.updated_by_id,
        metadata=document.metadata_,
        created_at=document.created_at,
    )


def to_version(version: KnowledgeDocumentVersion) -> VersionResponse:
    meta = version.metadata_ or {}
    return VersionResponse(
        id=version.id,
        document_id=version.document_id,
        version_number=version.version_number,
        status=version.status,
        approval_status=version.approval_status,
        content_hash=version.content_hash,
        has_file=version.storage_key is not None,
        mime_type=version.mime_type,
        file_size_bytes=version.file_size_bytes,
        original_filename=version.original_filename,
        change_summary=version.change_summary,
        scan_status=str(meta.get("scan_status", SCAN_NOT_SCANNED)),
        warnings=[str(w) for w in meta.get("warnings", [])],
        created_by_id=version.created_by_id,
        created_at=version.created_at,
        approved_at=version.approved_at,
        approved_by_id=version.approved_by_id,
        activated_at=version.activated_at,
        superseded_at=version.superseded_at,
        archived_at=version.archived_at,
    )


def _audit_value(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


# --- Lookups and rules --------------------------------------------------------------------------


async def _get_document(
    session: AsyncSession, document_id: uuid.UUID, *, lock: bool = False
) -> KnowledgeDocument:
    statement = select(KnowledgeDocument).where(KnowledgeDocument.id == document_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    document = (await session.execute(statement)).scalar_one_or_none()
    if document is None:
        raise NotFoundError("Knowledge document not found.")
    return document


async def _get_version(
    session: AsyncSession, document_id: uuid.UUID, version_id: uuid.UUID
) -> KnowledgeDocumentVersion:
    version = await session.get(KnowledgeDocumentVersion, version_id)
    if version is None or version.document_id != document_id:  # never leak versions of other documents
        raise NotFoundError("Document version not found.")
    return version


def _ensure_source_eligible(source: KnowledgeSource) -> None:
    if source.status not in ELIGIBLE_SOURCE_STATUSES:
        raise ConflictError("Documents cannot be added to a rejected or archived source.")


async def _ensure_unique_canonical_url(
    session: AsyncSession, url: str, *, exclude_id: uuid.UUID | None = None
) -> None:
    statement = select(KnowledgeDocument.id).where(KnowledgeDocument.canonical_url == url)
    if exclude_id is not None:
        statement = statement.where(KnowledgeDocument.id != exclude_id)
    if await session.scalar(statement) is not None:
        raise ConflictError("A document with this canonical URL is already registered.")


async def _ensure_unique_external_id(
    session: AsyncSession, source_id: uuid.UUID, external_id: str, *, exclude_id: uuid.UUID | None = None
) -> None:
    statement = select(KnowledgeDocument.id).where(
        KnowledgeDocument.source_id == source_id, KnowledgeDocument.external_id == external_id
    )
    if exclude_id is not None:
        statement = statement.where(KnowledgeDocument.id != exclude_id)
    if await session.scalar(statement) is not None:
        raise ConflictError("This source already has a document with that external id.")


# --- Register, list, read -----------------------------------------------------------------------


async def register_document(
    session: AsyncSession, actor: AuthenticatedUser, data: DocumentCreate, client: ClientInfo | None = None
) -> KnowledgeDocument:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    source = await session.get(KnowledgeSource, data.source_id)
    if source is None:
        raise InvalidInputError("source_id", "Knowledge source does not exist.")
    _ensure_source_eligible(source)
    canonical_url = (
        check_url(data.canonical_url, field_name="canonical_url").url if data.canonical_url else None
    )
    if canonical_url is not None:
        await _ensure_unique_canonical_url(session, canonical_url)
    if data.external_id is not None:
        await _ensure_unique_external_id(session, source.id, data.external_id)
    if data.parent_document_id is not None:
        parent = await session.get(KnowledgeDocument, data.parent_document_id)
        if parent is None or parent.source_id != source.id or parent.status == DocumentStatus.ARCHIVED:
            raise InvalidInputError(
                "parent_document_id", "Parent must be an existing, non-archived document of the same source."
            )
    if data.owner_user_id is not None:
        await _ensure_owner(session, data.owner_user_id)

    document = KnowledgeDocument(
        id=uuid.uuid4(),
        source_id=source.id,
        title=data.title,
        document_type=data.document_type.value,
        external_id=data.external_id,
        canonical_url=canonical_url,
        language=data.language,
        status=DocumentStatus.DISCOVERED.value,  # never approved or active on registration
        sensitivity_level=data.sensitivity_level.value,
        published_at=data.published_at,
        parent_document_id=data.parent_document_id,
        owner_user_id=data.owner_user_id,
        created_by_id=actor.id,
        updated_by_id=actor.id,
        metadata_=data.metadata,
    )
    session.add(document)
    record_knowledge_event(
        session,
        "document.registered",
        AuditEntity.DOCUMENT,
        document.id,
        actor_id=actor.id,
        client=client,
        new_values={
            "source_id": source.id,
            "title": document.title,
            "document_type": document.document_type,
            "sensitivity_level": document.sensitivity_level,
            "external_id": document.external_id,
            "canonical_url": document.canonical_url,
            "status": document.status,
        },
    )
    await _commit(session, "A document with this canonical URL or external id already exists.")
    return document


async def list_documents(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    source_id: uuid.UUID | None = None,
    document_type: str | None = None,
    status_filter: str | None = None,
    sensitivity_level: str | None = None,
    sort: str = "created_at",
    order: str = "desc",
) -> DocumentPage:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    filters = []
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(KnowledgeDocument.title.ilike(f"%{escaped}%", escape="\\"))
    for column, value in (
        (KnowledgeDocument.source_id, source_id),
        (KnowledgeDocument.document_type, document_type),
        (KnowledgeDocument.status, status_filter),
        (KnowledgeDocument.sensitivity_level, sensitivity_level),
    ):
        if value is not None:
            filters.append(column == value)
    column = _SORT_COLUMNS[sort]
    total = (
        await session.execute(select(func.count()).select_from(KnowledgeDocument).where(*filters))
    ).scalar_one()
    rows = (
        await session.execute(
            select(KnowledgeDocument)
            .where(*filters)
            .order_by(column.asc() if order == "asc" else column.desc(), KnowledgeDocument.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    items = [DocumentSummary.model_validate(to_detail(d).model_dump()) for d in rows]
    return DocumentPage(items=items, total=total, page=page, page_size=page_size)


async def get_document(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID
) -> KnowledgeDocument:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    return await _get_document(session, document_id)


# --- Update and archive -------------------------------------------------------------------------


async def update_document(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    data: DocumentUpdate,
    *,
    if_match: str | None = None,
    client: ClientInfo | None = None,
) -> KnowledgeDocument:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    document = await _get_document(session, document_id, lock=True)
    _check_if_match(document, if_match)  # type: ignore[arg-type]  # same id/updated_at contract
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("An archived document cannot be changed.")

    wanted: dict[str, Any] = {}
    for name in data.model_fields_set:
        value = getattr(data, name)
        if value is None and name in _NOT_NULL_FIELDS:
            raise InvalidInputError(name, "This field cannot be null.")
        wanted[name] = value.value if hasattr(value, "value") else value

    if wanted.get("canonical_url") is not None:
        wanted["canonical_url"] = check_url(wanted["canonical_url"], field_name="canonical_url").url
        if wanted["canonical_url"] != document.canonical_url:
            await _ensure_unique_canonical_url(session, wanted["canonical_url"], exclude_id=document.id)
    if wanted.get("external_id") is not None and wanted["external_id"] != document.external_id:
        await _ensure_unique_external_id(
            session, document.source_id, wanted["external_id"], exclude_id=document.id
        )
    if wanted.get("owner_user_id") is not None and wanted["owner_user_id"] != document.owner_user_id:
        await _ensure_owner(session, wanted["owner_user_id"])
    new_sensitivity = wanted.get("sensitivity_level")
    if (
        new_sensitivity is not None
        and SENSITIVITY_RANK[new_sensitivity] < SENSITIVITY_RANK[document.sensitivity_level]
        and not actor.has_permission(Permissions.KNOWLEDGE_APPROVE)
    ):
        # Lowering sensitivity can widen exposure of already approved content: approver only.
        raise PermissionDeniedError(
            "Lowering a document's sensitivity requires the knowledge.approve permission."
        )

    attribute = {"metadata": "metadata_"}
    old: dict[str, Any] = {}
    new: dict[str, Any] = {}
    for name, value in wanted.items():
        current = getattr(document, attribute.get(name, name))
        if value != current:
            old[name], new[name] = _audit_value(current), _audit_value(value)
            setattr(document, attribute.get(name, name), value)
    if not new:
        return document
    document.updated_by_id = actor.id
    record_knowledge_event(
        session,
        "document.updated",
        AuditEntity.DOCUMENT,
        document.id,
        actor_id=actor.id,
        client=client,
        old_values=old,
        new_values=new,
    )
    await _commit(session, "A document with this canonical URL or external id already exists.")
    return document


async def archive_document(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID, client: ClientInfo | None = None
) -> KnowledgeDocument:
    """Stage 3.1 ``archive_document``: withdraws the document; versions and history are kept."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    await _get_document(session, document_id)  # 404 with this module's message
    document = await service.archive_document(session, actor, document_id, client=client)
    await session.commit()
    return document


# --- Upload -------------------------------------------------------------------------------------


async def _check_upload_target(session: AsyncSession, document: KnowledgeDocument) -> None:
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("Files cannot be uploaded to an archived document.")
    source = await session.get(KnowledgeSource, document.source_id)
    assert source is not None  # FK
    _ensure_source_eligible(source)
    if source.ingestion_method in NO_UPLOAD_METHODS:
        raise ConflictError("This source records references only; files cannot be uploaded to it.")


async def prepare_upload(session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID) -> None:
    """Checks before any byte is read. Ends the transaction so no connection is held while streaming."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    document = await _get_document(session, document_id)
    await _check_upload_target(session, document)
    await session.commit()


async def record_upload_rejected(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    reason: str,
    client: ClientInfo | None = None,
    *,
    size: int | None = None,
) -> None:
    """Audit a refused upload attempt: a reason code only, never the file name or content."""
    await session.rollback()
    record_knowledge_event(
        session,
        "document.upload_rejected",
        AuditEntity.DOCUMENT,
        document_id,
        actor_id=actor.id,
        client=client,
        new_values={"reason": reason, **({"size": size} if size is not None else {})},
    )
    await session.commit()


async def store_upload(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    received: ReceivedFile,
    storage: FileStorage,
    *,
    change_summary: str = "",
    client: ClientInfo | None = None,
) -> UploadResponse:
    """Store a validated file and record it as a new version (status ``registered``).

    The object is written first and the version row committed second. If the database step
    fails, the object is deleted again, so no row points at a missing file and no unreferenced
    file is left behind (barring a crash between the two steps; see the Stage 3.3 doc).
    """
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    duplicate = await session.scalar(
        select(KnowledgeDocumentVersion.version_number).where(
            KnowledgeDocumentVersion.document_id == document_id,
            KnowledgeDocumentVersion.content_hash == received.sha256,
        )
    )
    await session.rollback()
    if duplicate is not None:
        raise ConflictError(f"This file is already version {duplicate} of the document.")

    key = generate_object_key(STORAGE_PREFIX, document_id, received.extension)
    await storage.put_object(key, received.path, content_type=received.mime_type)
    try:
        document = await _get_document(session, document_id)
        await _check_upload_target(session, document)  # state may have changed while streaming
        version = await service.register_version(
            session,
            actor,
            document_id,
            content_hash=received.sha256,
            stored_file=service.StoredFile(
                storage_provider=storage.provider,
                storage_key=key,
                mime_type=received.mime_type,
                file_size_bytes=received.size,
                original_filename=received.filename,
            ),
            change_summary=change_summary,
            client=client,
        )
        version.metadata_ = {
            "scan_status": SCAN_NOT_SCANNED,
            "detected_format": received.file_format.value,
            "warnings": received.warnings,
        }
        same_content = list(
            (
                await session.execute(
                    select(KnowledgeDocumentVersion.document_id)
                    .where(
                        KnowledgeDocumentVersion.content_hash == received.sha256,
                        KnowledgeDocumentVersion.document_id != document_id,
                    )
                    .distinct()
                    .limit(10)
                )
            ).scalars()
        )
        record_knowledge_event(
            session,
            "document.upload_accepted",
            AuditEntity.DOCUMENT,
            document_id,
            actor_id=actor.id,
            client=client,
            new_values={
                "version_id": version.id,
                "version_number": version.version_number,
                "content_hash": received.sha256,
                "mime_type": received.mime_type,
                "size": received.size,
                "original_filename": received.filename,
                "warnings": received.warnings,
                "same_content_documents": len(same_content),
            },
        )
        await _commit(session, "This file is already a version of the document.")
    except BaseException:
        await session.rollback()
        try:
            await storage.delete_object(key)
        except Exception:
            logger.exception("could not remove stored object after a failed upload")
        raise
    return UploadResponse(version=to_version(version), same_content_document_ids=same_content)


# --- Versions, download, review -----------------------------------------------------------------


async def list_versions(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID, *, page: int, page_size: int
) -> VersionPage:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    await _get_document(session, document_id)
    condition = KnowledgeDocumentVersion.document_id == document_id
    total = (
        await session.execute(select(func.count()).select_from(KnowledgeDocumentVersion).where(condition))
    ).scalar_one()
    rows = (
        await session.execute(
            select(KnowledgeDocumentVersion)
            .where(condition)
            .order_by(KnowledgeDocumentVersion.version_number.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    return VersionPage(items=[to_version(v) for v in rows], total=total, page=page, page_size=page_size)


async def get_version(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID, version_id: uuid.UUID
) -> KnowledgeDocumentVersion:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    return await _get_version(session, document_id, version_id)


async def open_version_content(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    storage: FileStorage,
    client: ClientInfo | None = None,
) -> tuple[KnowledgeDocumentVersion, AsyncIterator[bytes]]:
    """For human review and audit: verify size and SHA-256 first, then stream the stored bytes."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    version = await _get_version(session, document_id, version_id)
    if version.storage_key is None:
        raise NotFoundError("This version has no stored file.")
    info = await storage.get_metadata(version.storage_key)
    digest = hashlib.sha256()
    if info is not None and info.size == version.file_size_bytes:
        async for chunk in storage.get_object(version.storage_key):
            digest.update(chunk)
    if info is None or info.size != version.file_size_bytes or digest.hexdigest() != version.content_hash:
        record_knowledge_event(
            session,
            "version.integrity_failed",
            AuditEntity.VERSION,
            version.id,
            actor_id=actor.id,
            client=client,
            new_values={"missing": info is None},
        )
        await session.commit()
        if info is None:
            raise ObjectNotFoundError()
        raise FileIntegrityError()
    record_knowledge_event(
        session,
        "version.downloaded",
        AuditEntity.VERSION,
        version.id,
        actor_id=actor.id,
        client=client,
        new_values={"document_id": document_id, "status": version.status},
    )
    await session.commit()
    return version, storage.get_object(version.storage_key)


async def submit_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    comment: str = "",
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    document = await _get_document(session, document_id)
    await _get_version(session, document_id, version_id)
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("The document is archived.")
    version = await service.submit_for_approval(session, actor, version_id, comment=comment, client=client)
    await session.commit()
    return version


async def decide_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    decision: str,
    *,
    comment: str = "",
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    """Approve, reject or request changes via the Stage 3.1 ``decide_approval`` (append-only history).

    The decision is bound to the version id, and a version's content (hash, file) is immutable,
    so an approval always applies to exactly the bytes that were reviewed.
    """
    _require(actor, Permissions.KNOWLEDGE_APPROVE)
    document = await _get_document(session, document_id)
    await _get_version(session, document_id, version_id)
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("The document is archived.")
    version = await service.decide_approval(
        session, actor, version_id, ApprovalStatus(decision), comment=comment, client=client
    )
    await session.commit()
    return version


async def list_approvals(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID, version_id: uuid.UUID
) -> list[ApprovalEntry]:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    await _get_version(session, document_id, version_id)
    return [
        ApprovalEntry(
            id=a.id, status=a.status, actor_id=a.actor_id, comment=a.comment, created_at=a.created_at
        )
        for a in await service.approval_history(session, version_id)
    ]
