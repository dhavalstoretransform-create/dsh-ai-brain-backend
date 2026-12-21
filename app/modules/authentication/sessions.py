"""Login sessions: refresh-token families and the access tokens tied to them."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.config import Settings
from app.core.security import create_access_token, generate_refresh_token, hash_refresh_token
from app.modules.authentication.models import RefreshToken, RevocationReason


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    user_id: uuid.UUID
    session_id: uuid.UUID
    access_token: str
    access_expires_in: int
    refresh_token: str  # raw value: goes into the HttpOnly cookie, never stored or logged
    refresh_token_id: uuid.UUID
    refresh_expires_at: datetime


async def issue_tokens(
    session: AsyncSession,
    settings: Settings,
    *,
    user_id: uuid.UUID,
    client: ClientInfo,
    family_id: uuid.UUID | None = None,
    family_expires_at: datetime | None = None,
) -> IssuedTokens:
    """Create a refresh token (new family unless one is given) and a matching access token."""
    now = datetime.now(UTC)
    family_id = family_id or uuid.uuid4()
    family_expires_at = family_expires_at or now + timedelta(days=settings.SESSION_MAX_LIFETIME_DAYS)
    expires_at = min(now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS), family_expires_at)

    raw_refresh = generate_refresh_token()
    row = RefreshToken(
        id=uuid.uuid4(),
        user_id=user_id,
        family_id=family_id,
        token_hash=hash_refresh_token(raw_refresh),
        expires_at=expires_at,
        family_expires_at=family_expires_at,
        created_ip=client.ip_address,
        user_agent=client.user_agent,
    )
    session.add(row)
    access_token, expires_in = create_access_token(settings, user_id=user_id, session_id=family_id, now=now)
    return IssuedTokens(
        user_id=user_id,
        session_id=family_id,
        access_token=access_token,
        access_expires_in=expires_in,
        refresh_token=raw_refresh,
        refresh_token_id=row.id,
        refresh_expires_at=expires_at,
    )


async def find_refresh_token(
    session: AsyncSession, raw_token: str, *, for_update: bool = False
) -> RefreshToken | None:
    statement = select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw_token))
    if for_update:
        statement = statement.with_for_update()
    return (await session.execute(statement)).scalar_one_or_none()


async def revoke_family(session: AsyncSession, family_id: uuid.UUID, reason: RevocationReason) -> int:
    """Revoke every still-active token of one session. Returns how many were revoked."""
    result = await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC), revoked_reason=reason.value)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def revoke_user_sessions(
    session: AsyncSession,
    user_id: uuid.UUID,
    reason: RevocationReason,
    *,
    keep_family_id: uuid.UUID | None = None,
) -> int:
    """Revoke all of a user's sessions, optionally keeping the current one."""
    statement = (
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC), revoked_reason=reason.value)
    )
    if keep_family_id is not None:
        statement = statement.where(RefreshToken.family_id != keep_family_id)
    result = await session.execute(statement)
    return int(getattr(result, "rowcount", 0) or 0)
