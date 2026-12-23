"""KMS content workflow: register versions, approve or reject them, activate, archive.

Every function takes the authenticated caller and checks permission codes itself, so a
future router cannot expose an operation without the check. Transaction boundaries stay
with the caller (``async with transaction(session): ...``), as in the rest of the app.

Permissions (Stage 2 RBAC, plus ``knowledge.approve`` from migration 0004):

* ``knowledge.manage``  register documents/versions, submit for approval, queue ingestion, archive
* ``knowledge.approve`` approve / reject / request changes, activate a version
* ``agents.manage``     change agent access rules

The database enforces the invariants that must never break (approved before ingestion,
one active version per document, immutable versions, append-only approval history); this
layer adds permissions, allowed status transitions and audit records.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge.agent_policy import ActivationRefusedError, activation_problems
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import (
    VERSION_TRANSITIONS,
    AccessLevel,
    ApprovalStatus,
    AuditEntity,
    DocumentStatus,
    VersionStatus,
)
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeApproval,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
)
from app.modules.users.permissions import Permissions

# File types accepted for stored versions. Executables, archives and scripts are refused.
ALLOWED_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/html",
        "text/vtt",
        "application/x-subrip",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "audio/mpeg",
        "audio/mp4",
        "video/mp4",
    }
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_STORAGE_PROVIDER = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _require(actor: AuthenticatedUser, permission: Permissions) -> None:
    if not actor.has_permission(permission):
        raise PermissionDeniedError()


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class StoredFile:
    """Metadata of a file already saved through ``FileStorage`` (no file I/O happens here)."""

    storage_provider: str
    storage_key: str
    mime_type: str
    file_size_bytes: int
    original_filename: str | None = None


def validate_stored_file(file: StoredFile) -> None:
    """Reject unsafe storage references and file types before they reach the database."""
    if not _STORAGE_PROVIDER.match(file.storage_provider):
        raise InvalidInputError("storage_provider", "Invalid storage provider.")
    key = file.storage_key
    if (
        not key
        or len(key) > 1024
        or key.startswith("/")
        or "\\" in key
        or _SCHEME.match(key)
        or ".." in key.split("/")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in key)
    ):
        raise InvalidInputError("storage_key", "Storage key must be a relative path without '..'.")
    if file.mime_type not in ALLOWED_MIME_TYPES:
        raise InvalidInputError("mime_type", "File type is not allowed.")
    if file.file_size_bytes < 0:
        raise InvalidInputError("file_size_bytes", "File size cannot be negative.")
    if file.original_filename is not None and (
        len(file.original_filename) > 255 or "/" in file.original_filename or "\\" in file.original_filename
    ):
        raise InvalidInputError("original_filename", "Invalid file name.")


async def _locked_version(session: AsyncSession, version_id: uuid.UUID) -> KnowledgeDocumentVersion:
    statement = select(KnowledgeDocumentVersion).where(KnowledgeDocumentVersion.id == version_id)
    version = (await session.execute(statement.with_for_update())).scalar_one_or_none()
    if version is None:
        raise NotFoundError()
    return version


async def _locked_document(session: AsyncSession, document_id: uuid.UUID) -> KnowledgeDocument:
    document = (
        await session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.id == document_id).with_for_update()
        )
    ).scalar_one_or_none()
    if document is None:
        raise NotFoundError()
    return document


def _ensure_transition(version: KnowledgeDocumentVersion, target: VersionStatus) -> None:
    if target not in VERSION_TRANSITIONS[VersionStatus(version.status)]:
        raise ConflictError(f"A version cannot move from '{version.status}' to '{target.value}'.")


def _status_change(
    session: AsyncSession,
    version: KnowledgeDocumentVersion,
    target: VersionStatus,
    actor_id: uuid.UUID | None,
    client: ClientInfo | None,
    **extra: object,
) -> None:
    old = {"status": version.status, "approval_status": version.approval_status}
    version.status = target.value
    for name, value in extra.items():
        setattr(version, name, value)
    record_knowledge_event(
        session,
        f"version.{target.value}",
        AuditEntity.VERSION,
        version.id,
        actor_id=actor_id,
        client=client,
        old_values=old,
        new_values={"status": version.status, "approval_status": version.approval_status},
    )


# --- Versions -----------------------------------------------------------------------------------


async def register_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    *,
    content_hash: str,
    stored_file: StoredFile | None = None,
    source_url: str | None = None,
    change_summary: str = "",
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    """Record a new immutable version (status ``registered``, approval ``pending``)."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    if not _SHA256.match(content_hash):
        raise InvalidInputError("content_hash", "Must be a lowercase SHA-256 hex digest.")
    if stored_file is not None:
        validate_stored_file(stored_file)
    document = await _locked_document(session, document_id)  # serialises version numbering
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("The document is archived.")
    duplicate = await session.scalar(
        select(KnowledgeDocumentVersion.id).where(
            KnowledgeDocumentVersion.document_id == document_id,
            KnowledgeDocumentVersion.content_hash == content_hash,
        )
    )
    if duplicate is not None:
        raise ConflictError("This content is already registered as a version of the document.")
    number = (
        await session.scalar(
            select(func.coalesce(func.max(KnowledgeDocumentVersion.version_number), 0)).where(
                KnowledgeDocumentVersion.document_id == document_id
            )
        )
    ) + 1
    version = KnowledgeDocumentVersion(
        document_id=document_id,
        version_number=number,
        content_hash=content_hash,
        source_url=source_url,
        change_summary=change_summary,
        created_by_id=actor.id,
        **(
            {
                "storage_provider": stored_file.storage_provider,
                "storage_key": stored_file.storage_key,
                "mime_type": stored_file.mime_type,
                "file_size_bytes": stored_file.file_size_bytes,
                "original_filename": stored_file.original_filename,
            }
            if stored_file
            else {}
        ),
    )
    session.add(version)
    if document.status == DocumentStatus.DISCOVERED:
        document.status = DocumentStatus.REGISTERED.value
    await session.flush()
    record_knowledge_event(
        session,
        "version.registered",
        AuditEntity.VERSION,
        version.id,
        actor_id=actor.id,
        client=client,
        new_values={"document_id": document_id, "version_number": number, "content_hash": content_hash},
    )
    return version


# --- Approval -----------------------------------------------------------------------------------


async def submit_for_approval(
    session: AsyncSession,
    actor: AuthenticatedUser,
    version_id: uuid.UUID,
    *,
    comment: str = "",
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    version = await _locked_version(session, version_id)
    _ensure_transition(version, VersionStatus.PENDING_APPROVAL)
    _status_change(
        session,
        version,
        VersionStatus.PENDING_APPROVAL,
        actor.id,
        client,
        approval_status=ApprovalStatus.PENDING.value,
    )
    session.add(
        KnowledgeApproval(
            document_id=version.document_id,
            version_id=version.id,
            status=ApprovalStatus.PENDING.value,
            actor_id=actor.id,
            comment=comment,
        )
    )
    await session.flush()
    return version


_DECISION_TARGET = {
    ApprovalStatus.APPROVED: VersionStatus.APPROVED,
    ApprovalStatus.REJECTED: VersionStatus.REJECTED,
    ApprovalStatus.CHANGES_REQUESTED: VersionStatus.REGISTERED,  # may be resubmitted
}


async def decide_approval(
    session: AsyncSession,
    actor: AuthenticatedUser,
    version_id: uuid.UUID,
    decision: ApprovalStatus,
    *,
    comment: str = "",
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    """Approve, reject or request changes for a version that is pending approval."""
    _require(actor, Permissions.KNOWLEDGE_APPROVE)
    if decision not in _DECISION_TARGET:
        raise InvalidInputError("decision", "Decision must be approved, rejected or changes_requested.")
    if decision is not ApprovalStatus.APPROVED and not comment.strip():
        raise InvalidInputError("comment", "A reason is required when rejecting or requesting changes.")
    version = await _locked_version(session, version_id)
    if version.status != VersionStatus.PENDING_APPROVAL:
        raise ConflictError("Only a version pending approval can be decided.")
    extra: dict[str, object] = {"approval_status": decision.value}
    if decision is ApprovalStatus.APPROVED:
        extra |= {"approved_at": _now(), "approved_by_id": actor.id}
    _status_change(session, version, _DECISION_TARGET[decision], actor.id, client, **extra)
    session.add(
        KnowledgeApproval(
            document_id=version.document_id,
            version_id=version.id,
            status=decision.value,
            actor_id=actor.id,
            comment=comment,
        )
    )
    await session.flush()
    return version


async def approval_history(session: AsyncSession, version_id: uuid.UUID) -> list[KnowledgeApproval]:
    rows = await session.execute(
        select(KnowledgeApproval)
        .where(KnowledgeApproval.version_id == version_id)
        .order_by(KnowledgeApproval.created_at, KnowledgeApproval.id)
    )
    return list(rows.scalars())


# --- Pipeline status, activation, archiving -----------------------------------------------------

# Statuses the ingestion pipeline (or a knowledge manager) may set; activation is separate.
_PIPELINE_STATUSES = frozenset(
    {VersionStatus.INGESTION_PENDING, VersionStatus.PROCESSING, VersionStatus.INDEXED, VersionStatus.FAILED}
)


async def set_pipeline_status(
    session: AsyncSession,
    actor: AuthenticatedUser | None,
    version_id: uuid.UUID,
    target: VersionStatus,
    *,
    failure_reason: str | None = None,
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    """Move a version through ingestion. ``actor=None`` means the trusted ingestion worker."""
    if actor is not None:
        _require(actor, Permissions.KNOWLEDGE_MANAGE)
    if target not in _PIPELINE_STATUSES:
        raise InvalidInputError("status", "Not an ingestion status.")
    if target is VersionStatus.FAILED and not failure_reason:
        raise InvalidInputError("failure_reason", "A failure reason is required.")
    version = await _locked_version(session, version_id)
    _ensure_transition(version, target)
    extra = {"failure_reason": failure_reason[:2000]} if failure_reason else {}
    _status_change(session, version, target, actor.id if actor else None, client, **extra)
    await session.flush()
    return version


async def activate_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    version_id: uuid.UUID,
    *,
    client: ClientInfo | None = None,
) -> KnowledgeDocumentVersion:
    """Make an indexed, approved version the document's active version; supersede the previous one."""
    _require(actor, Permissions.KNOWLEDGE_APPROVE)
    version = await _locked_version(session, version_id)
    document = await _locked_document(session, version.document_id)
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("The document is archived.")
    _ensure_transition(version, VersionStatus.ACTIVE)
    if version.approval_status != ApprovalStatus.APPROVED:  # also a database CHECK
        raise ConflictError("Only an approved version can be activated.")
    now = _now()
    previous = (
        await session.execute(
            select(KnowledgeDocumentVersion)
            .where(
                KnowledgeDocumentVersion.document_id == document.id,
                KnowledgeDocumentVersion.status == VersionStatus.ACTIVE,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if previous is not None:
        _status_change(session, previous, VersionStatus.SUPERSEDED, actor.id, client, superseded_at=now)
        await session.flush()  # free the "one active version" slot first
    _status_change(session, version, VersionStatus.ACTIVE, actor.id, client, activated_at=now)
    old_document = {"status": document.status, "current_version_id": document.current_version_id}
    document.current_version_id = version.id
    document.status = DocumentStatus.ACTIVE.value
    document.updated_by_id = actor.id
    record_knowledge_event(
        session,
        "document.activated",
        AuditEntity.DOCUMENT,
        document.id,
        actor_id=actor.id,
        client=client,
        old_values=old_document,
        new_values={"status": document.status, "current_version_id": version.id},
    )
    await session.flush()
    return version


async def archive_document(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    *,
    client: ClientInfo | None = None,
) -> KnowledgeDocument:
    """Withdraw a document from all agents. Versions and history are kept."""
    _require(actor, Permissions.KNOWLEDGE_MANAGE)
    document = await _locked_document(session, document_id)
    if document.status == DocumentStatus.ARCHIVED:
        return document
    old = {"status": document.status}
    document.status = DocumentStatus.ARCHIVED.value
    document.archived_at = _now()
    document.updated_by_id = actor.id
    record_knowledge_event(
        session,
        "document.archived",
        AuditEntity.DOCUMENT,
        document.id,
        actor_id=actor.id,
        client=client,
        old_values=old,
        new_values={"status": document.status},
    )
    await session.flush()
    return document


# --- Agent access rules -------------------------------------------------------------------------


async def set_agent_access(
    session: AsyncSession,
    actor: AuthenticatedUser,
    agent_id: uuid.UUID,
    level: AccessLevel,
    *,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    reason: str = "",
    expires_at: datetime | None = None,
    client: ClientInfo | None = None,
) -> KnowledgeAgentAccess:
    """Create or replace the agent's rule for one source or one document.

    Stage 3.8.2 (D4): ``agents.manage`` always; a rule that grants anything (metadata, retrieve,
    full) is an owner decision and also needs ``knowledge.approve``. A deny rule does not.
    """
    _require(actor, Permissions.AGENTS_MANAGE)
    if level != AccessLevel.DENY:
        _require(actor, Permissions.KNOWLEDGE_APPROVE)
    if (source_id is None) == (document_id is None):
        raise InvalidInputError("target", "Give exactly one of source_id or document_id.")
    if await session.get(KnowledgeAgent, agent_id) is None:
        raise NotFoundError()
    target = (
        KnowledgeAgentAccess.source_id == source_id
        if source_id is not None
        else KnowledgeAgentAccess.document_id == document_id
    )
    statement = select(KnowledgeAgentAccess).where(KnowledgeAgentAccess.agent_id == agent_id, target)
    rule = (await session.execute(statement.with_for_update())).scalar_one_or_none()
    old = (
        {
            "access_level": rule.access_level,
            "reason": rule.reason,
            "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
        }
        if rule
        else None
    )
    if rule is None:
        rule = KnowledgeAgentAccess(agent_id=agent_id, source_id=source_id, document_id=document_id)
        session.add(rule)
    rule.access_level = level.value
    rule.reason = reason
    rule.expires_at = expires_at
    rule.granted_by_id = actor.id
    await session.flush()
    await session.refresh(rule, ["is_allowed"])
    record_knowledge_event(
        session,
        "agent_access.updated" if old is not None else "agent_access.created",
        AuditEntity.AGENT_ACCESS,
        rule.id,
        actor_id=actor.id,
        client=client,
        old_values=old,
        new_values={
            "agent_id": agent_id,
            "source_id": source_id,
            "document_id": document_id,
            "access_level": level.value,
            "reason": reason,
            "expires_at": expires_at.isoformat() if expires_at else None,
        },
    )
    return rule


async def set_agent_active(
    session: AsyncSession,
    actor: AuthenticatedUser,
    agent_id: uuid.UUID,
    active: bool,
    *,
    client: ClientInfo | None = None,
    reason: str = "",
) -> None:
    """Activate or deactivate an agent (Stage 3.8.2, D3/D4).

    Deactivating needs ``agents.manage``. Activating also needs ``knowledge.approve`` and every
    activation prerequisite (``agent_policy.activation_problems``); otherwise
    ``ActivationRefusedError`` (409) is raised and nothing changes.
    """
    _require(actor, Permissions.AGENTS_MANAGE)
    if active:
        _require(actor, Permissions.KNOWLEDGE_APPROVE)
        agent = await session.get(KnowledgeAgent, agent_id, with_for_update=True)
        if agent is None:
            raise NotFoundError()
        problems = await activation_problems(session, agent)
        if problems:
            raise ActivationRefusedError(problems)
    result = await session.execute(
        update(KnowledgeAgent)
        .where(KnowledgeAgent.id == agent_id)
        .values(is_active=active, updated_by_id=actor.id)
        .returning(KnowledgeAgent.id)
    )
    if result.scalar_one_or_none() is None:
        raise NotFoundError()
    record_knowledge_event(
        session,
        "agent.activated" if active else "agent.deactivated",
        AuditEntity.AGENT,
        agent_id,
        actor_id=actor.id,
        client=client,
        new_values={"is_active": active, **({"reason": reason} if reason else {})},
    )
