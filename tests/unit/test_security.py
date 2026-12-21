"""Security primitives and RBAC dependencies (no database needed)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, require_permission, require_role
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, register_exception_handlers
from app.core.logging import redact
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    password_needs_rehash,
    password_policy_violation,
    verify_password,
)
from app.modules.authentication.principal import AuthenticatedUser

USER_ID = uuid.uuid4()
SESSION_ID = uuid.uuid4()


# --- Passwords ------------------------------------------------------------------------------


def test_passwords_are_hashed_with_argon2id() -> None:
    hashed = hash_password("correct horse battery staple")

    assert hashed.startswith("$argon2id$")
    assert verify_password("correct horse battery staple", hashed)
    assert not verify_password("wrong", hashed)
    assert not verify_password("anything", "not-a-hash")
    assert not password_needs_rehash(hashed)


def test_same_password_hashes_differently_each_time() -> None:
    assert hash_password("same-password-twice") != hash_password("same-password-twice")


@pytest.mark.parametrize(
    ("password", "problem"),
    [
        ("short", "at least 12"),
        ("x" * 129, "at most 128"),
        (" padded-password ", "spaces"),
        ("password1234", "too common"),
        ("aaaaaaaaaaaaaaaa", "too common"),
        ("jane.doe-is-great", "email name"),
    ],
)
def test_password_policy_rejects_weak_passwords(password: str, problem: str) -> None:
    reason = password_policy_violation(password, min_length=12, email="jane.doe@example.com")

    assert reason is not None and problem in reason


def test_password_policy_accepts_a_long_passphrase_without_symbols() -> None:
    assert password_policy_violation("plain long passphrase", min_length=12, email="a@example.com") is None


# --- Access tokens ---------------------------------------------------------------------------


def test_access_token_round_trip(settings: Settings) -> None:
    token, lifetime = create_access_token(settings, user_id=USER_ID, session_id=SESSION_ID)

    claims = decode_access_token(settings, token)

    assert (claims.user_id, claims.session_id) == (USER_ID, SESSION_ID)
    assert lifetime == settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    payload = jwt.decode(token, options={"verify_signature": False})
    assert set(payload) == {"sub", "sid", "type", "iss", "aud", "iat", "nbf", "exp", "jti"}
    assert "roles" not in payload  # authorization data comes from the database, not the token


def test_expired_access_token_is_rejected(settings: Settings) -> None:
    token, _ = create_access_token(
        settings, user_id=USER_ID, session_id=SESSION_ID, now=datetime.now(UTC) - timedelta(minutes=16)
    )

    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


def _forge(settings: Settings, key: str | None = None, algorithm: str = "HS256", **overrides: object) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": str(USER_ID),
        "sid": str(SESSION_ID),
        "type": "access",
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "jti": "x",
        **overrides,
    }
    return jwt.encode(
        claims, key if key is not None else settings.SECRET_KEY.get_secret_value(), algorithm=algorithm
    )


@pytest.mark.parametrize(
    "case",
    ["wrong_audience", "wrong_issuer", "wrong_type", "wrong_key", "alg_none", "tampered", "bad_subject"],
)
def test_invalid_access_tokens_are_rejected(settings: Settings, case: str) -> None:
    token = {
        "wrong_audience": lambda: _forge(settings, aud="someone-else"),
        "wrong_issuer": lambda: _forge(settings, iss="someone-else"),
        "wrong_type": lambda: _forge(settings, type="refresh"),
        "wrong_key": lambda: _forge(settings, key="another-secret-that-is-long-enough-123456"),
        "alg_none": lambda: _forge(settings, key="", algorithm="none"),
        "tampered": lambda: _forge(settings)[:-3] + "abc",
        "bad_subject": lambda: _forge(settings, sub="not-a-uuid"),
    }[case]()

    with pytest.raises(AuthenticationError):
        decode_access_token(settings, token)


# --- Refresh tokens --------------------------------------------------------------------------


def test_refresh_tokens_are_random_and_stored_as_sha256() -> None:
    first, second = generate_refresh_token(), generate_refresh_token()

    assert first != second and len(first) >= 43  # 256 bits, URL-safe base64
    assert hash_refresh_token(first) == hash_refresh_token(first)
    assert len(hash_refresh_token(first)) == 64 and first not in hash_refresh_token(first)


def test_redact_hides_sensitive_keys() -> None:
    data = {"user": "a", "password": "p", "nested": {"llm_api_key": "k"}, "Authorization": "Bearer t"}

    assert redact(data) == {
        "user": "a",
        "password": "[REDACTED]",
        "nested": {"llm_api_key": "[REDACTED]"},
        "Authorization": "[REDACTED]",
    }


# --- RBAC dependencies -------------------------------------------------------------------------


def _user(roles: set[str], permissions: set[str]) -> AuthenticatedUser:
    return AuthenticatedUser(
        id=USER_ID,
        email="u@example.com",
        first_name="U",
        last_name="S",
        is_verified=True,
        last_login_at=None,
        roles=frozenset(roles),
        permissions=frozenset(permissions),
        session_id=SESSION_ID,
    )


def _rbac_client(current: AuthenticatedUser | None) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/needs-permission")
    async def needs_permission(
        user: Annotated[AuthenticatedUser, Depends(require_permission("users.read", "users.update"))],
    ) -> dict[str, str]:
        return {"email": user.email}

    @app.get("/needs-role")
    async def needs_role(
        user: Annotated[AuthenticatedUser, Depends(require_role("admin", "owner"))],
    ) -> dict[str, str]:
        return {"email": user.email}

    async def _current() -> AuthenticatedUser:
        if current is None:
            raise AuthenticationError()
        return current

    app.dependency_overrides[get_current_user] = _current
    return TestClient(app)


def test_rbac_requires_authentication() -> None:
    response = _rbac_client(None).get("/needs-permission")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"


def test_require_permission_needs_every_listed_permission() -> None:
    partial = _rbac_client(_user({"admin"}, {"users.read"}))
    full = _rbac_client(_user(set(), {"users.read", "users.update"}))

    assert partial.get("/needs-permission").status_code == 403
    assert full.get("/needs-permission").status_code == 200


def test_require_role_needs_any_listed_role() -> None:
    assert _rbac_client(_user({"member"}, {"users.read"})).get("/needs-role").status_code == 403
    assert _rbac_client(_user({"owner"}, set())).get("/needs-role").status_code == 200
