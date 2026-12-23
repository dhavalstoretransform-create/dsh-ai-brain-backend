"""Agent activation prerequisites and agent-use authorisation (Stage 3.8.2 Part B).

Activation (decision D3) is refused unless every prerequisite holds:

* ``no_role_mapping``: at least one user role is mapped to the agent (``knowledge_agent_roles``);
* ``no_access_rule``: at least one live (not expired) source or document rule exists whose target
  is usable (source not rejected or archived, document not archived);
* ``no_content_rule``: at least one such rule grants ``retrieve`` or ``full`` (metadata alone gives
  the agent nothing to retrieve);
* ``invalid_sensitivity``: the agent's sensitivity ceiling is a known level.

Agent use (``authorize_agent_use``): a user may use an agent only if they hold ``knowledge.read``
(D2), the agent is active, and one of the user's roles is explicitly mapped to it. There is no
implicit bypass for ``super_admin`` (D7). Content access is then decided per chunk by
``app.modules.knowledge.access`` (default deny, document rule over source rule, expiry,
sensitivity ceiling, restricted content needs a document rule).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Select, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge.constants import AccessLevel, DocumentStatus, SensitivityLevel, SourceStatus
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeAgentRole,
    KnowledgeDocument,
    KnowledgeSource,
)
from app.modules.users.models import Role
from app.modules.users.permissions import Permissions

CONTENT_LEVELS = (AccessLevel.RETRIEVE.value, AccessLevel.FULL.value)
_UNUSABLE_SOURCE = (SourceStatus.REJECTED.value, SourceStatus.ARCHIVED.value)

PREREQUISITE_MESSAGES = {
    "no_role_mapping": "Map at least one user role to the agent.",
    "no_access_rule": "Add at least one unexpired source or document access rule with a usable target.",
    "no_content_rule": "At least one unexpired access rule must grant retrieve or full.",
    "invalid_sensitivity": "The agent's sensitivity ceiling is not a known level.",
}


class ActivationRefusedError(ConflictError):
    code = "activation_prerequisites_not_met"
    message = "The agent cannot be activated until every prerequisite is met."

    def __init__(self, problems: list[str]):
        self.problems = problems
        details = [{"field": code, "message": PREREQUISITE_MESSAGES[code]} for code in problems]
        super().__init__(details=details)


def _usable_rules(agent_id: uuid.UUID, now: datetime) -> Select[tuple[str]]:
    """Live rules of the agent whose source or document target is still usable."""
    usable_source = exists().where(
        KnowledgeSource.id == KnowledgeAgentAccess.source_id, KnowledgeSource.status.not_in(_UNUSABLE_SOURCE)
    )
    usable_document = exists().where(
        KnowledgeDocument.id == KnowledgeAgentAccess.document_id,
        KnowledgeDocument.status != DocumentStatus.ARCHIVED.value,
        KnowledgeSource.id == KnowledgeDocument.source_id,
        KnowledgeSource.status.not_in(_UNUSABLE_SOURCE),
    )
    return select(KnowledgeAgentAccess.access_level).where(
        KnowledgeAgentAccess.agent_id == agent_id,
        or_(KnowledgeAgentAccess.expires_at.is_(None), KnowledgeAgentAccess.expires_at > now),
        or_(
            and_(KnowledgeAgentAccess.source_id.is_not(None), usable_source),
            and_(KnowledgeAgentAccess.document_id.is_not(None), usable_document),
        ),
    )


async def activation_problems(
    session: AsyncSession, agent: KnowledgeAgent, *, now: datetime | None = None
) -> list[str]:
    """The unmet activation prerequisites, in a fixed order; empty when the agent may be activated."""
    now = now or datetime.now(UTC)
    problems: list[str] = []
    mapped = await session.scalar(
        select(exists().where(KnowledgeAgentRole.agent_id == agent.id, KnowledgeAgentRole.role_id == Role.id))
    )
    if not mapped:
        problems.append("no_role_mapping")
    levels = set((await session.scalars(_usable_rules(agent.id, now))).all())
    if not levels:
        problems.append("no_access_rule")
    if not levels.intersection(CONTENT_LEVELS):
        problems.append("no_content_rule")
    if agent.max_sensitivity_level not in {level.value for level in SensitivityLevel}:
        problems.append("invalid_sensitivity")
    return problems


@dataclass(frozen=True, slots=True)
class AgentUse:
    agent_id: uuid.UUID
    max_sensitivity_level: str


async def authorize_agent_use(session: AsyncSession, user: AuthenticatedUser, agent_key: str) -> AgentUse:
    """Raise ``PermissionDeniedError`` unless ``user`` may use the agent ``agent_key``.

    The same error for every failure (unknown agent, inactive agent, no mapping, no permission), so
    a caller learns nothing about agents they may not use.
    """
    if not user.has_permission(Permissions.KNOWLEDGE_READ) or not user.roles:
        raise PermissionDeniedError()
    row = (
        await session.execute(
            select(KnowledgeAgent.id, KnowledgeAgent.max_sensitivity_level).where(
                KnowledgeAgent.registry_key == agent_key,
                KnowledgeAgent.is_active.is_(True),
                exists().where(
                    KnowledgeAgentRole.agent_id == KnowledgeAgent.id,
                    KnowledgeAgentRole.role_id == Role.id,
                    Role.name.in_(sorted(user.roles)),
                ),
            )
        )
    ).one_or_none()
    if row is None:
        raise PermissionDeniedError()
    return AgentUse(agent_id=row[0], max_sensitivity_level=row[1])
