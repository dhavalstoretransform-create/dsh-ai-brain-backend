"""Stage 3.8.2 Part B: agent administration service, activation prerequisites and agent use.

Runs on the local *_test database. Every agent, rule and mapping here is created by the test on a
freshly emptied schema; nothing is seeded.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import InvalidInputError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge import agents
from app.modules.knowledge.access import resolve_document_access, retrievable_chunks
from app.modules.knowledge.agent_policy import (
    ActivationRefusedError,
    activation_problems,
    authorize_agent_use,
)
from app.modules.knowledge.constants import AccessLevel, SensitivityLevel
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeAgentRole,
    KnowledgeAuditLog,
)
from app.modules.users.models import Role
from app.modules.users.permissions import Permissions
from tests.integration.kms_fixtures import (
    ALL_PERMISSIONS,
    MANAGER,
    READER,
    active_version,
    make_actor,
    make_agent,
    make_document,
    make_source,
    make_user,
)

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

ALL_PROBLEMS = ["no_role_mapping", "no_access_rule", "no_content_rule"]
APPROVE_ONLY = READER | {Permissions.KNOWLEDGE_APPROVE}


async def inactive_agent(session: AsyncSession, **overrides: object) -> KnowledgeAgent:
    key = f"test_{uuid.uuid4().hex[:8]}"
    return await make_agent(session, registry_key=key, is_active=False, **overrides)


async def role(session: AsyncSession, name: str) -> Role:
    found = await session.scalar(select(Role).where(Role.name == name))
    assert found is not None, f"seeded role {name} missing"
    return found


async def user_with_roles(
    session: AsyncSession, roles: set[str], permissions: frozenset[str] = READER
) -> AuthenticatedUser:
    return AuthenticatedUser(
        id=await make_user(session),
        email="agent-user@example.com",
        first_name="Agent",
        last_name="User",
        is_verified=True,
        last_login_at=None,
        roles=frozenset(roles),
        permissions=frozenset(str(p) for p in permissions),
        session_id=uuid.uuid4(),
    )


async def audit_actions(session: AsyncSession, entity_id: uuid.UUID) -> list[str]:
    await session.flush()  # audit rows are added, not flushed (autoflush is off)
    rows = await session.scalars(
        select(KnowledgeAuditLog.action)
        .where(KnowledgeAuditLog.entity_id == entity_id)
        .order_by(KnowledgeAuditLog.created_at, KnowledgeAuditLog.id)
    )
    return list(rows)


async def audit_count(session: AsyncSession) -> int:
    await session.flush()
    return await session.scalar(select(func.count()).select_from(KnowledgeAuditLog)) or 0


async def ready_agent(session: AsyncSession, actor: AuthenticatedUser) -> tuple[KnowledgeAgent, uuid.UUID]:
    """An inactive agent that meets every prerequisite (coach mapped, retrieve on one source)."""
    agent = await inactive_agent(session)
    source = await make_source(session)
    await agents.grant_role(session, actor, agent.registry_key, "coach")
    await agents.set_access_rule(
        session, actor, agent.registry_key, AccessLevel.RETRIEVE, source_id=source.id
    )
    return agent, source.id


# --- Activation prerequisites (D3) ---------------------------------------------------------------


async def test_a_new_agent_meets_no_prerequisite(kms_session: AsyncSession) -> None:
    agent = await inactive_agent(kms_session)
    assert await activation_problems(kms_session, agent) == ALL_PROBLEMS


async def test_prerequisites_are_met_one_by_one(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)

    await agents.grant_role(kms_session, actor, agent.registry_key, "coach")
    assert await activation_problems(kms_session, agent) == ["no_access_rule", "no_content_rule"]

    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.METADATA, source_id=source.id
    )
    assert await activation_problems(kms_session, agent) == ["no_content_rule"]  # metadata is not enough

    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.DENY, source_id=source.id
    )
    assert await activation_problems(kms_session, agent) == ["no_content_rule"]

    document = await make_document(kms_session, source.id)
    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.FULL, document_id=document.id
    )
    assert await activation_problems(kms_session, agent) == []


async def test_expired_rules_do_not_count(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)
    await agents.grant_role(kms_session, actor, agent.registry_key, "coach")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.RETRIEVE, source_id=source.id, expires_at=expiry
    )

    assert await activation_problems(kms_session, agent) == []
    later = expiry + timedelta(seconds=1)
    assert await activation_problems(kms_session, agent, now=later) == ["no_access_rule", "no_content_rule"]


@pytest.mark.parametrize("status", ["rejected", "archived"])
async def test_rules_on_unusable_sources_do_not_count(kms_session: AsyncSession, status: str) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    await agents.grant_role(kms_session, actor, agent.registry_key, "coach")
    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.RETRIEVE, source_id=source.id
    )
    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.RETRIEVE, document_id=document.id
    )
    assert await activation_problems(kms_session, agent) == []

    source.status = status
    await kms_session.flush()
    assert await activation_problems(kms_session, agent) == ["no_access_rule", "no_content_rule"]


async def test_rule_on_an_archived_document_does_not_count(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    await agents.grant_role(kms_session, actor, agent.registry_key, "coach")
    await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.FULL, document_id=document.id
    )
    document.status = "archived"
    document.archived_at = datetime.now(UTC)
    await kms_session.flush()

    assert await activation_problems(kms_session, agent) == ["no_access_rule", "no_content_rule"]


async def test_an_unknown_sensitivity_ceiling_is_reported() -> None:
    # The database refuses an unknown level (check constraint); the policy reports it regardless.
    class FakeSession:
        async def scalar(self, *_: object) -> bool:
            return False

        async def scalars(self, *_: object) -> object:
            class Rows:
                def all(self) -> list[str]:
                    return []

            return Rows()

    agent = KnowledgeAgent(id=uuid.uuid4(), max_sensitivity_level="top_secret")
    problems = await activation_problems(FakeSession(), agent)  # type: ignore[arg-type]
    assert problems == [*ALL_PROBLEMS, "invalid_sensitivity"]


async def test_activation_is_refused_until_every_prerequisite_is_met(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)

    with pytest.raises(ActivationRefusedError) as refused:
        await agents.activate(kms_session, actor, agent.registry_key)
    assert refused.value.status_code == 409
    assert refused.value.code == "activation_prerequisites_not_met"
    assert refused.value.problems == ALL_PROBLEMS
    assert [d["field"] for d in refused.value.details] == ALL_PROBLEMS
    await kms_session.refresh(agent)
    assert agent.is_active is False
    assert "agent.activated" not in await audit_actions(kms_session, agent.id)


async def test_activation_and_deactivation_are_audited_and_idempotent(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent, _ = await ready_agent(kms_session, actor)

    view = await agents.activate(kms_session, actor, agent.registry_key, reason="owner approved")
    assert view.agent.is_active is True and view.activation_problems == []
    await agents.activate(kms_session, actor, agent.registry_key)  # already active: no change
    await agents.deactivate(kms_session, actor, agent.registry_key, reason="paused")
    await agents.deactivate(kms_session, actor, agent.registry_key)

    actions = await audit_actions(kms_session, agent.id)
    assert actions.count("agent.activated") == 1
    assert actions.count("agent.deactivated") == 1
    await kms_session.flush()
    audit = await kms_session.scalar(
        select(KnowledgeAuditLog).where(
            KnowledgeAuditLog.entity_id == agent.id, KnowledgeAuditLog.action == "agent.activated"
        )
    )
    assert audit is not None and audit.actor_id == actor.id
    assert audit.new_values["reason"] == "owner approved"


async def test_record_activation_refused_writes_an_audit_row(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    await agents.record_activation_refused(kms_session, actor, agent.registry_key, ALL_PROBLEMS)
    await kms_session.flush()

    row = await kms_session.scalar(select(KnowledgeAuditLog).where(KnowledgeAuditLog.entity_id == agent.id))
    assert row is not None
    assert row.action == "agent.activation_refused"
    assert row.new_values == {"outcome": "refused", "problems": ALL_PROBLEMS}


# --- Permission separation (D4) ------------------------------------------------------------------


async def test_approve_alone_cannot_administer_agents(kms_session: AsyncSession) -> None:
    approver_only = await make_actor(kms_session, APPROVE_ONLY)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)
    key = agent.registry_key
    before = await audit_count(kms_session)

    calls = [
        agents.list_agents(kms_session, approver_only),
        agents.get_agent(kms_session, approver_only, key),
        agents.activate(kms_session, approver_only, key),
        agents.deactivate(kms_session, approver_only, key),
        agents.set_sensitivity_ceiling(kms_session, approver_only, key, SensitivityLevel.PUBLIC),
        agents.list_access_rules(kms_session, approver_only, key),
        agents.set_access_rule(kms_session, approver_only, key, AccessLevel.DENY, source_id=source.id),
        agents.delete_access_rule(kms_session, approver_only, key, uuid.uuid4()),
        agents.list_roles(kms_session, approver_only, key),
        agents.grant_role(kms_session, approver_only, key, "coach"),
        agents.revoke_role(kms_session, approver_only, key, "coach"),
    ]
    for call in calls:
        with pytest.raises(PermissionDeniedError):
            await call
    assert await audit_count(kms_session) == before


async def test_readers_cannot_administer_agents(kms_session: AsyncSession) -> None:
    reader = await make_actor(kms_session, READER)
    agent = await inactive_agent(kms_session)
    with pytest.raises(PermissionDeniedError):
        await agents.get_agent(kms_session, reader, agent.registry_key)
    with pytest.raises(PermissionDeniedError):
        await agents.grant_role(kms_session, reader, agent.registry_key, "coach")


async def test_manage_alone_cannot_widen_access(kms_session: AsyncSession) -> None:
    approver = await make_actor(kms_session)
    manager = await make_actor(kms_session, MANAGER)
    agent, source_id = await ready_agent(kms_session, approver)
    key = agent.registry_key
    before = await audit_count(kms_session)
    rules_before = len(await agents.list_access_rules(kms_session, manager, key))

    widening = [
        agents.activate(kms_session, manager, key),
        agents.set_sensitivity_ceiling(kms_session, manager, key, SensitivityLevel.CONFIDENTIAL),
        agents.grant_role(kms_session, manager, key, "member"),
        *(
            agents.set_access_rule(kms_session, manager, key, level, source_id=source_id)
            for level in (AccessLevel.METADATA, AccessLevel.RETRIEVE, AccessLevel.FULL)
        ),
    ]
    for call in widening:
        with pytest.raises(PermissionDeniedError):
            await call

    await kms_session.refresh(agent)
    assert agent.is_active is False
    assert agent.max_sensitivity_level == "internal"
    assert [r.role.name for r in await agents.list_roles(kms_session, manager, key)] == ["coach"]
    assert len(await agents.list_access_rules(kms_session, manager, key)) == rules_before
    assert await audit_count(kms_session) == before


async def test_manage_alone_can_narrow_access(kms_session: AsyncSession) -> None:
    approver = await make_actor(kms_session)
    manager = await make_actor(kms_session, MANAGER)
    agent, source_id = await ready_agent(kms_session, approver)
    key = agent.registry_key
    await agents.activate(kms_session, approver, key)

    await agents.deactivate(kms_session, manager, key)
    await agents.set_sensitivity_ceiling(kms_session, manager, key, SensitivityLevel.PUBLIC)
    rule, created = await agents.set_access_rule(
        kms_session, manager, key, AccessLevel.DENY, source_id=source_id
    )
    assert created is False and rule.access_level == "deny"
    await agents.delete_access_rule(kms_session, manager, key, rule.id)
    await agents.revoke_role(kms_session, manager, key, "coach")

    view = await agents.get_agent(kms_session, manager, key)
    assert view.agent.is_active is False
    assert view.agent.max_sensitivity_level == "public"
    assert view.access_rule_count == 0 and view.roles == []
    assert view.activation_problems == ALL_PROBLEMS
    actions = await audit_actions(kms_session, agent.id)
    for action in ("agent.deactivated", "agent.sensitivity_updated", "agent_role.revoked"):
        assert action in actions
    assert await audit_actions(kms_session, rule.id) == [
        "agent_access.created",
        "agent_access.updated",
        "agent_access.deleted",
    ]


async def test_raising_the_ceiling_needs_approve_and_is_audited(kms_session: AsyncSession) -> None:
    approver = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)

    view = await agents.set_sensitivity_ceiling(
        kms_session, approver, agent.registry_key, SensitivityLevel.CONFIDENTIAL
    )
    assert view.agent.max_sensitivity_level == "confidential"
    await agents.set_sensitivity_ceiling(
        kms_session, approver, agent.registry_key, SensitivityLevel.CONFIDENTIAL
    )

    await kms_session.flush()
    row = await kms_session.scalar(
        select(KnowledgeAuditLog).where(
            KnowledgeAuditLog.entity_id == agent.id, KnowledgeAuditLog.action == "agent.sensitivity_updated"
        )
    )
    assert row is not None
    assert row.old_values == {"max_sensitivity_level": "internal"}
    assert row.new_values == {"max_sensitivity_level": "confidential"}
    assert (await audit_actions(kms_session, agent.id)).count("agent.sensitivity_updated") == 1


# --- Access rules -------------------------------------------------------------------------------


async def test_access_rule_create_then_update_is_audited(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)

    rule, created = await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.METADATA, source_id=source.id, reason="pilot"
    )
    assert created is True
    same, created_again = await agents.set_access_rule(
        kms_session, actor, agent.registry_key, AccessLevel.RETRIEVE, source_id=source.id
    )
    assert created_again is False and same.id == rule.id and same.access_level == "retrieve"
    assert await audit_actions(kms_session, rule.id) == ["agent_access.created", "agent_access.updated"]
    await kms_session.flush()
    updated = await kms_session.scalar(
        select(KnowledgeAuditLog).where(
            KnowledgeAuditLog.entity_id == rule.id, KnowledgeAuditLog.action == "agent_access.updated"
        )
    )
    assert updated is not None and updated.old_values["access_level"] == "metadata"
    assert updated.old_values["reason"] == "pilot"


async def test_access_rule_input_is_validated(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    key = agent.registry_key
    past = datetime.now(UTC) - timedelta(minutes=1)

    bad = [
        {},
        {"source_id": source.id, "document_id": document.id},
        {"source_id": source.id, "expires_at": past},
        {"source_id": uuid.uuid4()},
        {"document_id": uuid.uuid4()},
    ]
    for arguments in bad:
        with pytest.raises(InvalidInputError):
            await agents.set_access_rule(kms_session, actor, key, AccessLevel.RETRIEVE, **arguments)
    assert await agents.list_access_rules(kms_session, actor, key) == []


async def test_rules_of_another_agent_cannot_be_removed(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    first, second = await inactive_agent(kms_session), await inactive_agent(kms_session)
    source = await make_source(kms_session)
    rule, _ = await agents.set_access_rule(
        kms_session, actor, first.registry_key, AccessLevel.RETRIEVE, source_id=source.id
    )

    with pytest.raises(NotFoundError):
        await agents.delete_access_rule(kms_session, actor, second.registry_key, rule.id)
    assert await kms_session.get(KnowledgeAgentAccess, rule.id) is not None


async def test_unknown_agent_is_not_found(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session, ALL_PERMISSIONS)
    with pytest.raises(NotFoundError):
        await agents.get_agent(kms_session, actor, "no_such_agent")


# --- Role mappings ------------------------------------------------------------------------------


async def test_role_mappings_never_duplicate(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    coach = await role(kms_session, "coach")

    first, created = await agents.grant_role(
        kms_session, actor, agent.registry_key, str(coach.id), reason="coaches"
    )
    again, created_again = await agents.grant_role(kms_session, actor, agent.registry_key, "coach")
    assert created is True and created_again is False
    assert first.mapping.id == again.mapping.id
    assert first.mapping.granted_by_id == actor.id and first.mapping.reason == "coaches"
    assert (await audit_actions(kms_session, agent.id)).count("agent_role.granted") == 1

    await kms_session.commit()
    with pytest.raises(IntegrityError):
        kms_session.add(KnowledgeAgentRole(agent_id=agent.id, role_id=coach.id, reason="dup"))
        await kms_session.flush()
    await kms_session.rollback()


async def test_role_mapping_errors(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    with pytest.raises(NotFoundError):
        await agents.grant_role(kms_session, actor, agent.registry_key, "no_such_role")
    with pytest.raises(NotFoundError):
        await agents.grant_role(kms_session, actor, agent.registry_key, str(uuid.uuid4()))
    with pytest.raises(NotFoundError):
        await agents.revoke_role(kms_session, actor, agent.registry_key, "coach")  # not mapped


async def test_a_mapped_role_cannot_be_deleted(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    await agents.grant_role(kms_session, actor, agent.registry_key, "member")
    await kms_session.commit()
    with pytest.raises(IntegrityError):
        await kms_session.execute(text("DELETE FROM roles WHERE name = 'member'"))
    await kms_session.rollback()


# --- Agent use (D2, D7) -------------------------------------------------------------------------


async def test_agent_use_needs_an_explicit_role_mapping(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent, _ = await ready_agent(kms_session, actor)  # coach is mapped
    await agents.activate(kms_session, actor, agent.registry_key)
    key = agent.registry_key

    coach = await user_with_roles(kms_session, {"coach"})
    use = await authorize_agent_use(kms_session, coach, key)
    assert use.agent_id == agent.id and use.max_sensitivity_level == "internal"

    member = await user_with_roles(kms_session, {"member"})
    nobody = await user_with_roles(kms_session, set())
    no_read = await user_with_roles(kms_session, {"coach"}, frozenset())
    for user in (member, nobody, no_read):
        with pytest.raises(PermissionDeniedError):
            await authorize_agent_use(kms_session, user, key)
    with pytest.raises(PermissionDeniedError):
        await authorize_agent_use(kms_session, coach, "no_such_agent")


async def test_super_admin_has_no_implicit_agent_access(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent, _ = await ready_agent(kms_session, actor)
    await agents.activate(kms_session, actor, agent.registry_key)
    admin = await user_with_roles(kms_session, {"super_admin"}, ALL_PERMISSIONS)

    with pytest.raises(PermissionDeniedError):
        await authorize_agent_use(kms_session, admin, agent.registry_key)

    await agents.grant_role(kms_session, actor, agent.registry_key, "super_admin")
    assert (await authorize_agent_use(kms_session, admin, agent.registry_key)).agent_id == agent.id


async def test_inactive_agents_cannot_be_used(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent, _ = await ready_agent(kms_session, actor)
    coach = await user_with_roles(kms_session, {"coach"})

    with pytest.raises(PermissionDeniedError):  # mapped, but never activated
        await authorize_agent_use(kms_session, coach, agent.registry_key)
    await agents.activate(kms_session, actor, agent.registry_key)
    await authorize_agent_use(kms_session, coach, agent.registry_key)
    await agents.deactivate(kms_session, actor, agent.registry_key)
    with pytest.raises(PermissionDeniedError):
        await authorize_agent_use(kms_session, coach, agent.registry_key)


# --- Content access through administered rules -------------------------------------------------


async def chunk_ids(session: AsyncSession, agent_id: uuid.UUID) -> set[uuid.UUID]:
    return {chunk.id for chunk in (await session.scalars(retrievable_chunks(agent_id))).all()}


async def test_administered_rules_decide_content_access(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    agent = await inactive_agent(kms_session)
    key = agent.registry_key
    source = await make_source(kms_session)
    allowed_doc = await make_document(kms_session, source.id)
    other_doc = await make_document(kms_session, source.id)
    restricted_doc = await make_document(kms_session, source.id, sensitivity_level="restricted")
    unrelated = await make_source(kms_session)
    unrelated_doc = await make_document(kms_session, unrelated.id)
    _, allowed = await active_version(kms_session, actor, allowed_doc.id, "a")
    _, other = await active_version(kms_session, actor, other_doc.id, "b")
    _, restricted = await active_version(kms_session, actor, restricted_doc.id, "c")
    await active_version(kms_session, actor, unrelated_doc.id, "d")
    await agents.grant_role(kms_session, actor, key, "coach")
    await agents.set_access_rule(kms_session, actor, key, AccessLevel.RETRIEVE, source_id=source.id)
    await agents.set_sensitivity_ceiling(kms_session, actor, key, SensitivityLevel.RESTRICTED)

    assert await chunk_ids(kms_session, agent.id) == set()  # inactive: nothing
    await agents.activate(kms_session, actor, key)
    # Source rule: both ordinary documents; restricted needs its own document rule; unrelated source: no rule.
    assert await chunk_ids(kms_session, agent.id) == {c.id for c in allowed + other}

    # A document rule overrides the source rule, both ways.
    await agents.set_access_rule(kms_session, actor, key, AccessLevel.DENY, document_id=other_doc.id)
    expiry = datetime.now(UTC) + timedelta(hours=1)
    await agents.set_access_rule(
        kms_session, actor, key, AccessLevel.FULL, document_id=restricted_doc.id, expires_at=expiry
    )
    assert await chunk_ids(kms_session, agent.id) == {c.id for c in allowed + restricted}
    assert (await resolve_document_access(kms_session, agent.id, other_doc.id)).reason == "document_rule_deny"
    assert (await resolve_document_access(kms_session, agent.id, unrelated_doc.id)).reason == "no_rule"

    # An expired document rule no longer authorises (and does not fall back for restricted content).
    later = expiry + timedelta(seconds=1)
    later_ids = {c.id for c in (await kms_session.scalars(retrievable_chunks(agent.id, now=later))).all()}
    assert later_ids == {c.id for c in allowed}

    # The ceiling is never exceeded, whatever the rules say.
    await agents.set_sensitivity_ceiling(kms_session, actor, key, SensitivityLevel.INTERNAL)
    assert await chunk_ids(kms_session, agent.id) == {c.id for c in allowed}
    decision = await resolve_document_access(kms_session, agent.id, restricted_doc.id)
    assert decision.reason == "above_sensitivity_ceiling"

    # Removing the source rule falls back to default deny.
    (source_rule,) = [
        r for r in await agents.list_access_rules(kms_session, actor, key) if r.source_id == source.id
    ]
    await agents.delete_access_rule(kms_session, actor, key, source_rule.id)
    assert await chunk_ids(kms_session, agent.id) == set()
