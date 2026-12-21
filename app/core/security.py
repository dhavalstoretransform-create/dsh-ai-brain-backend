"""Password hashing, password policy, access tokens and refresh-token primitives.

Framework-independent: no FastAPI or database imports. Request-level authentication
lives in ``app.api.deps``; session storage in ``app.modules.authentication``.

* Passwords: Argon2id (argon2-cffi defaults, RFC 9106 low-memory profile).
* Access tokens: short-lived JWTs (HS256 by default) carrying the user id (``sub``) and the
  login session id (``sid``). Roles and permissions are NOT in the token: they are loaded
  from the database on every request so changes and revocations apply immediately.
* Refresh tokens: 256-bit random opaque strings. Only their SHA-256 hash is stored.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import Settings
from app.core.exceptions import AuthenticationError

ACCESS_TOKEN_TYPE = "access"  # noqa: S105 - token type label, not a secret
PASSWORD_MAX_LENGTH = 128  # bounds hashing cost per request

_password_hasher = PasswordHasher()  # Argon2id

# Short list of passwords that pass the length rule but are still trivially guessable.
_COMMON_PASSWORDS = frozenset(
    {
        "password1234",
        "password12345",
        "password123456",
        "123456789012",
        "1234567890123",
        "qwertyuiop12",
        "qwerty123456",
        "iloveyou1234",
        "letmein12345",
        "welcome12345",
        "administrator",
        "changeme1234",
        "passwordpassword",
        "aaaaaaaaaaaa",
    }
)


# --- Passwords -----------------------------------------------------------------


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    """True when the stored hash uses older Argon2 parameters (rehash after a successful login)."""
    try:
        return _password_hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


@cache
def _dummy_hash() -> str:
    return _password_hasher.hash(secrets.token_urlsafe(16))


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check, so unknown emails are not revealed by timing."""
    verify_password(password, _dummy_hash())


def password_policy_violation(password: str, *, min_length: int, email: str | None = None) -> str | None:
    """Return a user-facing reason the password is unacceptable, or None if it is acceptable.

    Follows NIST SP 800-63B: length and blocklist checks, no composition rules.
    """
    if len(password) < min_length:
        return f"Password must be at least {min_length} characters long."
    if len(password) > PASSWORD_MAX_LENGTH:
        return f"Password must be at most {PASSWORD_MAX_LENGTH} characters long."
    if password.strip() != password:
        return "Password must not start or end with spaces."
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS or len(set(lowered)) < 4:
        return "Password is too common or too simple. Choose a longer, less predictable one."
    if email:
        local_part = email.split("@", 1)[0].lower()
        if len(local_part) >= 4 and local_part in lowered:
            return "Password must not contain your email name."
    return None


# --- Access tokens -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    user_id: uuid.UUID
    session_id: uuid.UUID
    expires_at: datetime


def create_access_token(
    settings: Settings,
    *,
    user_id: uuid.UUID,
    session_id: uuid.UUID,
    now: datetime | None = None,
) -> tuple[str, int]:
    """Return ``(token, lifetime_seconds)``."""
    issued_at = now or datetime.now(UTC)
    lifetime = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    claims = {
        "sub": str(user_id),
        "sid": str(session_id),
        "type": ACCESS_TOKEN_TYPE,
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": issued_at,
        "nbf": issued_at,
        "exp": issued_at + lifetime,
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(claims, settings.SECRET_KEY.get_secret_value(), algorithm=settings.JWT_ALGORITHM)
    return token, int(lifetime.total_seconds())


def decode_access_token(settings: Settings, token: str) -> AccessTokenClaims:
    """Validate signature, algorithm, expiry, issuer, audience and type. Raises AuthenticationError."""
    try:
        claims = jwt.decode(
            token,
            settings.SECRET_KEY.get_secret_value(),
            algorithms=[settings.JWT_ALGORITHM],  # never trust the token's own "alg"
            issuer=settings.JWT_ISSUER,
            audience=settings.JWT_AUDIENCE,
            options={"require": ["sub", "sid", "type", "iss", "aud", "iat", "exp", "jti"]},
            leeway=10,
        )
        if claims["type"] != ACCESS_TOKEN_TYPE:
            raise AuthenticationError("Invalid or expired token.")
        return AccessTokenClaims(
            user_id=uuid.UUID(claims["sub"]),
            session_id=uuid.UUID(claims["sid"]),
            expires_at=datetime.fromtimestamp(claims["exp"], UTC),
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise AuthenticationError("Invalid or expired token.") from exc


# --- Refresh tokens ------------------------------------------------------------


def generate_refresh_token() -> str:
    """A new 256-bit random refresh token (URL-safe). Sent to the browser once, never stored."""
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> str:
    """SHA-256 hex digest. A 256-bit random token needs no salt or slow hash."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
