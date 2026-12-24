"""Agent administration (Stage 3.8.2 Part B): creation (Stage 3.8.6), activation, sensitivity
ceiling, access rules and role mappings. Agents are addressed by registry key (``owner``,
``learning``, ...).

Permissions (decision D4):

* every operation requires ``agents.manage``; creating an agent needs nothing more, because a new
  agent is inactive, ``public``, without rules or mappings, and so reaches nothing;
* a change that widens what an agent can reach also requires ``knowledge.approve``: activating,
  raising the sensitivity ceiling, a metadata / retrieve / full rule, adding a role mapping;
* a change that narrows it needs only ``agents.manage``: deactivating, lowering the ceiling, a
  deny rule, removing a rule, removing a role mapping.

Permission checks run before anything is written, and a refused request changes nothing.
Every change is audited in ``knowledge_audit_logs`` (actor, agent, affected rule or role, old and
new values, reason). A refused activation is audited too (``agent.activation_refused``), by the
caller, after the refused transaction has been rolled back. Requests refused for missing
permissions are logged (ids only), as Stage 2 does for every 403.

Nothing here runs by itself: no agent is activated and no rule or mapping is created unless an
authorised user asks for it.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import service
from app.modules.knowledge.agent_policy import activation_problems
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import SENSITIVITY_RANK, AccessLevel, AuditEntity, SensitivityLevel
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeAgentRole,
    KnowledgeDocument,
    KnowledgeSource,
)
from app.modules.users.models import Role
from app.modules.users.permissions import Permissions

logger = logging.getLogger(__name__)

MANAGE = (Permissions.AGENTS_MANAGE,)
MANAGE_AND_APPROVE = (Permissions.AGENTS_MANAGE, Permissions.KNOWLEDGE_APPROVE)


def _require(actor: AuthenticatedUser, permissions: tuple[Permissions, ...], action: str, key: str) -> None:
    if not actor.has_permission(*permissions):
        logger.warning("agent_admin.denied action=%s agent=%s actor=%s", action, key, actor.id)
        raise PermissionDeniedError()


@dataclass(slots=True)
class RoleRef:
    id: uuid.UUID
    name: str


@dataclass(slots=True)
class AgentView:
    agent: KnowledgeAgent
    access_rule_count: int
    roles: list[RoleRef]
    activation_problems: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AgentRoleView:
    role: RoleRef
    mapping: KnowledgeAgentRole


async def _agent(session: AsyncSession, key: str, *, lock: bool = False) -> KnowledgeAgent:
    statement = select(KnowledgeAgent).where(KnowledgeAgent.registry_key == key.strip().lower())
    agent = await session.scalar(statement.with_for_update() if lock else statement)
    if agent is None:
        raise NotFoundError("The agent does not exist.")
    return agent


async def _roles_of(session: AsyncSession, agent_id: uuid.UUID) -> list[tuple[Role, KnowledgeAgentRole]]:
    rows = await session.execute(
        select(Role, KnowledgeAgentRole)
        .join(KnowledgeAgentRole, KnowledgeAgentRole.role_id == Role.id)
        .where(KnowledgeAgentRole.agent_id == agent_id)
        .order_by(Role.name)
    )
    return [(role, mapping) for role, mapping in rows]


async def _view(session: AsyncSession, agent: KnowledgeAgent) -> AgentView:
    count = await session.scalar(
        select(func.count())
        .select_from(KnowledgeAgentAccess)
        .where(KnowledgeAgentAccess.agent_id == agent.id)
    )
    roles = [RoleRef(id=role.id, name=role.name) for role, _ in await _roles_of(session, agent.id)]
    problems = [] if agent.is_active else await activation_problems(session, agent)
    return AgentView(agent=agent, access_rule_count=count or 0, roles=roles, activation_problems=problems)


# --- Agents ---------------------------------------------------------------------------------------


async def list_agents(session: AsyncSession, actor: AuthenticatedUser) -> list[AgentView]:
    _require(actor, MANAGE, "list", "*")
    agents = await session.scalars(select(KnowledgeAgent).order_by(KnowledgeAgent.agent_code))
    return [await _view(session, agent) for agent in agents]


async def get_agent(session: AsyncSession, actor: AuthenticatedUser, key: str) -> AgentView:
    _require(actor, MANAGE, "get", key)
    return await _view(session, await _agent(session, key))


async def create_agent(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    agent_code: str,
    registry_key: str,
    name: str,
    description: str = "",
    metadata: dict[str, Any] | None = None,
    reason: str = "",
    client: ClientInfo | None = None,
) -> AgentView:
    """Register a new agent (``agents.manage``). It is always inactive, with a ``public`` ceiling,
    no access rules and no role mappings, so creating it widens nothing (D4) and it cannot be used
    until an approver adds rules and a mapping and activates it. Existing agents are never changed:
    a code or registry key already in use is a 409. Audited as ``agent.created``."""
    _require(actor, MANAGE, "create", registry_key)
    clash = await session.scalar(
        select(KnowledgeAgent.id).where(
            or_(KnowledgeAgent.agent_code == agent_code, KnowledgeAgent.registry_key == registry_key)
        )
    )
    if clash is not None:
        raise ConflictError("An agent with this code or registry key already exists.")
    agent = KnowledgeAgent(
        agent_code=agent_code,
        registry_key=registry_key,
        name=name,
        description=description,
        is_active=False,
        max_sensitivity_level=SensitivityLevel.PUBLIC.value,
        created_by_id=actor.id,
        updated_by_id=actor.id,
        metadata_=dict(metadata or {}),
    )
    session.add(agent)
    try:
        await session.flush()
    except IntegrityError:  # registered concurrently: the caller's transaction is rolled back
        raise ConflictError("An agent with this code or registry key already exists.") from None
    await session.refresh(agent)
    record_knowledge_event(
        session,
        "agent.created",
        AuditEntity.AGENT,
        agent.id,
        actor_id=actor.id,
        client=client,
        new_values={
            "agent_code": agent.agent_code,
            "registry_key": agent.registry_key,
            "name": agent.name,
            "is_active": False,
            "max_sensitivity_level": agent.max_sensitivity_level,
            "metadata": agent.metadata_,
            **({"reason": reason} if reason else {}),
        },
    )
    logger.info("agent_admin.created agent=%s actor=%s", agent.registry_key, actor.id)
    return await _view(session, agent)


async def activate(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    *,
    reason: str = "",
    client: ClientInfo | None = None,
) -> AgentView:
    """Activate (owner decision, prerequisites checked). Already active: nothing changes.
    Raises ``ActivationRefusedError`` (409) listing every unmet prerequisite."""
    _require(actor, MANAGE_AND_APPROVE, "activate", key)
    agent = await _agent(session, key, lock=True)
    if not agent.is_active:
        await service.set_agent_active(session, actor, agent.id, True, client=client, reason=reason)
        await session.refresh(agent)
    return await _view(session, agent)


async def record_activation_refused(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    problems: list[str],
    *,
    client: ClientInfo | None = None,
) -> None:
    """Audit a refused activation (call in a new transaction after the refused one rolled back)."""
    agent = await _agent(session, key)
    record_knowledge_event(
        session,
        "agent.activation_refused",
        AuditEntity.AGENT,
        agent.id,
        actor_id=actor.id,
        client=client,
        new_values={"outcome": "refused", "problems": problems},
    )


async def deactivate(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    *,
    reason: str = "",
    client: ClientInfo | None = None,
) -> AgentView:
    """Deactivate (safety reduction: ``agents.manage``). Already inactive: nothing changes."""
    _require(actor, MANAGE, "deactivate", key)
    agent = await _agent(session, key, lock=True)
    if agent.is_active:
        await service.set_agent_active(session, actor, agent.id, False, client=client, reason=reason)
        await session.refresh(agent)
    return await _view(session, agent)


async def set_sensitivity_ceiling(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    level: SensitivityLevel,
    *,
    reason: str = "",
    client: ClientInfo | None = None,
) -> AgentView:
    """Raising needs ``knowledge.approve`` as well; lowering does not. Same level: nothing changes."""
    _require(actor, MANAGE, "set_ceiling", key)
    agent = await _agent(session, key, lock=True)
    old = agent.max_sensitivity_level
    if SENSITIVITY_RANK[level.value] > SENSITIVITY_RANK.get(old, -1):
        _require(actor, MANAGE_AND_APPROVE, "raise_ceiling", key)
    if level.value != old:
        agent.max_sensitivity_level = level.value
        agent.updated_by_id = actor.id
        await session.flush()
        record_knowledge_event(
            session,
            "agent.sensitivity_updated",
            AuditEntity.AGENT,
            agent.id,
            actor_id=actor.id,
            client=client,
            old_values={"max_sensitivity_level": old},
            new_values={"max_sensitivity_level": level.value, **({"reason": reason} if reason else {})},
        )
        await session.refresh(agent)
    return await _view(session, agent)


# --- Access rules ---------------------------------------------------------------------------------


async def list_access_rules(
    session: AsyncSession, actor: AuthenticatedUser, key: str
) -> list[KnowledgeAgentAccess]:
    _require(actor, MANAGE, "list_rules", key)
    agent = await _agent(session, key)
    rules = await session.scalars(
        select(KnowledgeAgentAccess)
        .where(KnowledgeAgentAccess.agent_id == agent.id)
        .order_by(KnowledgeAgentAccess.created_at, KnowledgeAgentAccess.id)
    )
    return list(rules)


async def set_access_rule(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    level: AccessLevel,
    *,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    reason: str = "",
    expires_at: datetime | None = None,
    client: ClientInfo | None = None,
) -> tuple[KnowledgeAgentAccess, bool]:
    """Create or replace the rule for one source or one document. Returns (rule, created)."""
    needed = MANAGE if level == AccessLevel.DENY else MANAGE_AND_APPROVE
    _require(actor, needed, f"set_rule_{level.value}", key)
    agent = await _agent(session, key)
    if (source_id is None) == (document_id is None):
        raise InvalidInputError("target", "Give exactly one of source_id or document_id.")
    if expires_at is not None and expires_at <= datetime.now(UTC):
        raise InvalidInputError("expires_at", "The expiry must be in the future.")
    if source_id is not None and await session.get(KnowledgeSource, source_id) is None:
        raise InvalidInputError("source_id", "The source does not exist.")
    if document_id is not None and await session.get(KnowledgeDocument, document_id) is None:
        raise InvalidInputError("document_id", "The document does not exist.")
    target = (
        KnowledgeAgentAccess.source_id == source_id
        if source_id is not None
        else KnowledgeAgentAccess.document_id == document_id
    )
    existed = await session.scalar(
        select(KnowledgeAgentAccess.id).where(KnowledgeAgentAccess.agent_id == agent.id, target)
    )
    rule = await service.set_agent_access(
        session,
        actor,
        agent.id,
        level,
        source_id=source_id,
        document_id=document_id,
        reason=reason,
        expires_at=expires_at,
        client=client,
    )
    return rule, existed is None


async def delete_access_rule(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    rule_id: uuid.UUID,
    *,
    client: ClientInfo | None = None,
) -> None:
    """Remove a rule (safety reduction). The agent falls back to the next rule in precedence, or
    to default deny."""
    _require(actor, MANAGE, "delete_rule", key)
    agent = await _agent(session, key)
    rule = await session.get(KnowledgeAgentAccess, rule_id, with_for_update=True)
    if rule is None or rule.agent_id != agent.id:
        raise NotFoundError("The access rule does not exist for this agent.")
    old = {
        "agent_id": agent.id,
        "source_id": rule.source_id,
        "document_id": rule.document_id,
        "access_level": rule.access_level,
        "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
    }
    await session.delete(rule)
    await session.flush()
    record_knowledge_event(
        session,
        "agent_access.deleted",
        AuditEntity.AGENT_ACCESS,
        rule_id,
        actor_id=actor.id,
        client=client,
        old_values=old,
    )


# --- Role mappings --------------------------------------------------------------------------------


async def _role(session: AsyncSession, role_ref: str) -> Role:
    """A role by id (UUID) or by name."""
    try:
        role = await session.get(Role, uuid.UUID(role_ref))
    except ValueError:
        role = await session.scalar(select(Role).where(Role.name == role_ref))
    if role is None:
        raise NotFoundError("The role does not exist.")
    return role


async def list_roles(session: AsyncSession, actor: AuthenticatedUser, key: str) -> list[AgentRoleView]:
    _require(actor, MANAGE, "list_roles", key)
    agent = await _agent(session, key)
    return [
        AgentRoleView(role=RoleRef(id=role.id, name=role.name), mapping=mapping)
        for role, mapping in await _roles_of(session, agent.id)
    ]


async def grant_role(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    role_ref: str,
    *,
    reason: str = "",
    client: ClientInfo | None = None,
) -> tuple[AgentRoleView, bool]:
    """Let users holding the role use the agent (owner decision). Returns (mapping, created).
    A mapping that already exists is returned unchanged: there is never a duplicate."""
    _require(actor, MANAGE_AND_APPROVE, "grant_role", key)
    agent = await _agent(session, key, lock=True)
    role = await _role(session, role_ref)
    mapping = await session.scalar(
        select(KnowledgeAgentRole).where(
            KnowledgeAgentRole.agent_id == agent.id, KnowledgeAgentRole.role_id == role.id
        )
    )
    created = mapping is None
    if mapping is None:
        mapping = KnowledgeAgentRole(
            agent_id=agent.id, role_id=role.id, reason=reason, granted_by_id=actor.id
        )
        session.add(mapping)
        await session.flush()
        await session.refresh(mapping)
        record_knowledge_event(
            session,
            "agent_role.granted",
            AuditEntity.AGENT,
            agent.id,
            actor_id=actor.id,
            client=client,
            new_values={"role_id": role.id, "role": role.name, **({"reason": reason} if reason else {})},
        )
    return AgentRoleView(role=RoleRef(id=role.id, name=role.name), mapping=mapping), created


async def revoke_role(
    session: AsyncSession,
    actor: AuthenticatedUser,
    key: str,
    role_ref: str,
    *,
    client: ClientInfo | None = None,
) -> None:
    """Stop users holding the role from using the agent (safety reduction)."""
    _require(actor, MANAGE, "revoke_role", key)
    agent = await _agent(session, key, lock=True)
    role = await _role(session, role_ref)
    mapping = await session.scalar(
        select(KnowledgeAgentRole)
        .where(KnowledgeAgentRole.agent_id == agent.id, KnowledgeAgentRole.role_id == role.id)
        .with_for_update()
    )
    if mapping is None:
        raise NotFoundError("The role is not mapped to this agent.")
    await session.delete(mapping)
    await session.flush()
    record_knowledge_event(
        session,
        "agent_role.revoked",
        AuditEntity.AGENT,
        agent.id,
        actor_id=actor.id,
        client=client,
        old_values={"role_id": role.id, "role": role.name},
    )
