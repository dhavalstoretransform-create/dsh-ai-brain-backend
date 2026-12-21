"""User management, RBAC and escalation rules against the local PostgreSQL test database."""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.users.permissions import Permissions
from app.modules.users.schemas import UserStatusUpdate
from app.modules.users.service import set_user_status
from tests.helpers import PASSWORD, ApiHelper

pytestmark = pytest.mark.postgres


def _new_user(**overrides: object) -> dict[str, object]:
    return {
        "email": f"new-{uuid.uuid4().hex[:8]}@example.com",
        "password": "a-long-enough-passphrase",
        "first_name": "New",
        "last_name": "Person",
        **overrides,
    }


def _token(api: ApiHelper, email: str, roles: list[str]) -> str:
    api.create_user(email, roles=roles)
    return api.login_token(email)


# --- Registration is admin-only --------------------------------------------------------------


def test_registration_requires_authentication(api: ApiHelper) -> None:
    assert api.client.post("/api/v1/auth/register", json=_new_user()).status_code == 401


def test_members_cannot_register_users(api: ApiHelper) -> None:
    token = _token(api, "member@example.com", ["member"])

    assert api.send("POST", "/api/v1/auth/register", token, json=_new_user()).status_code == 403


def test_admin_can_register_a_member(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    response = api.send("POST", "/api/v1/auth/register", token, json=_new_user())

    assert response.status_code == 201
    body = response.json()
    assert body["roles"] == ["member"]
    assert "password" not in response.text and "password_hash" not in body
    assert ["users.created", "users.roles_assigned"] == [e for e, _ in api.audit_events()][-2:]


# --- Role assignment cannot escalate privileges ------------------------------------------------


def test_admin_cannot_create_a_super_admin_or_owner(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    for role in ("super_admin", "owner"):
        response = api.send("POST", "/api/v1/users", token, json=_new_user(roles=[role]))
        assert response.status_code == 403, role


def test_owner_can_create_an_admin_but_not_a_super_admin(api: ApiHelper) -> None:
    token = _token(api, "owner@example.com", ["owner"])

    assert api.send("POST", "/api/v1/users", token, json=_new_user(roles=["admin"])).status_code == 201
    assert api.send("POST", "/api/v1/users", token, json=_new_user(roles=["super_admin"])).status_code == 403


def test_admin_cannot_manage_an_owner(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])
    owner = api.create_user("owner@example.com", roles=["owner"])

    edit = api.send("PATCH", f"/api/v1/users/{owner.id}", token, json={"first_name": "Changed"})
    deactivate = api.send("PATCH", f"/api/v1/users/{owner.id}/status", token, json={"is_active": False})

    assert edit.status_code == deactivate.status_code == 403


def test_users_cannot_change_their_own_roles_or_status(api: ApiHelper) -> None:
    admin = api.create_user("admin@example.com", roles=["admin"])
    token = api.login_token("admin@example.com")

    roles = api.send("PATCH", f"/api/v1/users/{admin.id}", token, json={"roles": ["admin", "coach"]})
    status = api.send("PATCH", f"/api/v1/users/{admin.id}/status", token, json={"is_active": False})
    name = api.send("PATCH", f"/api/v1/users/{admin.id}", token, json={"first_name": "Renamed"})

    assert roles.status_code == status.status_code == 403
    assert name.status_code == 200


def test_unknown_roles_and_unexpected_fields_are_rejected(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    unknown = api.send("POST", "/api/v1/users", token, json=_new_user(roles=["wizard"]))
    extra = api.send("POST", "/api/v1/users", token, json=_new_user(is_active=False))
    weak = api.send("POST", "/api/v1/users", token, json=_new_user(password="short"))

    assert unknown.status_code == extra.status_code == weak.status_code == 422


def test_duplicate_email_is_a_conflict(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    response = api.send("POST", "/api/v1/users", token, json=_new_user(email="ADMIN@example.com"))

    assert response.status_code == 409


# --- Listing and reading -------------------------------------------------------------------------


def test_list_users_is_paginated_and_searchable(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])
    for i in range(4):
        api.create_user(f"coach{i}@example.com", roles=["coach"])

    first = api.get("/api/v1/users", token, params={"page": 1, "page_size": 2}).json()
    search = api.get("/api/v1/users", token, params={"search": "coach"}).json()
    no_wildcards = api.get("/api/v1/users", token, params={"search": "%"}).json()

    assert first["total"] == 5 and first["page_size"] == 2 and len(first["items"]) == 2
    assert search["total"] == 4
    assert no_wildcards["total"] == 0  # "%" is matched literally, not as a wildcard
    assert all("password_hash" not in item for item in first["items"])


def test_member_cannot_list_or_read_users(api: ApiHelper) -> None:
    member = api.create_user("member@example.com")
    token = api.login_token("member@example.com")

    assert api.get("/api/v1/users", token).status_code == 403
    assert api.get(f"/api/v1/users/{member.id}", token).status_code == 403


def test_get_unknown_user_is_404(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    assert api.get(f"/api/v1/users/{uuid.uuid4()}", token).status_code == 404


# --- Updating roles and status ------------------------------------------------------------------


def test_role_change_applies_on_the_next_request(api: ApiHelper) -> None:
    admin_token = _token(api, "admin@example.com", ["admin"])
    coach = api.create_user("coach@example.com", roles=["coach"])
    coach_token = api.login_token("coach@example.com")
    assert api.get("/api/v1/users", coach_token).status_code == 403

    response = api.send("PATCH", f"/api/v1/users/{coach.id}", admin_token, json={"roles": ["admin"]})

    assert response.status_code == 200 and response.json()["roles"] == ["admin"]
    assert api.get("/api/v1/users", coach_token).status_code == 200  # same token, new permissions
    roles_event = [d for e, d in api.audit_events() if e == "users.roles_assigned"][-1]
    assert roles_event == {"added": ["admin"], "removed": ["coach"]}


def test_deactivation_revokes_sessions_and_is_audited(api: ApiHelper) -> None:
    admin_token = _token(api, "admin@example.com", ["admin"])
    member = api.create_user("member@example.com")
    member_token = api.login_token("member@example.com")

    off = api.send("PATCH", f"/api/v1/users/{member.id}/status", admin_token, json={"is_active": False})

    assert off.status_code == 200 and off.json()["is_active"] is False
    assert api.get("/api/v1/auth/me", member_token).status_code == 401
    assert api.login("member@example.com", PASSWORD).status_code == 401
    events = dict(api.audit_events())
    assert events["users.deactivated"] == {"revoked_sessions": 1}

    on = api.send("PATCH", f"/api/v1/users/{member.id}/status", admin_token, json={"is_active": True})
    assert on.json()["is_active"] is True
    assert api.login("member@example.com", PASSWORD).status_code == 200


def test_last_active_super_admin_cannot_be_deactivated(api: ApiHelper) -> None:
    only_admin = api.create_user("root@example.com", roles=["super_admin"])
    # An actor with every permission who is not that user (the API never produces one, which
    # is why this guard is defence in depth: it is exercised through the service directly).
    actor = AuthenticatedUser(
        id=api.create_user("system@example.com").id,  # real row: audit entries reference it
        email="system@example.com",
        first_name="S",
        last_name="Y",
        is_verified=True,
        last_login_at=None,
        roles=frozenset(),
        permissions=frozenset(Permissions),
        session_id=uuid.uuid4(),
    )

    async def _deactivate(session: AsyncSession) -> None:
        await set_user_status(
            session,
            actor=actor,
            user_id=only_admin.id,
            data=UserStatusUpdate(is_active=False),
            client=ClientInfo("127.0.0.1", None),
        )

    with pytest.raises(ConflictError):
        api.run(_deactivate)

    api.create_user("root2@example.com", roles=["super_admin"])
    api.run(_deactivate)  # a second active super admin exists: now allowed
    assert api.scalar("SELECT is_active FROM users WHERE id = :id", id=only_admin.id) is False


# --- Roles and permissions ------------------------------------------------------------------------


def test_roles_are_listed_from_the_database(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    roles = {r["name"]: r for r in api.get("/api/v1/roles", token).json()}

    assert set(roles) == {"super_admin", "owner", "admin", "coach", "member"}
    assert "system.manage" in roles["super_admin"]["permissions"]
    assert "system.manage" not in roles["owner"]["permissions"]


def test_owner_can_change_a_lower_roles_permissions_and_it_is_audited(api: ApiHelper) -> None:
    token = _token(api, "owner@example.com", ["owner"])

    response = api.send(
        "PUT",
        "/api/v1/roles/coach/permissions",
        token,
        json={"permissions": ["knowledge.read", "knowledge.manage"]},
    )

    assert response.status_code == 200
    assert response.json()["permissions"] == ["knowledge.manage", "knowledge.read"]
    event = [d for e, d in api.audit_events() if e == "roles.permissions_changed"][-1]
    assert event == {"role": "coach", "added": ["knowledge.manage"], "removed": []}


@pytest.mark.parametrize(
    ("role", "permissions"),
    [
        ("coach", ["knowledge.read", "system.manage"]),  # owner does not hold system.manage
        ("super_admin", ["knowledge.read"]),  # super_admin is fixed
        ("owner", ["knowledge.read"]),  # cannot edit a role you hold
    ],
)
def test_role_permission_changes_cannot_escalate(api: ApiHelper, role: str, permissions: list[str]) -> None:
    token = _token(api, "owner@example.com", ["owner"])

    response = api.send("PUT", f"/api/v1/roles/{role}/permissions", token, json={"permissions": permissions})

    assert response.status_code == 403


def test_admin_without_roles_manage_cannot_change_role_permissions(api: ApiHelper) -> None:
    token = _token(api, "admin@example.com", ["admin"])

    response = api.send("PUT", "/api/v1/roles/coach/permissions", token, json={"permissions": []})

    assert response.status_code == 403
