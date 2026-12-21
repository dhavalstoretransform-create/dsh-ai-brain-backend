"""Knowledge source registration (Stage 3.2): register, list, read, update, status, URL checks,
platform references.

Rules:
* Every function checks the caller's permission (the endpoints check too): ``knowledge.manage``
  for registry work, ``knowledge.approve`` for status changes.
* A new source is always ``pending_review``; nothing here approves or activates as a side effect.
* Editing a review-relevant field of an approved/active/paused source sends it back to
  ``pending_review`` (so agents stop using it until it is reviewed again).
* URLs are normalised and checked against SSRF rules on every write (``url_validation``).
* Each function is one transaction and writes a ``knowledge_audit_logs`` row.
"""

import hashlib
import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import status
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
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import (
    REVIEWED_SOURCE_STATUSES,
    SOURCE_TRANSITIONS,
    AuditEntity,
    SourceStatus,
    SourceType,
)
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeSource, KnowledgeSourceReference
from app.modules.knowledge.schemas import (
    ReferenceCreate,
    ReferencePage,
    ReferenceResponse,
    SourceCreate,
    SourceDetail,
    SourcePage,
    SourceStatusChange,
    SourceSummary,
    SourceUpdate,
    SourceValidationResponse,
    UrlCheck,
)
from app.modules.knowledge.url_validation import UrlValidator, check_url
from app.modules.users.models import User
from app.modules.users.permissions import Permissions

# Source types that are defined by a URL (documents and shows may exist without one).
URL_REQUIRED_TYPES = frozenset({SourceType.WEBSITE, SourceType.PODCAST_PLATFORM, SourceType.VIDEO_PLATFORM})
# Changing any of these on a reviewed source requires a new review.
REVIEW_FIELDS = frozenset(
    {"base_url", "trust_level", "ingestion_method", "sensitivity_level", "canonical_source_id"}
)
_NOT_NULL_FIELDS = frozenset(
    {"name", "description", "trust_level", "ingestion_method", "sensitivity_level", "metadata"}
)
_SORT_COLUMNS = {
    "created_at": KnowledgeSource.created_at,
    "updated_at": KnowledgeSource.updated_at,
    "name": KnowledgeSource.name,
}


class PreconditionFailedError(AppError):
    status_code = status.HTTP_412_PRECONDITION_FAILED
    code = "precondition_failed"
    message = "The source was changed by someone else. Reload it and try again."


class PreconditionRequiredError(AppError):
    status_code = status.HTTP_428_PRECONDITION_REQUIRED
    code = "precondition_required"
    message = "Send the ETag of the source version you reviewed in the If-Match header."


def _require(actor: AuthenticatedUser, permission: Permissions) -> None:
    if not actor.has_permission(permission):
        raise PermissionDeniedError()


def etag(source: KnowledgeSource) -> str:
    digest = hashlib.sha256(f"{source.id}:{source.updated_at.isoformat()}".encode()).hexdigest()[:32]
    return f'"{digest}"'


def _check_if_match(source: KnowledgeSource, if_match: str | None, *, required: bool = False) -> None:
    """Compare ``If-Match`` with the current ETag. Call only with the row locked (``FOR UPDATE``).

    ``required``: the header must name a specific version (missing or ``*`` → 428), so a
    decision is never applied to a version the caller did not see.
    """
    if if_match is None or not if_match.strip() or if_match.strip() == "*":
        if required:
            raise PreconditionRequiredError()
        return
    candidates = {tag.strip().removeprefix("W/") for tag in if_match.split(",")}
    if etag(source) not in candidates:
        raise PreconditionFailedError()


def to_detail(source: KnowledgeSource) -> SourceDetail:
    return SourceDetail(
        id=source.id,
        name=source.name,
        slug=source.slug,
        source_type=source.source_type,
        base_url=source.base_url,
        status=source.status,
        trust_level=source.trust_level,
        sensitivity_level=source.sensitivity_level,
        canonical_source_id=source.canonical_source_id,
        updated_at=source.updated_at,
        description=source.description,
        ingestion_method=source.ingestion_method,
        owner_user_id=source.owner_user_id,
        created_by_id=source.created_by_id,
        updated_by_id=source.updated_by_id,
        metadata=source.metadata_,
        created_at=source.created_at,
    )


def _to_summary(source: KnowledgeSource) -> SourceSummary:
    return SourceSummary.model_validate(to_detail(source).model_dump())


def _audit_value(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


async def _commit(session: AsyncSession, conflict_message: str) -> None:
    """Flush and commit; a unique violation raced in by a concurrent request becomes a clean 409."""
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(conflict_message) from None


async def _get(session: AsyncSession, source_id: uuid.UUID, *, lock: bool = False) -> KnowledgeSource:
    statement = select(KnowledgeSource).where(KnowledgeSource.id == source_id)
    if lock:
        # populate_existing: compare ETags against the locked row, never a stale identity-map copy.
        statement = statement.with_for_update().execution_options(populate_existing=True)
    source = (await session.execute(statement)).scalar_one_or_none()
    if source is None:
        raise NotFoundError("Knowledge source not found.")
    return source


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:90].strip("-")
    return slug if len(slug) >= 2 else "source"


async def _slug_taken(session: AsyncSession, slug: str) -> bool:
    return await session.scalar(select(KnowledgeSource.id).where(KnowledgeSource.slug == slug)) is not None


async def _available_slug(session: AsyncSession, name: str) -> str:
    base = _slugify(name)
    for candidate in [base, *(f"{base}-{n}" for n in range(2, 11))]:
        if not await _slug_taken(session, candidate):
            return candidate
    return f"{base}-{secrets.token_hex(3)}"


async def _ensure_url_unused(session: AsyncSession, url: str, *, exclude_id: uuid.UUID | None = None) -> None:
    statement = select(KnowledgeSource.id).where(KnowledgeSource.base_url == url)
    if exclude_id is not None:
        statement = statement.where(KnowledgeSource.id != exclude_id)
    if await session.scalar(statement) is not None:
        raise ConflictError("A knowledge source with this URL is already registered.")


async def _ensure_canonical(
    session: AsyncSession, canonical_id: uuid.UUID, self_id: uuid.UUID | None
) -> None:
    if canonical_id == self_id:
        raise InvalidInputError("canonical_source_id", "A source cannot be its own canonical source.")
    target = await session.get(KnowledgeSource, canonical_id)
    if target is None:
        raise InvalidInputError("canonical_source_id", "Canonical source does not exist.")
    if target.canonical_source_id is not None:
        raise InvalidInputError("canonical_source_id", "The canonical source must itself be canonical.")
    if target.status in {SourceStatus.REJECTED, SourceStatus.ARCHIVED}:
        raise InvalidInputError("canonical_source_id", "The canonical source is rejected or archived.")
    if self_id is not None:
        dependent = await session.scalar(
            select(KnowledgeSource.id).where(KnowledgeSource.canonical_source_id == self_id).limit(1)
        )
        if dependent is not None:
            raise InvalidInputError(
                "canonical_source_id", "Other sources point at this source; it must stay canonical."
            )


async def _ensure_owner(session: AsyncSession, owner_id: uuid.UUID) -> None:
    user = await session.get(User, owner_id)
    if user is None or not user.is_active:
        raise InvalidInputError("owner_user_id", "Owner must be an existing, active user.")


def _ensure_url_for_type(source_type: str, base_url: str | None) -> None:
    if base_url is None and source_type in URL_REQUIRED_TYPES:
        raise InvalidInputError("base_url", f"A URL is required for source type '{source_type}'.")


# --- Register, list, read -----------------------------------------------------------------------


async def register_source(
    session: AsyncSession, actor: AuthenticatedUser, data: SourceCreate, client: ClientInfo | None = None
) -> KnowledgeSource:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    base_url = check_url(data.base_url, field_name="base_url").url if data.base_url else None
    _ensure_url_for_type(data.source_type, base_url)
    if base_url is not None:
        await _ensure_url_unused(session, base_url)
    if data.canonical_source_id is not None:
        await _ensure_canonical(session, data.canonical_source_id, None)
    if data.owner_user_id is not None:
        await _ensure_owner(session, data.owner_user_id)
    if data.slug is not None:
        if await _slug_taken(session, data.slug):
            raise ConflictError("A knowledge source with this slug already exists.")
        slug = data.slug
    else:
        slug = await _available_slug(session, data.name)

    source = KnowledgeSource(
        id=uuid.uuid4(),  # known before the single flush in _commit
        name=data.name,
        slug=slug,
        source_type=data.source_type.value,
        description=data.description,
        base_url=base_url,
        trust_level=data.trust_level.value,
        ingestion_method=data.ingestion_method.value,
        status=SourceStatus.PENDING_REVIEW.value,  # never approved or active on registration
        sensitivity_level=data.sensitivity_level.value,
        canonical_source_id=data.canonical_source_id,
        owner_user_id=data.owner_user_id,
        created_by_id=actor.id,
        updated_by_id=actor.id,
        metadata_=data.metadata,
    )
    session.add(source)
    record_knowledge_event(
        session,
        "source.registered",
        AuditEntity.SOURCE,
        source.id,
        actor_id=actor.id,
        client=client,
        new_values={
            "name": source.name,
            "slug": source.slug,
            "source_type": source.source_type,
            "base_url": source.base_url,
            "trust_level": source.trust_level,
            "ingestion_method": source.ingestion_method,
            "sensitivity_level": source.sensitivity_level,
            "status": source.status,
        },
    )
    await _commit(session, "A knowledge source with this URL or slug already exists.")
    return source


async def list_sources(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    source_type: str | None = None,
    status_filter: str | None = None,
    sensitivity_level: str | None = None,
    trust_level: str | None = None,
    sort: str = "created_at",
    order: str = "desc",
) -> SourcePage:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    filters = []
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(KnowledgeSource.name.ilike(f"%{escaped}%", escape="\\"))
    for column, value in (
        (KnowledgeSource.source_type, source_type),
        (KnowledgeSource.status, status_filter),
        (KnowledgeSource.sensitivity_level, sensitivity_level),
        (KnowledgeSource.trust_level, trust_level),
    ):
        if value is not None:
            filters.append(column == value)
    column = _SORT_COLUMNS[sort]
    total = (
        await session.execute(select(func.count()).select_from(KnowledgeSource).where(*filters))
    ).scalar_one()
    rows = (
        await session.execute(
            select(KnowledgeSource)
            .where(*filters)
            .order_by(
                column.asc() if order == "asc" else column.desc(), KnowledgeSource.id
            )  # id: stable ties
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    return SourcePage(items=[_to_summary(s) for s in rows], total=total, page=page, page_size=page_size)


async def get_source(
    session: AsyncSession, actor: AuthenticatedUser, source_id: uuid.UUID
) -> KnowledgeSource:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    return await _get(session, source_id)


# --- Update and status --------------------------------------------------------------------------


async def update_source(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    data: SourceUpdate,
    *,
    if_match: str | None = None,
    client: ClientInfo | None = None,
) -> KnowledgeSource:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    source = await _get(session, source_id, lock=True)
    _check_if_match(source, if_match)
    if source.status == SourceStatus.ARCHIVED:
        raise ConflictError("An archived source cannot be changed.")

    wanted: dict[str, Any] = {}
    for name in data.model_fields_set:
        value = getattr(data, name)
        if value is None and name in _NOT_NULL_FIELDS:
            raise InvalidInputError(name, "This field cannot be null.")
        wanted[name] = value.value if hasattr(value, "value") else value

    if "base_url" in wanted:
        url = wanted["base_url"]
        wanted["base_url"] = check_url(url, field_name="base_url").url if url is not None else None
        _ensure_url_for_type(source.source_type, wanted["base_url"])
        if wanted["base_url"] is not None and wanted["base_url"] != source.base_url:
            await _ensure_url_unused(session, wanted["base_url"], exclude_id=source.id)
    if (
        wanted.get("canonical_source_id") is not None
        and wanted["canonical_source_id"] != source.canonical_source_id
    ):
        await _ensure_canonical(session, wanted["canonical_source_id"], source.id)
    if wanted.get("owner_user_id") is not None and wanted["owner_user_id"] != source.owner_user_id:
        await _ensure_owner(session, wanted["owner_user_id"])

    attribute = {"metadata": "metadata_"}
    old: dict[str, Any] = {}
    new: dict[str, Any] = {}
    for name, value in wanted.items():
        current = getattr(source, attribute.get(name, name))
        if value != current:
            old[name], new[name] = _audit_value(current), _audit_value(value)
            setattr(source, attribute.get(name, name), value)
    if not new:
        return source  # nothing changed: no audit row, no new ETag

    if source.status in REVIEWED_SOURCE_STATUSES and REVIEW_FIELDS & new.keys():
        old["status"], new["status"] = source.status, SourceStatus.PENDING_REVIEW.value
        source.status = SourceStatus.PENDING_REVIEW.value
    source.updated_by_id = actor.id
    record_knowledge_event(
        session,
        "source.updated",
        AuditEntity.SOURCE,
        source.id,
        actor_id=actor.id,
        client=client,
        old_values=old,
        new_values=new,
    )
    await _commit(session, "A knowledge source with this URL already exists.")
    return source


async def change_source_status(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    data: SourceStatusChange,
    *,
    if_match: str | None = None,
    client: ClientInfo | None = None,
) -> KnowledgeSource:
    """Lifecycle changes (approve, reject, activate, pause, archive): ``knowledge.approve`` only.

    ``If-Match`` is mandatory: the row is locked, its ETag compared and the status written in one
    transaction, so a decision only ever applies to the exact version the approver reviewed.
    """
    _require(actor, Permissions.KNOWLEDGE_APPROVE)
    source = await _get(session, source_id, lock=True)
    _check_if_match(source, if_match, required=True)
    target = SourceStatus(data.status)
    if target not in SOURCE_TRANSITIONS[SourceStatus(source.status)]:
        raise ConflictError(f"A source cannot move from '{source.status}' to '{target.value}'.")
    if target is SourceStatus.REJECTED and not data.reason:
        raise InvalidInputError("reason", "A reason is required when rejecting a source.")
    previous = source.status
    source.status = target.value
    source.updated_by_id = actor.id
    record_knowledge_event(
        session,
        "source.status_changed",
        AuditEntity.SOURCE,
        source.id,
        actor_id=actor.id,
        client=client,
        old_values={"status": previous},
        new_values={"status": target.value, "reason": data.reason},
    )
    await session.commit()
    return source


async def validate_source_url(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    validator: UrlValidator,
    client: ClientInfo | None = None,
) -> SourceValidationResponse:
    """Structure + DNS checks of the source URL. No HTTP request is made."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    source = await _get(session, source_id)
    checked_at = datetime.now(UTC)
    if source.base_url is None:
        response = SourceValidationResponse(
            source_id=source.id,
            url=None,
            normalized_url=None,
            valid=False,
            checks=[UrlCheck(check="presence", passed=False, message="The source has no URL.")],
            resolved_addresses=[],
            fetch_performed=False,
            checked_at=checked_at,
        )
    else:
        result = await validator.validate(source.base_url)
        response = SourceValidationResponse(
            source_id=source.id,
            url=source.base_url,
            normalized_url=result.normalized_url,
            valid=result.valid,
            checks=[UrlCheck.model_validate(c) for c in result.checks],
            resolved_addresses=result.resolved_addresses,
            fetch_performed=False,
            checked_at=checked_at,
        )
    record_knowledge_event(
        session,
        "source.url_validated",
        AuditEntity.SOURCE,
        source.id,
        actor_id=actor.id,
        client=client,
        new_values={
            "valid": response.valid,
            "failed_checks": [c.check for c in response.checks if not c.passed],
        },
    )
    await session.commit()
    return response


# --- References ---------------------------------------------------------------------------------


def _to_reference(reference: KnowledgeSourceReference) -> ReferenceResponse:
    return ReferenceResponse(
        id=reference.id,
        source_id=reference.source_id,
        document_id=reference.document_id,
        reference_url=reference.reference_url,
        platform=reference.platform,
        reference_type=reference.reference_type,
        external_id=reference.external_id,
        is_canonical=reference.is_canonical,
        verification_status=reference.verification_status,
        created_at=reference.created_at,
    )


async def register_reference(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    data: ReferenceCreate,
    client: ClientInfo | None = None,
) -> ReferenceResponse:
    """Record where a source or an existing document is published. Never creates documents."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    source = await _get(session, source_id)
    if source.status == SourceStatus.ARCHIVED:
        raise ConflictError("An archived source cannot get new references.")
    url = check_url(data.reference_url, field_name="reference_url").url
    if await session.scalar(
        select(KnowledgeSourceReference.id).where(KnowledgeSourceReference.reference_url == url)
    ):
        raise ConflictError("This URL is already registered as a reference.")
    if data.external_id is not None and await session.scalar(
        select(KnowledgeSourceReference.id).where(
            KnowledgeSourceReference.source_id == source.id,
            KnowledgeSourceReference.external_id == data.external_id,
        )
    ):
        raise ConflictError("This source already has a reference with that external id.")
    if data.is_canonical and data.document_id is None:
        raise InvalidInputError("is_canonical", "Only a reference to a document can be canonical.")
    if data.document_id is not None:
        document = await session.get(KnowledgeDocument, data.document_id)
        if document is None:
            raise InvalidInputError("document_id", "Document does not exist.")
        # The document must belong to this source or to the canonical source it distributes.
        if document.source_id not in {source.id, source.canonical_source_id}:
            raise InvalidInputError("document_id", "The document belongs to an unrelated source.")
        if data.is_canonical and await session.scalar(
            select(KnowledgeSourceReference.id).where(
                KnowledgeSourceReference.document_id == document.id, KnowledgeSourceReference.is_canonical
            )
        ):
            raise ConflictError("This document already has a canonical reference.")
    reference = KnowledgeSourceReference(
        id=uuid.uuid4(),
        source_id=source.id,
        document_id=data.document_id,
        reference_url=url,
        platform=data.platform.value,
        reference_type=data.reference_type.value,
        external_id=data.external_id,
        is_canonical=data.is_canonical,
        created_by_id=actor.id,
        metadata_=data.metadata,
    )
    session.add(reference)
    record_knowledge_event(
        session,
        "reference.registered",
        AuditEntity.REFERENCE,
        reference.id,
        actor_id=actor.id,
        client=client,
        new_values={
            "source_id": source.id,
            "document_id": data.document_id,
            "reference_url": url,
            "platform": reference.platform,
            "is_canonical": reference.is_canonical,
        },
    )
    await _commit(session, "This reference conflicts with an existing one.")
    return _to_reference(reference)


async def list_references(
    session: AsyncSession, actor: AuthenticatedUser, source_id: uuid.UUID, *, page: int, page_size: int
) -> ReferencePage:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    await _get(session, source_id)
    condition = KnowledgeSourceReference.source_id == source_id
    total = (
        await session.execute(select(func.count()).select_from(KnowledgeSourceReference).where(condition))
    ).scalar_one()
    rows = (
        await session.execute(
            select(KnowledgeSourceReference)
            .where(condition)
            .order_by(KnowledgeSourceReference.created_at, KnowledgeSourceReference.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    return ReferencePage(items=[_to_reference(r) for r in rows], total=total, page=page, page_size=page_size)
