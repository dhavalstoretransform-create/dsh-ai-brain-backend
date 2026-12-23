"""Agent knowledge access: which documents and chunks an agent may use.

This is the backend security boundary for retrieval. Qdrant payload filters may narrow a
search, but every hit must pass ``authorize_chunk_ids`` before its text is returned.

Resolution for one agent and one document (first match wins):

1. Agent inactive                                   -> deny
2. Content not retrievable (source, document or the
   current version not active / not approved)       -> deny
3. Effective sensitivity above the agent's ceiling  -> deny
   (effective sensitivity = the stricter of document and source)
4. Non-expired document-level rule                  -> its level   (document overrides source)
5. Non-expired source-level rule                    -> its level,
   except for ``restricted`` documents, which need
   an explicit document-level grant                 -> deny
6. No rule                                          -> deny        (default deny)

``metadata`` lets an agent know a document exists (title, URL, references); ``retrieve`` and
``full`` allow chunk text. Chunks also need ``indexing_status = 'indexed'`` and must belong to
the document's current version, so chunks of superseded versions are never returned. Since
Stage 3.7 they must also belong to that version's *current* chunking run: points of an older
run stay in Qdrant until cleanup, and this check keeps them out of every result.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.knowledge.constants import (
    SENSITIVITY_RANK,
    AccessLevel,
    ApprovalStatus,
    ChunkIndexingStatus,
    DocumentStatus,
    SensitivityLevel,
    SourceStatus,
    VersionStatus,
)
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)

CONTENT_LEVELS = frozenset({AccessLevel.RETRIEVE, AccessLevel.FULL})


@dataclass(frozen=True, slots=True)
class AccessInputs:
    agent_active: bool
    agent_max_sensitivity: str
    source_status: str
    source_sensitivity: str
    document_status: str
    document_sensitivity: str
    version_status: str | None  # status of the document's current version (None: no current version)
    version_approval: str | None
    document_rule: str | None  # non-expired rule levels, or None
    source_rule: str | None


@dataclass(frozen=True, slots=True)
class AccessDecision:
    level: AccessLevel
    reason: str

    @property
    def allows_metadata(self) -> bool:
        return self.level is not AccessLevel.DENY

    @property
    def allows_content(self) -> bool:
        return self.level in CONTENT_LEVELS


def _deny(reason: str) -> AccessDecision:
    return AccessDecision(AccessLevel.DENY, reason)


def _from_rule(level: str, reason: str) -> AccessDecision:
    access = AccessLevel(level)
    return AccessDecision(access, reason if access is not AccessLevel.DENY else f"{reason}_deny")


def effective_sensitivity(document: str, source: str) -> str:
    return document if SENSITIVITY_RANK[document] >= SENSITIVITY_RANK[source] else source


def decide(inputs: AccessInputs) -> AccessDecision:
    """Pure access decision (see module docstring for the order)."""
    if not inputs.agent_active:
        return _deny("agent_inactive")
    if inputs.source_status != SourceStatus.ACTIVE:
        return _deny("source_not_active")
    if inputs.document_status != DocumentStatus.ACTIVE:
        return _deny("document_not_active")
    if inputs.version_status != VersionStatus.ACTIVE or inputs.version_approval != ApprovalStatus.APPROVED:
        return _deny("version_not_active")
    sensitivity = effective_sensitivity(inputs.document_sensitivity, inputs.source_sensitivity)
    if SENSITIVITY_RANK[sensitivity] > SENSITIVITY_RANK[inputs.agent_max_sensitivity]:
        return _deny("above_sensitivity_ceiling")
    if inputs.document_rule is not None:
        return _from_rule(inputs.document_rule, "document_rule")
    if inputs.source_rule is not None:
        if sensitivity == SensitivityLevel.RESTRICTED:
            return _deny("restricted_needs_document_rule")
        return _from_rule(inputs.source_rule, "source_rule")
    return _deny("no_rule")


def _rule_is_live(rule: type[KnowledgeAgentAccess], now: datetime) -> ColumnElement[bool]:
    return or_(rule.expires_at.is_(None), rule.expires_at > now)


async def resolve_document_access(
    session: AsyncSession, agent_id: uuid.UUID, document_id: uuid.UUID, *, now: datetime | None = None
) -> AccessDecision:
    """The agent's effective access to one document, read from the database."""
    now = now or datetime.now(UTC)
    doc_rule = aliased(KnowledgeAgentAccess)
    src_rule = aliased(KnowledgeAgentAccess)
    row = (
        await session.execute(
            select(
                KnowledgeAgent.is_active,
                KnowledgeAgent.max_sensitivity_level,
                KnowledgeSource.status,
                KnowledgeSource.sensitivity_level,
                KnowledgeDocument.status,
                KnowledgeDocument.sensitivity_level,
                KnowledgeDocumentVersion.status,
                KnowledgeDocumentVersion.approval_status,
                doc_rule.access_level,
                src_rule.access_level,
            )
            .select_from(KnowledgeDocument)
            .join(KnowledgeSource, KnowledgeSource.id == KnowledgeDocument.source_id)
            .join(KnowledgeAgent, KnowledgeAgent.id == agent_id)
            .outerjoin(
                KnowledgeDocumentVersion, KnowledgeDocumentVersion.id == KnowledgeDocument.current_version_id
            )
            .outerjoin(
                doc_rule,
                and_(
                    doc_rule.agent_id == KnowledgeAgent.id,
                    doc_rule.document_id == KnowledgeDocument.id,
                    _rule_is_live(doc_rule, now),
                ),
            )
            .outerjoin(
                src_rule,
                and_(
                    src_rule.agent_id == KnowledgeAgent.id,
                    src_rule.source_id == KnowledgeDocument.source_id,
                    _rule_is_live(src_rule, now),
                ),
            )
            .where(KnowledgeDocument.id == document_id)
        )
    ).one_or_none()
    if row is None:
        return _deny("not_found")
    return decide(AccessInputs(*row))


def _rank(column: ColumnElement[str], ranks: dict[str, int]) -> ColumnElement[int]:
    return case(ranks, value=column, else_=len(ranks))


def retrievable_chunks(agent_id: uuid.UUID, *, now: datetime | None = None) -> Select[tuple[KnowledgeChunk]]:
    """SELECT of every chunk the agent may retrieve right now (same rules as ``decide``)."""
    now = now or datetime.now(UTC)
    doc_rule = aliased(KnowledgeAgentAccess)
    src_rule = aliased(KnowledgeAgentAccess)
    doc_rank = _rank(KnowledgeDocument.sensitivity_level, SENSITIVITY_RANK)
    src_rank = _rank(KnowledgeSource.sensitivity_level, SENSITIVITY_RANK)
    sensitivity_rank = func.greatest(doc_rank, src_rank)
    restricted = SENSITIVITY_RANK[SensitivityLevel.RESTRICTED]
    level = func.coalesce(
        doc_rule.access_level,
        case((sensitivity_rank >= restricted, None), else_=src_rule.access_level),
    )
    return (
        select(KnowledgeChunk)
        .join(
            KnowledgeDocument,
            and_(
                KnowledgeDocument.id == KnowledgeChunk.document_id,
                KnowledgeDocument.current_version_id == KnowledgeChunk.version_id,
            ),
        )
        .join(KnowledgeDocumentVersion, KnowledgeDocumentVersion.id == KnowledgeChunk.version_id)
        .join(
            KnowledgeChunkingRun,
            and_(
                KnowledgeChunkingRun.id == KnowledgeChunk.chunking_run_id,
                KnowledgeChunkingRun.status == RunStatus.CURRENT.value,
            ),
        )
        .join(KnowledgeSource, KnowledgeSource.id == KnowledgeDocument.source_id)
        .join(KnowledgeAgent, KnowledgeAgent.id == agent_id)
        .outerjoin(
            doc_rule,
            and_(
                doc_rule.agent_id == KnowledgeAgent.id,
                doc_rule.document_id == KnowledgeDocument.id,
                _rule_is_live(doc_rule, now),
            ),
        )
        .outerjoin(
            src_rule,
            and_(
                src_rule.agent_id == KnowledgeAgent.id,
                src_rule.source_id == KnowledgeDocument.source_id,
                _rule_is_live(src_rule, now),
            ),
        )
        .where(
            KnowledgeAgent.is_active.is_(True),
            KnowledgeSource.status == SourceStatus.ACTIVE,
            KnowledgeDocument.status == DocumentStatus.ACTIVE,
            KnowledgeDocumentVersion.status == VersionStatus.ACTIVE,
            KnowledgeDocumentVersion.approval_status == ApprovalStatus.APPROVED,
            KnowledgeChunk.indexing_status == ChunkIndexingStatus.INDEXED,
            sensitivity_rank <= _rank(KnowledgeAgent.max_sensitivity_level, SENSITIVITY_RANK),
            level.in_([level_.value for level_ in CONTENT_LEVELS]),
        )
    )


async def authorize_chunk_ids(
    session: AsyncSession, agent_id: uuid.UUID, chunk_ids: Sequence[uuid.UUID], *, now: datetime | None = None
) -> list[KnowledgeChunk]:
    """Re-check candidate chunks (e.g. Qdrant hits) and return only the permitted ones, in input order."""
    if not chunk_ids:
        return []
    rows = (
        await session.execute(retrievable_chunks(agent_id, now=now).where(KnowledgeChunk.id.in_(chunk_ids)))
    ).scalars()
    allowed = {chunk.id: chunk for chunk in rows}
    return [allowed[chunk_id] for chunk_id in chunk_ids if chunk_id in allowed]
