"""Stage 3.8.6 ``POST /knowledge/agents`` over HTTP (local *_test database only).

A new agent is always inactive, ``public``, without access rules or role mappings; creating it
needs ``agents.manage`` only (it reaches nothing). Existing agents are never changed: a code or
registry key already in use is a 409. Every creation is audited (``agent.created``); refused
requests write nothing. Users get real tokens through the Stage 2 login; ``admin`` holds
agents.manage only, ``owner`` agents.manage and knowledge.approve, ``coach`` knowledge.read only.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.knowledge.agents as agents_module
from app.core.exceptions import PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.knowledge.agent_policy import authorize_agent_use
from app.modules.users.permissions import Permissions
from tests.helpers import ApiHelper
from tests.integration.kms_fixtures import make_agent

pytestmark = pytest.mark.postgres

AGENTS = "/api/v1/knowledge/agents"


@pytest.fixture
def api(make_api: Callable[..., ApiHelper]) -> ApiHelper:
    return make_api()


def token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def approve_only_token(api: ApiHelper) -> str:
    """A member given knowledge.approve (reset_database restores seeded permissions per test)."""
    api.scalar(
        "INSERT INTO role_permissions (id, role_id, permission_id) "
        "SELECT gen_random_uuid(), r.id, p.id FROM roles r, permissions p "
        "WHERE r.name = 'member' AND p.code = 'knowledge.approve' RETURNING id"
    )
    return token(api, "member")


def body(**overrides: Any) -> dict[str, Any]:
    suffix = uuid.uuid4().hex[:6]
    return {
        "agent_code": f"EVAL_{suffix.upper()}",
        "registry_key": f"eval_{suffix}",
        "name": "Retrieval Evaluation (benchmark only)",
        "description": "Evaluation-only agent. Not user-facing.",
        "metadata": {"purpose": "evaluation", "benchmark_only": True, "stage": "3.8.6"},
        "reason": "Stage 3.8.6 benchmark setup",
    } | overrides


def rows(api: ApiHelper, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    async def _rows(session: AsyncSession) -> list[tuple[Any, ...]]:
        return [tuple(r) for r in (await session.execute(text(sql), params)).all()]

    return api.run(_rows)


def agents_table(api: ApiHelper) -> list[tuple[Any, ...]]:
    return rows(
        api,
        "SELECT id, agent_code, registry_key, name, description, is_active, max_sensitivity_level, "
        "created_by_id, updated_by_id, metadata::text, created_at, updated_at "
        "FROM knowledge_agents ORDER BY id",
    )


def audit(api: ApiHelper) -> list[tuple[Any, ...]]:
    found = rows(
        api,
        "SELECT action, entity_id::text, actor_id::text, coalesce(new_values, '{}'::jsonb)::text "
        "FROM knowledge_audit_logs ORDER BY created_at, id",
    )
    return [(a, e, u, json.loads(v)) for a, e, u, v in found]


def existing_agent(api: ApiHelper, **overrides: Any) -> dict[str, str]:
    async def _make(session: AsyncSession) -> dict[str, str]:
        agent = await make_agent(session, **({"registry_key": f"test_{uuid.uuid4().hex[:8]}"} | overrides))
        await session.commit()
        return {"id": str(agent.id), "code": agent.agent_code, "key": agent.registry_key}

    return api.run(_make)


def test_create_needs_authentication(api: ApiHelper) -> None:
    assert api.client.post(AGENTS, json=body()).status_code == 401
    assert agents_table(api) == [] and audit(api) == []


@pytest.mark.parametrize("who", ["coach", "member", "approve_only"])
def test_create_needs_agents_manage(api: ApiHelper, who: str) -> None:
    caller = approve_only_token(api) if who == "approve_only" else token(api, who)
    response = api.send("POST", AGENTS, caller, json=body())
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_denied"
    assert agents_table(api) == [] and audit(api) == []


def test_agents_manage_creates_an_inactive_public_agent_without_access(api: ApiHelper) -> None:
    admin = token(api, "admin")  # agents.manage only, no knowledge.approve
    admin_id = str(
        api.scalar(
            "SELECT u.id FROM users u JOIN user_roles ur ON ur.user_id = u.id "
            "JOIN roles r ON r.id = ur.role_id WHERE r.name = 'admin'"
        )
    )
    request = body()

    response = api.send("POST", AGENTS, admin, json=request)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["agent_code"] == request["agent_code"]
    assert created["registry_key"] == request["registry_key"]
    assert created["name"] == request["name"] and created["description"] == request["description"]
    assert created["is_active"] is False
    assert created["max_sensitivity_level"] == "public"
    assert created["access_rule_count"] == 0 and created["roles"] == []
    assert created["activation_prerequisites_met"] is False
    assert created["activation_problems"] == ["no_role_mapping", "no_access_rule", "no_content_rule"]

    [row] = agents_table(api)
    assert str(row[0]) == created["id"]
    assert row[5] is False and row[6] == "public"
    assert str(row[7]) == admin_id and str(row[8]) == admin_id
    assert '"benchmark_only": true' in row[9]
    assert rows(api, "SELECT count(*) FROM knowledge_agent_access")[0][0] == 0
    assert rows(api, "SELECT count(*) FROM knowledge_agent_roles")[0][0] == 0

    [(action, entity, actor, values)] = audit(api)
    assert (action, entity, actor) == ("agent.created", created["id"], admin_id)
    assert values["is_active"] is False and values["max_sensitivity_level"] == "public"
    assert values["registry_key"] == request["registry_key"] and values["reason"] == request["reason"]
    assert values["metadata"] == request["metadata"]

    detail = api.get(f"{AGENTS}/{request['registry_key']}", admin)
    assert detail.status_code == 200 and detail.json()["id"] == created["id"]


def test_minimal_body_and_whitespace_are_normalised(api: ApiHelper) -> None:
    admin = token(api, "admin")
    response = api.send(
        "POST", AGENTS, admin, json={"agent_code": "EVAL_MIN", "registry_key": "eval_min", "name": "  Eval  "}
    )
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Eval" and response.json()["description"] == ""
    assert "reason" not in audit(api)[0][3]


@pytest.mark.parametrize(
    "extra",
    [
        {"is_active": True},
        {"is_active": False},
        {"max_sensitivity_level": "internal"},
        {"max_sensitivity_level": "public"},
        {"id": str(uuid.uuid4())},
        {"roles": ["member"]},
        {"access_rules": []},
        {"created_by_id": str(uuid.uuid4())},
        {"sensitivity_ceiling": "restricted"},
        {"active": True},
        {"enabled": True},
        {"role_mappings": [{"role": "member"}]},
        {"document_access_rules": [{"document_id": str(uuid.uuid4()), "access_level": "full"}]},
        {"source_access_rules": [{"source_id": str(uuid.uuid4()), "access_level": "retrieve"}]},
        {"permissions": ["knowledge.approve"]},
    ],
)
def test_activation_ceiling_and_grants_cannot_be_set_at_creation(
    api: ApiHelper, extra: dict[str, Any]
) -> None:
    owner = token(api, "owner")  # even a full approver cannot create an active or widened agent
    response = api.send("POST", AGENTS, owner, json=body(**extra))
    assert response.status_code == 422, response.text
    assert agents_table(api) == [] and audit(api) == []


@pytest.mark.parametrize(
    "override",
    [
        {"agent_code": "eval_lower"},
        {"agent_code": "E"},
        {"agent_code": "1EVAL"},
        {"agent_code": "EVAL-X"},
        {"agent_code": "E" * 33},
        {"registry_key": "Eval"},
        {"registry_key": "e"},
        {"registry_key": "eval-x"},
        {"registry_key": "1eval"},
        {"registry_key": "e" * 50},
        {"registry_key": "eval key"},
        {"name": "   "},
        {"name": "n" * 101},
        {"description": "d" * 2001},
        {"metadata": {"Bad-Key": "x"}},
        {"metadata": {"nested": {"a": 1}}},
        {"metadata": {"list": [1, 2]}},
        {"metadata": {"long": "v" * 201}},
        {"metadata": {f"k{i}": i for i in range(21)}},
        {"reason": "r" * 2001},
        {"agent_code": None},
    ],
)
def test_invalid_input_is_rejected(api: ApiHelper, override: dict[str, Any]) -> None:
    admin = token(api, "admin")
    response = api.send("POST", AGENTS, admin, json=body(**override))
    assert response.status_code == 422, response.text
    assert agents_table(api) == [] and audit(api) == []


@pytest.mark.parametrize("clash", ["code", "key", "both"])
def test_existing_agents_are_never_changed(api: ApiHelper, clash: str) -> None:
    existing = existing_agent(api, is_active=True, max_sensitivity_level="confidential")
    before = agents_table(api)
    admin = token(api, "admin")
    request = body()
    if clash in ("code", "both"):
        request["agent_code"] = existing["code"]
    if clash in ("key", "both"):
        request["registry_key"] = existing["key"]

    response = api.send("POST", AGENTS, admin, json=request)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"
    assert agents_table(api) == before
    assert audit(api) == []


def test_creating_twice_conflicts_and_keeps_the_first(api: ApiHelper) -> None:
    admin = token(api, "admin")
    request = body()
    assert api.send("POST", AGENTS, admin, json=request).status_code == 201
    first = agents_table(api)
    again = api.send("POST", AGENTS, admin, json=request | {"name": "Other"})
    assert again.status_code == 409, again.text
    assert agents_table(api) == first
    assert [a[0] for a in audit(api)] == ["agent.created"]


def test_other_agents_are_untouched_by_a_creation(api: ApiHelper) -> None:
    for _ in range(3):
        existing_agent(api)
    before = agents_table(api)
    admin = token(api, "admin")
    assert api.send("POST", AGENTS, admin, json=body()).status_code == 201
    after = agents_table(api)
    assert len(after) == len(before) + 1
    assert [r for r in after if r in before] == before


def test_a_new_agent_can_neither_be_activated_nor_used(api: ApiHelper) -> None:
    owner = token(api, "owner")
    request = body()
    created = api.send("POST", AGENTS, owner, json=request).json()

    refused = api.send("POST", f"{AGENTS}/{request['registry_key']}/activate", owner, json={})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "activation_prerequisites_not_met"
    assert [r[5] for r in agents_table(api)] == [False]
    assert [a[0] for a in audit(api)] == ["agent.created", "agent.activation_refused"]

    async def _use(session: AsyncSession) -> bool:
        user = AuthenticatedUser(
            id=uuid.uuid4(),
            email="reader@example.com",
            first_name="R",
            last_name="U",
            is_verified=True,
            last_login_at=None,
            roles=frozenset({"member", "super_admin"}),
            permissions=frozenset(str(p) for p in Permissions),
            session_id=uuid.uuid4(),
        )
        try:
            await authorize_agent_use(session, user, request["registry_key"])
        except PermissionDeniedError:
            return False
        return True

    assert api.run(_use) is False  # inactive and unmapped: nobody may use it, super_admin included
    assert created["is_active"] is False


@pytest.mark.parametrize("missing", ["agent_code", "registry_key", "name", "all"])
def test_missing_required_fields_are_rejected(api: ApiHelper, missing: str) -> None:
    admin = token(api, "admin")
    request = {} if missing == "all" else {k: v for k, v in body().items() if k != missing}
    response = api.send("POST", AGENTS, admin, json=request)
    assert response.status_code == 422, response.text
    assert agents_table(api) == [] and audit(api) == []


def test_super_admin_has_no_implicit_bypass(api: ApiHelper) -> None:
    """Creation is decided by the agents.manage permission, never by the role name (D7)."""
    api.scalar(
        "DELETE FROM role_permissions rp USING roles r, permissions p "
        "WHERE rp.role_id = r.id AND rp.permission_id = p.id "
        "AND r.name = 'super_admin' AND p.code = 'agents.manage' RETURNING rp.id"
    )
    without = token(api, "super_admin")
    response = api.send("POST", AGENTS, without, json=body())
    assert response.status_code == 403, response.text
    assert agents_table(api) == [] and audit(api) == []


def test_super_admin_creates_through_its_permission(api: ApiHelper) -> None:
    caller = token(api, "super_admin")  # seeded with agents.manage
    response = api.send("POST", AGENTS, caller, json=body())
    assert response.status_code == 201, response.text
    assert response.json()["is_active"] is False and response.json()["max_sensitivity_level"] == "public"


@pytest.mark.parametrize("failure", ["database", "exception"])
def test_audit_failure_rolls_back_the_creation(
    api: ApiHelper, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """The agent and its audit row are written in one transaction: no audit row, no agent."""
    original = agents_module.record_knowledge_event

    def broken_audit(session: AsyncSession, action: str, *args: Any, **kwargs: Any) -> None:
        if failure == "exception":
            raise RuntimeError("audit store unavailable")
        # An action that breaks the audit table's CHECK constraint: fails when the row is written.
        original(session, "Invalid Action", *args, **kwargs)

    monkeypatch.setattr(agents_module, "record_knowledge_event", broken_audit)
    admin = token(api, "admin")
    try:
        response = api.send("POST", AGENTS, admin, json=body())
        status = response.status_code
    except Exception:  # noqa: BLE001 - the test client may re-raise the server error
        status = 500
    assert status >= 400 and status != 201
    monkeypatch.setattr(agents_module, "record_knowledge_event", original)
    assert agents_table(api) == []
    assert audit(api) == []
