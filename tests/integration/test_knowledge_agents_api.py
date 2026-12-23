"""Stage 3.8.2 Part B agent administration endpoints over HTTP (local *_test database only).

Users get real tokens through the Stage 2 login. ``owner`` holds agents.manage and
knowledge.approve; ``admin`` holds agents.manage only; ``coach`` holds knowledge.read only. The
approve-only actor is a ``member`` given knowledge.approve for the test (``reset_database``
restores the seeded role permissions before every test). Agents and sources are created by the
test; nothing is seeded and no real agent is touched.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ApiHelper
from tests.integration.kms_fixtures import make_agent, make_document, make_source

pytestmark = pytest.mark.postgres

AGENTS = "/api/v1/knowledge/agents"
HMAC_KEY = "api-test-hmac-key-0123456789abcdef-zz"
PREVIOUS_KEYS = "k0:api-test-previous-key-0123456789abcd"


@pytest.fixture
def aapi(make_api: Callable[..., ApiHelper]) -> ApiHelper:
    # model_copy does not validate: pass secrets as SecretStr, as Settings would hold them.
    return make_api(
        RETRIEVAL_AUDIT_HMAC_KEY=SecretStr(HMAC_KEY),
        RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=SecretStr(PREVIOUS_KEYS),
    )


def token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def approve_only_token(api: ApiHelper) -> str:
    api.scalar(
        "INSERT INTO role_permissions (id, role_id, permission_id) "
        "SELECT gen_random_uuid(), r.id, p.id FROM roles r, permissions p "
        "WHERE r.name = 'member' AND p.code = 'knowledge.approve' RETURNING id"
    )
    return token(api, "member")


def setup(api: ApiHelper) -> dict[str, str]:
    """An inactive agent (ceiling internal), a source and one of its documents."""

    async def _make(session: AsyncSession) -> dict[str, str]:
        agent = await make_agent(session, registry_key=f"test_{uuid.uuid4().hex[:8]}", is_active=False)
        source = await make_source(session)
        document = await make_document(session, source.id)
        await session.commit()
        return {
            "key": agent.registry_key,
            "agent": str(agent.id),
            "source": str(source.id),
            "document": str(document.id),
        }

    return api.run(_make)


def ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json() if response.content else None


def error(response: Any, status: int) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]


def actions(api: ApiHelper, entity_id: str | None = None) -> list[str]:
    async def _rows(session: AsyncSession) -> list[str]:
        where = "WHERE entity_id = :id " if entity_id else ""
        rows = await session.execute(
            text(f"SELECT action FROM knowledge_audit_logs {where}ORDER BY created_at, id"), {"id": entity_id}
        )
        return [r[0] for r in rows.all()]

    return api.run(_rows)


def agent_state(api: ApiHelper, agent_id: str) -> tuple[bool, str, int, int]:
    async def _state(session: AsyncSession) -> tuple[bool, str, int, int]:
        row = (
            await session.execute(
                text(
                    "SELECT a.is_active, a.max_sensitivity_level, "
                    "(SELECT count(*) FROM knowledge_agent_access WHERE agent_id = a.id), "
                    "(SELECT count(*) FROM knowledge_agent_roles WHERE agent_id = a.id) "
                    "FROM knowledge_agents a WHERE a.id = :id"
                ),
                {"id": agent_id},
            )
        ).one()
        return (row[0], row[1], row[2], row[3])

    return api.run(_state)


def role_id(api: ApiHelper, name: str) -> str:
    return str(api.scalar("SELECT id FROM roles WHERE name = :name", name=name))


def every_route(ctx: dict[str, str], coach_role: str) -> list[tuple[str, str, dict[str, Any] | None]]:
    base = f"{AGENTS}/{ctx['key']}"
    return [
        ("GET", AGENTS, None),
        ("GET", base, None),
        ("POST", f"{base}/activate", {}),
        ("POST", f"{base}/deactivate", {}),
        ("PUT", f"{base}/sensitivity-ceiling", {"max_sensitivity_level": "public"}),
        ("GET", f"{base}/access-rules", None),
        ("PUT", f"{base}/access-rules", {"source_id": ctx["source"], "access_level": "deny"}),
        ("DELETE", f"{base}/access-rules/{uuid.uuid4()}", None),
        ("GET", f"{base}/roles", None),
        ("PUT", f"{base}/roles/{coach_role}", {}),
        ("DELETE", f"{base}/roles/{coach_role}", None),
    ]


def test_routes_need_authentication(aapi: ApiHelper) -> None:
    ctx = setup(aapi)
    for method, path, body in every_route(ctx, role_id(aapi, "coach")):
        response = aapi.client.request(method, path, json=body)
        assert response.status_code == 401, (method, path)


@pytest.mark.parametrize("who", ["coach", "approve_only"])
def test_users_without_agents_manage_are_refused_everywhere(aapi: ApiHelper, who: str) -> None:
    caller = approve_only_token(aapi) if who == "approve_only" else token(aapi, "coach")
    ctx = setup(aapi)
    for method, path, body in every_route(ctx, role_id(aapi, "coach")):
        response = aapi.send(method, path, caller, json=body)
        assert error(response, 403)["code"] == "permission_denied", (method, path)
    assert agent_state(aapi, ctx["agent"]) == (False, "internal", 0, 0)
    assert actions(aapi) == []


def test_agents_manage_alone_cannot_widen_access(aapi: ApiHelper) -> None:
    admin = token(aapi, "admin")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"
    coach = role_id(aapi, "coach")

    refused = [
        ("POST", f"{base}/activate", {}),
        ("PUT", f"{base}/sensitivity-ceiling", {"max_sensitivity_level": "confidential"}),
        ("PUT", f"{base}/roles/{coach}", {}),
        *(
            ("PUT", f"{base}/access-rules", {"source_id": ctx["source"], "access_level": level})
            for level in ("metadata", "retrieve", "full")
        ),
    ]
    for method, path, body in refused:
        assert error(aapi.send(method, path, admin, json=body), 403)["code"] == "permission_denied", path
    assert agent_state(aapi, ctx["agent"]) == (False, "internal", 0, 0)
    assert actions(aapi) == []

    # Narrowing needs agents.manage only.
    ok(aapi.get(base, admin))
    ok(aapi.send("PUT", f"{base}/sensitivity-ceiling", admin, json={"max_sensitivity_level": "public"}))
    rule = ok(
        aapi.send(
            "PUT", f"{base}/access-rules", admin, json={"source_id": ctx["source"], "access_level": "deny"}
        ),
        201,
    )
    assert rule["access_level"] == "deny" and rule["is_allowed"] is False
    ok(aapi.send("DELETE", f"{base}/access-rules/{rule['id']}", admin), 204)
    ok(aapi.send("POST", f"{base}/deactivate", admin, json={}))  # already inactive: unchanged
    assert actions(aapi, ctx["agent"]) == ["agent.sensitivity_updated"]
    assert actions(aapi, rule["id"]) == ["agent_access.created", "agent_access.deleted"]


def test_activation_is_refused_with_every_unmet_prerequisite(aapi: ApiHelper) -> None:
    owner = token(aapi, "owner")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"

    detail = ok(aapi.get(base, owner))
    assert detail["activation_prerequisites_met"] is False
    assert detail["activation_problems"] == ["no_role_mapping", "no_access_rule", "no_content_rule"]

    body = error(aapi.send("POST", f"{base}/activate", owner, json={"reason": "try"}), 409)
    assert body["code"] == "activation_prerequisites_not_met"
    assert [d["field"] for d in body["details"]] == ["no_role_mapping", "no_access_rule", "no_content_rule"]
    assert agent_state(aapi, ctx["agent"]) == (False, "internal", 0, 0)
    assert actions(aapi, ctx["agent"]) == ["agent.activation_refused"]

    # Metadata alone is not enough.
    ok(aapi.send("PUT", f"{base}/roles/coach", owner, json={}), 201)
    ok(
        aapi.send(
            "PUT",
            f"{base}/access-rules",
            owner,
            json={"source_id": ctx["source"], "access_level": "metadata"},
        ),
        201,
    )
    body = error(aapi.send("POST", f"{base}/activate", owner), 409)
    assert [d["field"] for d in body["details"]] == ["no_content_rule"]
    assert agent_state(aapi, ctx["agent"])[0] is False


def test_owner_configures_and_activates_an_agent(aapi: ApiHelper) -> None:
    owner = token(aapi, "owner")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"
    coach = role_id(aapi, "coach")

    mapping = ok(aapi.send("PUT", f"{base}/roles/{coach}", owner, json={"reason": "coaches use it"}), 201)
    assert mapping["role"] == {"id": coach, "name": "coach"} and mapping["reason"] == "coaches use it"
    ok(aapi.send("PUT", f"{base}/roles/coach", owner), 200)  # by name, already mapped: unchanged
    assert [r["role"]["name"] for r in ok(aapi.get(f"{base}/roles", owner))] == ["coach"]

    expires = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    rule = ok(
        aapi.send(
            "PUT",
            f"{base}/access-rules",
            owner,
            json={
                "source_id": ctx["source"],
                "access_level": "retrieve",
                "reason": "pilot",
                "expires_at": expires,
            },
        ),
        201,
    )
    replaced = ok(
        aapi.send(
            "PUT", f"{base}/access-rules", owner, json={"source_id": ctx["source"], "access_level": "full"}
        ),
        200,
    )
    assert (
        replaced["id"] == rule["id"] and replaced["access_level"] == "full" and replaced["expires_at"] is None
    )
    doc_rule = ok(
        aapi.send(
            "PUT",
            f"{base}/access-rules",
            owner,
            json={"document_id": ctx["document"], "access_level": "deny"},
        ),
        201,
    )
    assert {r["id"] for r in ok(aapi.get(f"{base}/access-rules", owner))} == {rule["id"], doc_rule["id"]}

    ok(aapi.send("PUT", f"{base}/sensitivity-ceiling", owner, json={"max_sensitivity_level": "confidential"}))
    detail = ok(aapi.get(base, owner))
    assert detail["activation_prerequisites_met"] is True and detail["access_rule_count"] == 2
    assert detail["roles"] == [{"id": coach, "name": "coach"}]

    active = ok(aapi.send("POST", f"{base}/activate", owner, json={"reason": "owner sign-off"}))
    assert active["is_active"] is True and active["activation_problems"] == []
    ok(aapi.send("POST", f"{base}/activate", owner))  # already active: unchanged
    assert [a["registry_key"] for a in ok(aapi.get(AGENTS, owner))] == [ctx["key"]]

    ok(aapi.send("POST", f"{base}/deactivate", owner, json={"reason": "pause"}))
    ok(aapi.send("DELETE", f"{base}/roles/{coach}", owner), 204)
    error(aapi.send("DELETE", f"{base}/roles/{coach}", owner), 404)
    ok(aapi.send("DELETE", f"{base}/access-rules/{rule['id']}", owner), 204)
    error(aapi.send("DELETE", f"{base}/access-rules/{rule['id']}", owner), 404)

    assert actions(aapi, ctx["agent"]) == [
        "agent_role.granted",
        "agent.sensitivity_updated",
        "agent.activated",
        "agent.deactivated",
        "agent_role.revoked",
    ]
    assert actions(aapi, rule["id"]) == [
        "agent_access.created",
        "agent_access.updated",
        "agent_access.deleted",
    ]
    assert agent_state(aapi, ctx["agent"]) == (False, "confidential", 1, 0)


def test_audit_rows_identify_actor_agent_and_change(aapi: ApiHelper) -> None:
    email = f"owner-{uuid.uuid4().hex[:6]}@example.com"
    owner_id = str(aapi.create_user(email, roles=["owner"]).id)
    owner = aapi.login_token(email)
    ctx = setup(aapi)
    ok(aapi.send("PUT", f"{AGENTS}/{ctx['key']}/roles/coach", owner, json={"reason": "why"}), 201)

    async def _row(session: AsyncSession) -> Any:
        return (
            await session.execute(
                text(
                    "SELECT actor_id::text, entity_type, entity_id::text, new_values "
                    "FROM knowledge_audit_logs "
                    "WHERE action = 'agent_role.granted'"
                )
            )
        ).one()

    actor, entity_type, entity, new_values = aapi.run(_row)
    assert (actor, entity_type, entity) == (owner_id, "agent", ctx["agent"])
    assert new_values == {"role_id": role_id(aapi, "coach"), "role": "coach", "reason": "why"}


def test_validation_errors(aapi: ApiHelper) -> None:
    owner = token(aapi, "owner")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    naive = datetime.now().replace(tzinfo=None).isoformat()

    bad_rules = [
        {"source_id": ctx["source"], "access_level": "everything"},
        {"source_id": ctx["source"], "document_id": ctx["document"], "access_level": "retrieve"},
        {"access_level": "retrieve"},
        {"source_id": ctx["source"], "access_level": "retrieve", "expires_at": past},
        {"source_id": ctx["source"], "access_level": "retrieve", "expires_at": naive},
        {"source_id": str(uuid.uuid4()), "access_level": "retrieve"},
        {"document_id": str(uuid.uuid4()), "access_level": "retrieve"},
        {"source_id": ctx["source"], "access_level": "retrieve", "is_allowed": True},  # unknown field
    ]
    for body in bad_rules:
        assert (
            error(aapi.send("PUT", f"{base}/access-rules", owner, json=body), 422)["code"]
            == "validation_error"
        ), body
    for body in ({"max_sensitivity_level": "top_secret"}, {}):
        error(aapi.send("PUT", f"{base}/sensitivity-ceiling", owner, json=body), 422)
    error(aapi.send("DELETE", f"{base}/access-rules/not-a-uuid", owner), 422)
    assert agent_state(aapi, ctx["agent"]) == (False, "internal", 0, 0)
    assert actions(aapi) == []


def test_unknown_agent_rule_and_role_are_404(aapi: ApiHelper) -> None:
    owner = token(aapi, "owner")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"
    for method, path in [
        ("GET", f"{AGENTS}/no_such_agent"),
        ("POST", f"{AGENTS}/no_such_agent/activate"),
        ("GET", f"{AGENTS}/no_such_agent/roles"),
        ("PUT", f"{base}/roles/no_such_role"),
        ("PUT", f"{base}/roles/{uuid.uuid4()}"),
        ("DELETE", f"{base}/roles/coach"),
        ("DELETE", f"{base}/access-rules/{uuid.uuid4()}"),
    ]:
        assert error(aapi.send(method, path, owner, json={}), 404)["code"] == "not_found", path


def test_super_admin_can_administer_but_gets_no_mapping(aapi: ApiHelper) -> None:
    admin = token(aapi, "super_admin")
    ctx = setup(aapi)
    detail = ok(aapi.get(f"{AGENTS}/{ctx['key']}", admin))
    assert detail["roles"] == [] and "no_role_mapping" in detail["activation_problems"]
    error(aapi.send("POST", f"{AGENTS}/{ctx['key']}/activate", admin), 409)


def test_responses_and_logs_never_contain_secrets(aapi: ApiHelper, caplog: pytest.LogCaptureFixture) -> None:
    owner = token(aapi, "owner")
    ctx = setup(aapi)
    base = f"{AGENTS}/{ctx['key']}"
    responses = [
        aapi.get(AGENTS, owner),
        aapi.get(base, owner),
        aapi.send("PUT", f"{base}/roles/coach", owner),
        aapi.send(
            "PUT", f"{base}/access-rules", owner, json={"source_id": ctx["source"], "access_level": "full"}
        ),
        aapi.send("POST", f"{base}/activate", owner),
        aapi.get(f"{base}/access-rules", owner),
        aapi.get(f"{base}/roles", owner),
        aapi.send("POST", f"{base}/deactivate", owner),
        aapi.client.get("/api/v1/openapi.json"),
        aapi.client.get("/openapi.json"),
    ]
    secret_parts = [HMAC_KEY, PREVIOUS_KEYS.split(":", 1)[1]]
    for response in responses:
        for secret in secret_parts:
            assert secret not in response.text
            assert secret not in str(response.headers)
    for secret in secret_parts:
        assert secret not in caplog.text
    body = responses[1].json()
    assert "password" not in str(body).lower() and "hmac" not in str(body).lower()
