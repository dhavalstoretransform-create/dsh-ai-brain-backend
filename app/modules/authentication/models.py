"""ORM models: refresh tokens (login sessions) and failed-login records (rate limiting).

Refresh tokens
--------------
* ``token_hash`` is the SHA-256 of the random token; the raw token exists only in the
  browser's HttpOnly cookie.
* ``family_id`` identifies one login session. Every refresh revokes the presented token
  (reason ``rotated``) and issues a new one in the same family. Presenting a ``rotated``
  token again means it was copied: the whole family is revoked (``reuse_detected``).
* ``family_id`` is also the ``sid`` claim of access tokens, so revoking a family ends
  its access tokens on their next request.
* ``family_expires_at`` caps the session's total lifetime however often it is refreshed.

Login attempts
--------------
Append-only rows for failed logins, counted per email and per IP in a sliding window.
Stored in PostgreSQL so limits hold across several API instances.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class RevocationReason(StrEnum):
    ROTATED = "rotated"
    LOGOUT = "logout"
    REUSE_DETECTED = "reuse_detected"
    USER_DEACTIVATED = "user_deactivated"
    PASSWORD_CHANGED = "password_changed"  # noqa: S105 - reason label
    EXPIRED = "expired"


_REASONS_SQL = ", ".join(f"'{reason.value}'" for reason in RevocationReason)


class RefreshToken(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        CheckConstraint("(revoked_at IS NULL) = (revoked_reason IS NULL)", name="revocation_consistent"),
        CheckConstraint(f"revoked_reason IN ({_REASONS_SQL})", name="revoked_reason_valid"),
        CheckConstraint("expires_at <= family_expires_at", name="within_family_lifetime"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # Indexed: every authenticated request checks that its session (family) is still active.
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    family_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(32))
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )
    created_ip: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(255))


class LoginAttempt(UUIDPrimaryKeyMixin, Base):
    """A failed login. Immutable, so it has ``created_at`` only."""

    __tablename__ = "login_attempts"
    __table_args__ = (
        Index("ix_login_attempts_email_created_at", "email", "created_at"),
        Index("ix_login_attempts_ip_address_created_at", "ip_address", "created_at"),
    )

    email: Mapped[str] = mapped_column(String(320))
    ip_address: Mapped[str] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
