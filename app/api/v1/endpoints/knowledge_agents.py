"""Agent administration endpoints (Stage 3.8.2 Part B; creation added in Stage 3.8.6).

Every route requires ``agents.manage`` (route dependency). ``POST /knowledge/agents`` registers a
new agent that is always inactive, ``public``, without rules or role mappings (it reaches nothing,
so ``agents.manage`` is enough); an existing code or key is a 409 and existing agents never change.
Changes that widen what an agent can reach also need ``knowledge.approve``, checked in
``app.modules.knowledge.agents`` before anything is written (decision D4): activation, raising the
ceiling, a metadata / retrieve / full rule, a role mapping. Activation also needs every
prerequisite (D3); a refusal is a 409 listing them and is audited. Every change is audited;
nothing is granted or activated by default.

``{agent_key}`` is the agent's registry key (``owner``, ``learning``, ``coaching``, ``platform``,
``sales``). ``{role_id}`` is a role's id (a role name is accepted too).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import ClientDep, DbSession, require_permission
from app.database.session import transaction
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import agents
from app.modules.knowledge.agent_policy import ActivationRefusedError
from app.modules.knowledge.agent_schemas import (
    AccessRuleResponse,
    AccessRuleSet,
    AgentCreate,
    AgentResponse,
    AgentRoleGrant,
    AgentRoleResponse,
    AgentStateChange,
    RoleSummary,
    SensitivityCeilingUpdate,
)
from app.modules.knowledge.models import KnowledgeAgentAccess
from app.modules.users.permissions import Permissions

router = APIRouter(prefix="/knowledge/agents", tags=["knowledge agents"])

AgentManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.AGENTS_MANAGE))]


def _agent(view: agents.AgentView) -> AgentResponse:
    agent = view.agent
    return AgentResponse(
        id=agent.id,
        agent_code=agent.agent_code,
        registry_key=agent.registry_key,
        name=agent.name,
        description=agent.description,
        is_active=agent.is_active,
        max_sensitivity_level=agent.max_sensitivity_level,
        access_rule_count=view.access_rule_count,
        roles=[RoleSummary(id=r.id, name=r.name) for r in view.roles],
        activation_prerequisites_met=not view.activation_problems,
        activation_problems=view.activation_problems,
        created_at=agent.created_at,
        updated_at=agent.updated_at,
    )


def _rule(rule: KnowledgeAgentAccess) -> AccessRuleResponse:
    return AccessRuleResponse.model_validate(rule, from_attributes=True)


def _role(view: agents.AgentRoleView) -> AgentRoleResponse:
    mapping = view.mapping
    return AgentRoleResponse(
        role=RoleSummary(id=view.role.id, name=view.role.name),
        reason=mapping.reason,
        granted_by_id=mapping.granted_by_id,
        created_at=mapping.created_at,
    )


@router.get("", response_model=list[AgentResponse])
async def list_agents(actor: AgentManager, session: DbSession) -> list[AgentResponse]:
    return [_agent(view) for view in await agents.list_agents(session, actor)]


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent(
    body: AgentCreate, actor: AgentManager, session: DbSession, client: ClientDep
) -> AgentResponse:
    async with transaction(session):
        view = await agents.create_agent(
            session,
            actor,
            agent_code=body.agent_code,
            registry_key=body.registry_key,
            name=body.name,
            description=body.description,
            metadata=body.metadata,
            reason=body.reason,
            client=client,
        )
    return _agent(view)


@router.get("/{agent_key}", response_model=AgentResponse)
async def get_agent(agent_key: str, actor: AgentManager, session: DbSession) -> AgentResponse:
    return _agent(await agents.get_agent(session, actor, agent_key))


@router.post("/{agent_key}/activate", response_model=AgentResponse)
async def activate_agent(
    agent_key: str,
    actor: AgentManager,
    session: DbSession,
    client: ClientDep,
    body: AgentStateChange | None = None,
) -> AgentResponse:
    reason = (body or AgentStateChange()).reason
    try:
        async with transaction(session):
            view = await agents.activate(session, actor, agent_key, reason=reason, client=client)
    except ActivationRefusedError as refused:
        async with transaction(session):  # the refused transaction was rolled back: audit it alone
            await agents.record_activation_refused(session, actor, agent_key, refused.problems, client=client)
        raise
    return _agent(view)


@router.post("/{agent_key}/deactivate", response_model=AgentResponse)
async def deactivate_agent(
    agent_key: str,
    actor: AgentManager,
    session: DbSession,
    client: ClientDep,
    body: AgentStateChange | None = None,
) -> AgentResponse:
    reason = (body or AgentStateChange()).reason
    async with transaction(session):
        view = await agents.deactivate(session, actor, agent_key, reason=reason, client=client)
    return _agent(view)


@router.put("/{agent_key}/sensitivity-ceiling", response_model=AgentResponse)
async def set_sensitivity_ceiling(
    agent_key: str, body: SensitivityCeilingUpdate, actor: AgentManager, session: DbSession, client: ClientDep
) -> AgentResponse:
    async with transaction(session):
        view = await agents.set_sensitivity_ceiling(
            session, actor, agent_key, body.max_sensitivity_level, reason=body.reason, client=client
        )
    return _agent(view)


@router.get("/{agent_key}/access-rules", response_model=list[AccessRuleResponse])
async def list_access_rules(
    agent_key: str, actor: AgentManager, session: DbSession
) -> list[AccessRuleResponse]:
    return [_rule(rule) for rule in await agents.list_access_rules(session, actor, agent_key)]


@router.put(
    "/{agent_key}/access-rules",
    response_model=AccessRuleResponse,
    responses={201: {"description": "Rule created"}, 200: {"description": "Rule replaced"}},
)
async def set_access_rule(
    agent_key: str,
    body: AccessRuleSet,
    actor: AgentManager,
    session: DbSession,
    client: ClientDep,
    response: Response,
) -> AccessRuleResponse:
    async with transaction(session):
        rule, created = await agents.set_access_rule(
            session,
            actor,
            agent_key,
            body.access_level,
            source_id=body.source_id,
            document_id=body.document_id,
            reason=body.reason,
            expires_at=body.expires_at,
            client=client,
        )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return _rule(rule)


@router.delete("/{agent_key}/access-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_access_rule(
    agent_key: str, rule_id: uuid.UUID, actor: AgentManager, session: DbSession, client: ClientDep
) -> Response:
    async with transaction(session):
        await agents.delete_access_rule(session, actor, agent_key, rule_id, client=client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{agent_key}/roles", response_model=list[AgentRoleResponse])
async def list_roles(agent_key: str, actor: AgentManager, session: DbSession) -> list[AgentRoleResponse]:
    return [_role(view) for view in await agents.list_roles(session, actor, agent_key)]


@router.put(
    "/{agent_key}/roles/{role_id}",
    response_model=AgentRoleResponse,
    responses={201: {"description": "Mapping created"}, 200: {"description": "Mapping already existed"}},
)
async def grant_role(
    agent_key: str,
    role_id: str,
    actor: AgentManager,
    session: DbSession,
    client: ClientDep,
    response: Response,
    body: AgentRoleGrant | None = None,
) -> AgentRoleResponse:
    reason = (body or AgentRoleGrant()).reason
    async with transaction(session):
        view, created = await agents.grant_role(
            session, actor, agent_key, role_id, reason=reason, client=client
        )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return _role(view)


@router.delete("/{agent_key}/roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_role(
    agent_key: str, role_id: str, actor: AgentManager, session: DbSession, client: ClientDep
) -> Response:
    async with transaction(session):
        await agents.revoke_role(session, actor, agent_key, role_id, client=client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
