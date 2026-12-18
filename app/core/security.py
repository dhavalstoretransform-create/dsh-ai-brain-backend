"""Password hashing and JWT primitives.

Framework-independent: no FastAPI imports. Request-level authentication and
role checks live in ``app.api.deps``.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import Settings
from app.core.exceptions import AuthenticationError

TokenType = Literal["access", "refresh"]

_password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def create_token(
    settings: Settings,
    *,
    subject: str,
    token_type: TokenType,
    roles: list[str] | None = None,
) -> str:
    now = datetime.now(UTC)
    lifetime = (
        timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        if token_type == "access"  # noqa: S105 - token type label, not a secret
        else timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    )
    claims: dict[str, Any] = {
        "sub": subject,
        "type": token_type,
        "roles": roles or [],
        "iat": now,
        "exp": now + lifetime,
        "jti": uuid.uuid4().hex,  # lets refresh tokens be revoked later
        "iss": settings.APP_NAME,
    }
    return jwt.encode(claims, settings.SECRET_KEY.get_secret_value(), algorithm=settings.JWT_ALGORITHM)


def decode_token(settings: Settings, token: str, *, expected_type: TokenType) -> dict[str, Any]:
    """Validate signature, expiry, issuer and token type. Raises AuthenticationError."""
    try:
        claims = jwt.decode(
            token,
            settings.SECRET_KEY.get_secret_value(),
            algorithms=[settings.JWT_ALGORITHM],  # never trust the token's own "alg"
            issuer=settings.APP_NAME,
            options={"require": ["sub", "exp", "iat", "type"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Invalid or expired token.") from exc
    if claims.get("type") != expected_type:
        raise AuthenticationError("Invalid or expired token.")
    return claims
