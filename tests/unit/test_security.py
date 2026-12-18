from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.deps import require_roles
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, register_exception_handlers
from app.core.logging import redact
from app.core.security import create_token, decode_token, hash_password, verify_password
from app.modules.authentication.schemas import Principal, Role


def test_password_hash_round_trip() -> None:
    hashed = hash_password("correct horse battery staple")

    assert hashed != "correct horse battery staple"
    assert verify_password("correct horse battery staple", hashed)
    assert not verify_password("wrong", hashed)
    assert not verify_password("anything", "not-a-hash")


def test_access_token_round_trip(settings: Settings) -> None:
    token = create_token(settings, subject="user-1", token_type="access", roles=["admin"])

    claims = decode_token(settings, token, expected_type="access")
    assert claims["sub"] == "user-1"
    assert claims["roles"] == ["admin"]


def test_refresh_token_cannot_be_used_as_access_token(settings: Settings) -> None:
    token = create_token(settings, subject="user-1", token_type="refresh")

    with pytest.raises(AuthenticationError):
        decode_token(settings, token, expected_type="access")


def test_tampered_token_is_rejected(settings: Settings) -> None:
    token = create_token(settings, subject="user-1", token_type="access")

    with pytest.raises(AuthenticationError):
        decode_token(settings, token[:-2] + "xx", expected_type="access")


def test_redact_hides_sensitive_keys() -> None:
    data = {"user": "a", "password": "p", "nested": {"llm_api_key": "k"}, "Authorization": "Bearer t"}

    assert redact(data) == {
        "user": "a",
        "password": "[REDACTED]",
        "nested": {"llm_api_key": "[REDACTED]"},
        "Authorization": "[REDACTED]",
    }


def _rbac_client() -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/admin-only")
    def admin_only(
        principal: Annotated[Principal, Depends(require_roles(Role.ADMIN))],
    ) -> dict[str, str]:
        return {"subject": principal.subject}

    return TestClient(app)


def test_rbac_requires_authentication() -> None:
    response = _rbac_client().get("/admin-only")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"


def test_rbac_enforces_roles(settings: Settings) -> None:
    client = _rbac_client()
    member = create_token(settings, subject="m", token_type="access", roles=["member"])
    admin = create_token(settings, subject="a", token_type="access", roles=["admin"])

    assert client.get("/admin-only", headers={"Authorization": f"Bearer {member}"}).status_code == 403
    ok = client.get("/admin-only", headers={"Authorization": f"Bearer {admin}"})
    assert ok.status_code == 200
    assert ok.json() == {"subject": "a"}
