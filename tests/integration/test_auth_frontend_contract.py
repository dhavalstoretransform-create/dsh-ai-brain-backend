"""Authentication behaviour the React frontend depends on, plus security cases not covered in
test_auth.py: the response contract, the RBAC matrix for every seeded role, concurrent
refreshes, session fixation, user-id manipulation and endpoint-level token tampering.

Runs against the local *_test database only (see tests/conftest.py).
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest

from app.core.security import create_access_token
from tests.helpers import CSRF_HEADERS, ORIGIN, PASSWORD, ApiHelper

pytestmark = pytest.mark.postgres

# Must match `SessionUser` and `TokenResponse` in the frontend (src/services/auth-session.ts).
FRONTEND_USER_FIELDS = {
    "id",
    "email",
    "first_name",
    "last_name",
    "is_verified",
    "last_login_at",
    "roles",
    "permissions",
}
FRONTEND_TOKEN_FIELDS = {"access_token", "token_type", "expires_in", "user"}

ROLES = ["super_admin", "owner", "admin", "member", "coach"]


def _session_id(api: ApiHelper, user_id: uuid.UUID) -> uuid.UUID:
    return uuid.UUID(
        api.scalar(
            "SELECT family_id::text FROM refresh_tokens WHERE user_id = :u AND revoked_at IS NULL LIMIT 1",
            u=user_id,
        )
    )


def _assert_error_envelope(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert error["request_id"] == response.headers["x-request-id"]


# --- Response contract --------------------------------------------------------------------


def test_login_and_refresh_return_exactly_the_shape_the_frontend_reads(api: ApiHelper) -> None:
    api.create_user("member@example.com")

    login = api.login("member@example.com")
    refresh = api.refresh()

    for response in (login, refresh):
        assert response.status_code == 200
        body = response.json()
        assert set(body) == FRONTEND_TOKEN_FIELDS
        assert set(body["user"]) == FRONTEND_USER_FIELDS
        assert body["token_type"] == "bearer"
        assert isinstance(body["expires_in"], int) and body["expires_in"] > 0
        assert response.headers["cache-control"] == "no-store"
    assert login.json()["user"] == refresh.json()["user"]


def test_me_returns_the_same_user_shape(api: ApiHelper) -> None:
    api.create_user("member@example.com")
    token = api.login_token("member@example.com")

    response = api.get("/api/v1/auth/me", token)

    assert response.status_code == 200
    assert set(response.json()) == FRONTEND_USER_FIELDS
    assert response.headers["cache-control"] == "no-store"


def test_every_error_uses_the_envelope_the_frontend_parses(api: ApiHelper) -> None:
    api.create_user("member@example.com")
    token = api.login_token("member@example.com")

    unauthenticated = api.client.get("/api/v1/auth/me")
    _assert_error_envelope(unauthenticated, 401, "not_authenticated")
    assert unauthenticated.headers["www-authenticate"] == "Bearer"
    _assert_error_envelope(api.get("/api/v1/users", token), 403, "permission_denied")
    _assert_error_envelope(api.login("member@example.com", "wrong-password-123"), 401, "not_authenticated")
    _assert_error_envelope(
        api.client.post("/api/v1/auth/login", json={}, headers=CSRF_HEADERS), 422, "validation_error"
    )
    _assert_error_envelope(
        api.client.post("/api/v1/auth/refresh", headers={"Origin": ORIGIN}), 403, "csrf_rejected"
    )


# --- Login input handling ------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"email": "member@example.com"},
        {"password": PASSWORD},
        {"email": "member@example.com", "password": ""},
        {"email": "not-an-email", "password": PASSWORD},
        {"email": "member@example.com", "password": "x" * 129},
        {"email": "member@example.com", "password": PASSWORD, "remember_me": True},
    ],
    ids=["empty", "no-password", "no-email", "blank-password", "bad-email", "long-password", "extra-field"],
)
def test_missing_or_malformed_credentials_are_422_and_never_echoed(api: ApiHelper, body: dict) -> None:
    api.create_user("member@example.com")

    response = api.client.post("/api/v1/auth/login", json=body, headers=CSRF_HEADERS)

    _assert_error_envelope(response, 422, "validation_error")
    assert PASSWORD not in response.text
    assert api.refresh_cookie() is None


def test_non_json_login_body_is_422(api: ApiHelper) -> None:
    response = api.client.post(
        "/api/v1/auth/login",
        content=f"email=member@example.com&password={PASSWORD}",
        headers={**CSRF_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
    )

    _assert_error_envelope(response, 422, "validation_error")
    assert PASSWORD not in response.text


def test_failed_login_does_not_count_validation_errors_towards_rate_limit(make_api) -> None:
    api = make_api(LOGIN_MAX_FAILURES_PER_EMAIL=2)
    api.create_user("member@example.com")

    for _ in range(3):
        api.client.post("/api/v1/auth/login", json={"email": "member@example.com"}, headers=CSRF_HEADERS)

    assert api.login("member@example.com").status_code == 200


# --- RBAC matrix ------------------------------------------------------------------------------

# endpoint -> roles that must succeed. Everything else must be 403; anonymous must be 401.
_ALLOWED = {
    ("GET", "/api/v1/auth/me"): set(ROLES),
    ("GET", "/api/v1/users"): {"super_admin", "owner", "admin"},
    ("GET", "/api/v1/roles"): {"super_admin", "owner", "admin"},
    ("GET", "/api/v1/knowledge/sources"): {"super_admin", "owner", "admin"},
    ("POST", "/api/v1/users"): {"super_admin", "owner", "admin"},
    ("PUT", "/api/v1/roles/coach/permissions"): {"super_admin", "owner"},
}


def _request_kwargs(method: str, path: str, role: str) -> dict:
    if (method, path) == ("POST", "/api/v1/users"):
        return {
            "json": {
                "email": f"created-by-{role.replace('_', '-')}@example.com",
                "password": PASSWORD,
                "first_name": "New",
                "last_name": "Member",
                "roles": ["member"],
            }
        }
    if (method, path) == ("PUT", "/api/v1/roles/coach/permissions"):
        return {"json": {"permissions": ["knowledge.read"]}}  # unchanged: no escalation involved
    return {}


@pytest.mark.parametrize("role", ROLES)
def test_rbac_matrix_for_every_seeded_role(api: ApiHelper, role: str) -> None:
    email = f"{role.replace('_', '-')}@example.com"
    api.create_user(email, roles=[role])
    token = api.login_token(email)

    for (method, path), allowed_roles in _ALLOWED.items():
        response = api.send(method, path, token, **_request_kwargs(method, path, role))
        if role in allowed_roles:
            assert response.status_code in (200, 201), f"{role} {method} {path}: {response.text}"
        else:
            _assert_error_envelope(response, 403, "permission_denied")


@pytest.mark.parametrize("role", ROLES)
def test_me_reports_the_seeded_permissions_for_every_role(api: ApiHelper, role: str) -> None:
    from app.modules.users.permissions import INITIAL_ROLES

    email = f"{role.replace('_', '-')}@example.com"
    api.create_user(email, roles=[role])

    user = api.login(email).json()["user"]

    assert user["roles"] == [role]
    assert user["permissions"] == sorted(str(p) for p in INITIAL_ROLES[role][1])


def test_every_matrix_endpoint_requires_authentication(api: ApiHelper) -> None:
    for method, path in _ALLOWED:
        response = api.client.request(method, path, **_request_kwargs(method, path, "anonymous"))
        _assert_error_envelope(response, 401, "not_authenticated")


def test_frontend_cannot_grant_itself_permissions_through_the_token(api: ApiHelper) -> None:
    """Permissions come from the database on every request, never from the token or the client."""
    user = api.create_user("member@example.com")
    api.login("member@example.com")
    settings = api.app.state.settings
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "sid": str(_session_id(api, user.id)),
            "type": "access",
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "jti": uuid.uuid4().hex,
            "roles": ["super_admin"],
            "permissions": ["users.read"],
        },
        settings.SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )

    assert api.get("/api/v1/users", token).status_code == 403
    assert api.get("/api/v1/auth/me", token).json()["roles"] == ["member"]


# --- User id manipulation -----------------------------------------------------------------------


def test_token_for_another_user_with_my_session_is_rejected(api: ApiHelper) -> None:
    """Even a correctly signed token fails if its session does not belong to its user."""
    me = api.create_user("me@example.com")
    victim = api.create_user("victim@example.com", roles=["admin"])
    api.login("me@example.com")
    forged, _ = create_access_token(
        api.app.state.settings, user_id=victim.id, session_id=_session_id(api, me.id)
    )

    _assert_error_envelope(api.get("/api/v1/auth/me", forged), 401, "not_authenticated")


def test_member_cannot_read_or_edit_another_user_by_id(api: ApiHelper) -> None:
    api.create_user("me@example.com")
    victim = api.create_user("victim@example.com")
    token = api.login_token("me@example.com")

    assert api.get(f"/api/v1/users/{victim.id}", token).status_code == 403
    assert api.send("PATCH", f"/api/v1/users/{victim.id}", token, json={"first_name": "X"}).status_code == 403
    assert (
        api.send("PATCH", f"/api/v1/users/{victim.id}/status", token, json={"is_active": False}).status_code
        == 403
    )


# --- Token tampering at the endpoint ----------------------------------------------------------


@pytest.mark.parametrize("case", ["wrong_key", "alg_none", "truncated_signature", "garbage", "empty"])
def test_tampered_access_tokens_are_rejected_by_the_api(api: ApiHelper, case: str) -> None:
    user = api.create_user("member@example.com")
    valid = api.login_token("member@example.com")
    claims = jwt.decode(valid, options={"verify_signature": False})
    token = {
        "wrong_key": lambda: jwt.encode(claims, "x" * 48, algorithm="HS256"),
        "alg_none": lambda: jwt.encode(claims, "", algorithm="none"),
        "truncated_signature": lambda: valid[:-4],
        "garbage": lambda: "not.a.jwt",
        "empty": lambda: "",
    }[case]()
    assert claims["sub"] == str(user.id)  # the forged tokens carry a real identity

    response = api.client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})

    _assert_error_envelope(response, 401, "not_authenticated")


def test_access_token_still_inside_its_lifetime_dies_with_its_session(api: ApiHelper) -> None:
    """Logout from one tab: other tabs' in-memory access tokens stop working at once."""
    api.create_user("member@example.com")
    tab_a = api.login_token("member@example.com")
    tab_b = api.refresh().json()["access_token"]  # second tab restored the same session

    api.logout()

    assert api.get("/api/v1/auth/me", tab_a).status_code == 401
    assert api.get("/api/v1/auth/me", tab_b).status_code == 401


# --- Concurrent refresh ---------------------------------------------------------------------------


def test_concurrent_refreshes_with_the_same_cookie_end_the_session_without_errors(api: ApiHelper) -> None:
    """Refreshes presenting the same cookie: the first rotates it, the others count as token reuse.

    This is why the frontend must never send two refreshes at once (single-flight in one tab,
    the Web Locks API across tabs). The server must stay consistent: no 500, no deadlock,
    no live token left. The winner may itself get 401 if a loser revokes the session before
    the winner's response is built; both outcomes are safe.
    """
    api.create_user("member@example.com")
    api.login("member@example.com")
    cookie = api.refresh_cookie()
    headers = {**CSRF_HEADERS, "Cookie": f"{api.app.state.settings.REFRESH_COOKIE_NAME}={cookie}"}

    async def _race() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return list(
                await asyncio.gather(
                    *(client.post("/api/v1/auth/refresh", headers=headers) for _ in range(3))
                )
            )

    responses = api.client.portal.call(_race)  # type: ignore[union-attr]
    statuses = [r.status_code for r in responses]

    assert set(statuses) <= {200, 401}
    assert statuses.count(200) <= 1
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 0
    assert "auth.token_reuse_detected" in [event for event, _ in api.audit_events()]


def test_sequential_refreshes_with_the_latest_cookie_keep_the_session(api: ApiHelper) -> None:
    """What the frontend does: each refresh uses the cookie the previous one set."""
    api.create_user("member@example.com")
    api.login("member@example.com")

    statuses = [api.refresh().status_code for _ in range(5)]

    assert statuses == [200] * 5
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 1
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_reason = 'rotated'") == 5


# --- Session fixation ------------------------------------------------------------------------------


def test_login_never_adopts_a_refresh_cookie_already_in_the_browser(api: ApiHelper) -> None:
    api.create_user("attacker@example.com")
    api.create_user("victim@example.com")
    api.login("attacker@example.com")
    planted = api.refresh_cookie()
    name = api.app.state.settings.REFRESH_COOKIE_NAME

    victim_login = api.login("victim@example.com", Cookie=f"{name}={planted}")
    victim_cookie = api.refresh_cookie()

    assert victim_login.status_code == 200
    assert victim_cookie and victim_cookie != planted
    assert api.refresh(cookie=victim_cookie).json()["user"]["email"] == "victim@example.com"
    # The planted cookie still belongs to the attacker's own session, not the victim's.
    assert api.refresh(cookie=planted).json()["user"]["email"] == "attacker@example.com"


def test_each_login_starts_a_new_session(api: ApiHelper) -> None:
    user = api.create_user("member@example.com")
    api.login("member@example.com")
    api.login("member@example.com")

    families = api.scalar(
        "SELECT count(DISTINCT family_id) FROM refresh_tokens WHERE user_id = :u", u=user.id
    )

    assert families == 2


# --- CORS ------------------------------------------------------------------------------------------


def test_cors_answers_only_the_allowed_frontend_origin(api: ApiHelper) -> None:
    allowed = api.client.get("/api/v1/health", headers={"Origin": ORIGIN})
    denied = api.client.get("/api/v1/health", headers={"Origin": "https://evil.example"})

    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    assert allowed.headers["access-control-allow-credentials"] == "true"
    assert "x-request-id" in allowed.headers["access-control-expose-headers"].lower()
    assert "access-control-allow-origin" not in denied.headers


def test_loopback_aliases_are_different_origins(api: ApiHelper) -> None:
    """127.0.0.1 is not localhost: an origin must be listed exactly as the browser sends it."""
    api.create_user("member@example.com")

    response = api.login("member@example.com", Origin="http://127.0.0.1:5173")

    _assert_error_envelope(response, 403, "csrf_rejected")


def test_refresh_cookie_is_secure_outside_tests(make_api) -> None:
    api = make_api(COOKIE_SECURE=True)
    api.create_user("member@example.com")

    cookie = api.login("member@example.com").headers["set-cookie"].lower()

    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie
