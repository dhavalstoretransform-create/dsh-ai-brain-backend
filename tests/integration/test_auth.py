"""Authentication flows against the local PostgreSQL test database."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.core.security import create_access_token
from tests.helpers import CSRF_HEADERS, PASSWORD, ApiHelper

pytestmark = pytest.mark.postgres

EMAIL = "member@example.com"


# --- Login -------------------------------------------------------------------------------


def test_login_returns_access_token_and_sets_hardened_refresh_cookie(api: ApiHelper) -> None:
    api.create_user(EMAIL)

    response = api.login(EMAIL)

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 15 * 60
    assert body["user"]["email"] == EMAIL
    assert body["user"]["roles"] == ["member"]
    assert body["user"]["permissions"] == ["knowledge.read"]
    assert "password" not in response.text and "refresh" not in body  # no hash, no refresh token in JSON
    assert response.headers["cache-control"] == "no-store"

    cookie = response.headers["set-cookie"]
    assert cookie.startswith("dsh_refresh=")
    for attribute in ("HttpOnly", "Path=/api/v1/auth", "SameSite=strict"):
        assert attribute.lower() in cookie.lower(), attribute
    max_age = int(cookie.lower().split("max-age=")[1].split(";")[0])
    assert 7 * 86400 - 5 <= max_age <= 7 * 86400  # seven days


def test_login_email_is_case_insensitive(api: ApiHelper) -> None:
    api.create_user(EMAIL)

    assert api.login("Member@Example.COM").status_code == 200


def test_me_requires_a_valid_access_token(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    token = api.login_token(EMAIL)

    assert api.get("/api/v1/auth/me", token).json()["email"] == EMAIL
    assert api.client.get("/api/v1/auth/me").status_code == 401
    assert api.get("/api/v1/auth/me", token + "x").status_code == 401


def test_wrong_password_and_unknown_email_fail_identically(api: ApiHelper) -> None:
    api.create_user(EMAIL)

    wrong_password = api.login(EMAIL, "not-the-right-password")
    unknown_email = api.login("nobody@example.com", PASSWORD)

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json()["error"]["message"] == unknown_email.json()["error"]["message"]
    assert wrong_password.json()["error"]["message"] == "Invalid email or password."
    assert api.refresh_cookie() is None


def test_inactive_account_cannot_log_in_and_gets_generic_message(api: ApiHelper) -> None:
    api.create_user(EMAIL, is_active=False)

    response = api.login(EMAIL)

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid email or password."


def test_expired_access_token_is_rejected(api: ApiHelper) -> None:
    user = api.create_user(EMAIL)
    api.login(EMAIL)
    session_id = uuid.UUID(api.scalar("SELECT family_id::text FROM refresh_tokens LIMIT 1"))
    expired, _ = create_access_token(
        api.app.state.settings,
        user_id=user.id,
        session_id=session_id,
        now=datetime.now(UTC) - timedelta(hours=1),
    )

    assert api.get("/api/v1/auth/me", expired).status_code == 401


# --- Refresh ----------------------------------------------------------------------------


def test_refresh_rotates_the_refresh_token(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    api.login(EMAIL)
    first_cookie = api.refresh_cookie()

    response = api.refresh()

    assert response.status_code == 200
    assert response.json()["access_token"]
    second_cookie = api.refresh_cookie()
    assert second_cookie and second_cookie != first_cookie
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_reason = 'rotated'") == 1
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 1
    # Only hashes are stored, never the raw token.
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE token_hash = :t", t=second_cookie) == 0


def test_reusing_a_rotated_refresh_token_revokes_the_whole_session(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    api.login(EMAIL)
    stolen = api.refresh_cookie()
    access_token = api.refresh().json()["access_token"]  # legitimate rotation

    replay = api.refresh(cookie=stolen)  # attacker replays the old one

    assert replay.status_code == 401
    assert 'dsh_refresh=""' in replay.headers["set-cookie"] or "Max-Age=0" in replay.headers["set-cookie"]
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 0
    assert api.get("/api/v1/auth/me", access_token).status_code == 401  # session's access token is dead too
    assert "auth.token_reuse_detected" in [event for event, _ in api.audit_events()]


def test_a_concurrent_refresh_within_the_grace_window_keeps_the_session(
    make_api: Callable[..., ApiHelper],
) -> None:
    api = make_api(REFRESH_REUSE_GRACE_SECONDS=10)
    api.create_user(EMAIL)
    api.login(EMAIL)
    first = api.refresh_cookie()
    assert api.refresh(cookie=first).status_code == 200  # tab A
    winner = api.refresh_cookie()

    late = api.refresh(cookie=first)  # tab B sent the same token at the same time

    assert late.status_code == 200, late.text
    assert api.get("/api/v1/auth/me", late.json()["access_token"]).status_code == 200
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 2
    events = api.audit_events()
    assert "auth.token_reuse_detected" not in [event for event, _ in events]
    assert [d.get("concurrent_reuse") for e, d in events if e == "auth.token_refreshed"] == [None, True]
    assert api.refresh(cookie=winner).status_code == 200  # tab A's token still works


def test_a_rotated_token_is_honoured_only_once_within_the_grace_window(
    make_api: Callable[..., ApiHelper],
) -> None:
    api = make_api(REFRESH_REUSE_GRACE_SECONDS=10)
    api.create_user(EMAIL)
    api.login(EMAIL)
    first = api.refresh_cookie()
    assert api.refresh(cookie=first).status_code == 200
    assert api.refresh(cookie=first).status_code == 200

    assert api.refresh(cookie=first).status_code == 401
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 0
    assert "auth.token_reuse_detected" in [event for event, _ in api.audit_events()]


def test_no_grace_once_the_replacement_has_been_used(make_api: Callable[..., ApiHelper]) -> None:
    api = make_api(REFRESH_REUSE_GRACE_SECONDS=10)
    api.create_user(EMAIL)
    api.login(EMAIL)
    first = api.refresh_cookie()
    assert api.refresh(cookie=first).status_code == 200
    assert api.refresh().status_code == 200  # the replacement is rotated in turn

    assert api.refresh(cookie=first).status_code == 401
    assert api.scalar("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL") == 0


def test_no_grace_after_the_window(make_api: Callable[..., ApiHelper]) -> None:
    api = make_api(REFRESH_REUSE_GRACE_SECONDS=10)
    api.create_user(EMAIL)
    api.login(EMAIL)
    first = api.refresh_cookie()
    assert api.refresh(cookie=first).status_code == 200
    api.scalar(
        "UPDATE refresh_tokens SET revoked_at = revoked_at - interval '11 seconds' "
        "WHERE revoked_reason = 'rotated' RETURNING 1"
    )

    assert api.refresh(cookie=first).status_code == 401
    assert "auth.token_reuse_detected" in [event for event, _ in api.audit_events()]


def test_refresh_without_cookie_is_rejected(api: ApiHelper) -> None:
    response = api.refresh()

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Your session has expired. Please sign in again."


def test_expired_refresh_token_is_rejected(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    api.login(EMAIL)
    api.scalar("UPDATE refresh_tokens SET expires_at = now() - interval '1 second' RETURNING 1")

    assert api.refresh().status_code == 401


# --- Logout -----------------------------------------------------------------------------


def test_logout_revokes_the_session_and_clears_the_cookie(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    token = api.login_token(EMAIL)
    cookie = api.refresh_cookie()

    response = api.logout()

    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert api.get("/api/v1/auth/me", token).status_code == 401
    assert api.refresh(cookie=cookie).status_code == 401
    assert "auth.logout" in [event for event, _ in api.audit_events()]


def test_logout_without_session_still_succeeds(api: ApiHelper) -> None:
    assert api.logout().status_code == 204


# --- Deactivation and password change -----------------------------------------------------


def test_deactivated_user_loses_access_immediately(api: ApiHelper) -> None:
    user = api.create_user(EMAIL)
    token = api.login_token(EMAIL)

    api.scalar("UPDATE users SET is_active = false WHERE id = :id RETURNING 1", id=user.id)

    assert api.get("/api/v1/auth/me", token).status_code == 401
    assert api.refresh().status_code == 401


def test_changing_password_signs_out_other_sessions_only(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    other_session = api.login_token(EMAIL)
    current = api.login_token(EMAIL)
    new_password = "another-long-passphrase-42"

    response = api.send(
        "POST",
        "/api/v1/auth/password",
        current,
        json={"current_password": PASSWORD, "new_password": new_password},
    )

    assert response.status_code == 204
    assert api.get("/api/v1/auth/me", current).status_code == 200
    assert api.get("/api/v1/auth/me", other_session).status_code == 401
    assert api.login(EMAIL, PASSWORD).status_code == 401
    assert api.login(EMAIL, new_password).status_code == 200


def test_change_password_enforces_policy_and_current_password(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    token = api.login_token(EMAIL)

    wrong_current = api.send(
        "POST", "/api/v1/auth/password", token, json={"current_password": "nope", "new_password": "x" * 20}
    )
    weak = api.send(
        "POST", "/api/v1/auth/password", token, json={"current_password": PASSWORD, "new_password": "short"}
    )

    assert wrong_current.status_code == 422
    assert weak.status_code == 422
    assert weak.json()["error"]["details"][0]["field"] == "new_password"


# --- CSRF ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://localhost:5173"},  # missing custom header
        {"X-CSRF-Protection": "1"},  # missing origin
        {"X-CSRF-Protection": "1", "Origin": "https://evil.example"},
        {"X-CSRF-Protection": "1", "Referer": "https://evil.example/page"},
        {"X-CSRF-Protection": "1", "Origin": "null"},
    ],
)
def test_cookie_endpoints_reject_cross_site_requests(api: ApiHelper, headers: dict[str, str]) -> None:
    api.create_user(EMAIL)

    for path in ("/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"):
        response = api.client.post(path, json={"email": EMAIL, "password": PASSWORD}, headers=headers)
        assert response.status_code == 403, path
        assert response.json()["error"]["code"] == "csrf_rejected"


def test_referer_from_allowed_origin_is_accepted_when_origin_is_absent(api: ApiHelper) -> None:
    api.create_user(EMAIL)

    response = api.client.post(
        "/api/v1/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        headers={"X-CSRF-Protection": "1", "Referer": "http://localhost:5173/login"},
    )

    assert response.status_code == 200


def test_cors_preflight_allows_the_csrf_header_for_allowed_origins_only(api: ApiHelper) -> None:
    preflight = {
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-csrf-protection",
    }

    allowed = api.client.options(
        "/api/v1/auth/refresh", headers={**preflight, "Origin": "http://localhost:5173"}
    )
    denied = api.client.options(
        "/api/v1/auth/refresh", headers={**preflight, "Origin": "https://evil.example"}
    )

    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in denied.headers


# --- Rate limiting ------------------------------------------------------------------------


def test_failed_logins_are_rate_limited_per_email(make_api) -> None:
    api = make_api(LOGIN_MAX_FAILURES_PER_EMAIL=3)
    api.create_user(EMAIL)

    statuses = [api.login(EMAIL, "wrong-password-123").status_code for _ in range(3)]
    blocked = api.login(EMAIL, PASSWORD)  # even the right password is refused while blocked

    assert statuses == [401, 401, 401]
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limited"
    assert 1 <= int(blocked.headers["retry-after"]) <= 900
    assert "auth.login_rate_limited" in [event for event, _ in api.audit_events()]


def test_block_expires_when_failures_leave_the_window(make_api) -> None:
    api = make_api(LOGIN_MAX_FAILURES_PER_EMAIL=2)
    api.create_user(EMAIL)
    api.login(EMAIL, "wrong-password-123")
    api.login(EMAIL, "wrong-password-123")
    assert api.login(EMAIL).status_code == 429

    api.scalar("UPDATE login_attempts SET created_at = now() - interval '16 minutes' RETURNING 1")

    assert api.login(EMAIL).status_code == 200


def test_successful_login_resets_the_email_counter(make_api) -> None:
    api = make_api(LOGIN_MAX_FAILURES_PER_EMAIL=3)
    api.create_user(EMAIL)
    api.login(EMAIL, "wrong-password-123")
    api.login(EMAIL, "wrong-password-123")

    assert api.login(EMAIL).status_code == 200
    assert api.scalar("SELECT count(*) FROM login_attempts WHERE email = :e", e=EMAIL) == 0


def test_failed_logins_are_rate_limited_per_ip_across_emails(make_api) -> None:
    api = make_api(LOGIN_MAX_FAILURES_PER_IP=3, LOGIN_MAX_FAILURES_PER_EMAIL=50)

    statuses = [api.login(f"user{i}@example.com", "wrong-password-123").status_code for i in range(4)]

    assert statuses == [401, 401, 401, 429]


# --- Audit --------------------------------------------------------------------------------


def test_security_events_are_audited_without_secrets(api: ApiHelper) -> None:
    api.create_user(EMAIL)
    api.login(EMAIL, "wrong-password-123")
    api.login(EMAIL)
    cookie = api.refresh_cookie()
    api.refresh()
    api.logout()

    events = api.audit_events()
    names = [event for event, _ in events]
    assert names[-4:] == ["auth.login_failed", "auth.login_succeeded", "auth.token_refreshed", "auth.logout"]
    failed = dict(events)["auth.login_failed"]
    assert failed == {"email": EMAIL, "reason": "invalid_password"}

    dumped = str(events)
    for secret in (PASSWORD, "wrong-password-123", cookie):
        assert secret not in dumped
    assert (
        api.scalar("SELECT count(*) FROM audit_logs WHERE ip_address IS NULL AND event_type LIKE 'auth.%'")
        == 0
    )


def test_login_page_headers_do_not_leak_details_on_validation_errors(api: ApiHelper) -> None:
    response = api.client.post(
        "/api/v1/auth/login",
        json={"email": "not-an-email", "password": "secret-value-123", "extra": 1},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 422
    assert "secret-value-123" not in response.text
