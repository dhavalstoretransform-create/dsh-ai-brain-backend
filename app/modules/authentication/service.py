"""Authentication flows: login, refresh (rotation + reuse detection), logout, password change.

Every failure the client sees is generic ("Invalid email or password." / "Your session has
expired."). The precise reason goes to the audit log only.
"""

from datetime import UTC, datetime, timedelta

from anyio import to_thread
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, InvalidInputError, RateLimitedError
from app.core.security import (
    burn_password_check,
    hash_password,
    password_needs_rehash,
    password_policy_violation,
    verify_password,
)
from app.modules.audit.service import AuditEvent, record_event
from app.modules.authentication.models import RefreshToken, RevocationReason
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.authentication.rate_limit import LoginRateLimiter
from app.modules.authentication.sessions import (
    IssuedTokens,
    find_refresh_token,
    issue_tokens,
    revoke_family,
    revoke_user_sessions,
)
from app.modules.users.models import User
from app.modules.users.service import get_user_by_email, normalize_email

INVALID_CREDENTIALS = "Invalid email or password."
SESSION_EXPIRED = "Your session has expired. Please sign in again."


async def login(
    session: AsyncSession, settings: Settings, *, email: str, password: str, client: ClientInfo
) -> IssuedTokens:
    email = normalize_email(email)
    limiter = LoginRateLimiter(settings)
    await limiter.lock(session, email)
    try:
        await limiter.ensure_allowed(session, email, client.ip_address)
    except RateLimitedError:
        record_event(session, AuditEvent.LOGIN_RATE_LIMITED, client=client, details={"email": email})
        await session.commit()
        raise

    user = await get_user_by_email(session, email)
    # Always verify a password (a dummy one for unknown emails) so timing reveals nothing.
    if user is None:
        await to_thread.run_sync(burn_password_check, password)
        failure = "unknown_email"
    elif not await to_thread.run_sync(verify_password, password, user.password_hash):
        failure = "invalid_password"
    elif not user.is_active:
        failure = "inactive_account"
    else:
        failure = None

    if failure is not None or user is None:
        await limiter.record_failure(session, email, client.ip_address)
        record_event(
            session,
            AuditEvent.LOGIN_FAILED,
            client=client,
            target_user_id=user.id if user else None,
            details={"email": email, "reason": failure},
        )
        await session.commit()
        raise AuthenticationError(INVALID_CREDENTIALS)

    await limiter.clear(session, email)
    if password_needs_rehash(user.password_hash):
        user.password_hash = await to_thread.run_sync(hash_password, password)
    user.last_login_at = datetime.now(UTC)
    issued = await issue_tokens(session, settings, user_id=user.id, client=client)
    record_event(
        session,
        AuditEvent.LOGIN_SUCCEEDED,
        client=client,
        actor_user_id=user.id,
        target_user_id=user.id,
        details={"session_id": str(issued.session_id)},
    )
    await session.commit()
    return issued


async def refresh(
    session: AsyncSession, settings: Settings, *, raw_token: str | None, client: ClientInfo
) -> IssuedTokens:
    if not raw_token:
        raise AuthenticationError(SESSION_EXPIRED)
    # Row lock: two refreshes with the same token are serialised; the second sees "rotated".
    token = await find_refresh_token(session, raw_token, for_update=True)
    if token is None:
        raise AuthenticationError(SESSION_EXPIRED)

    grace = token.revoked_at is not None and await _concurrent_rotation(session, settings, token)
    if token.revoked_at is not None and not grace:
        if token.revoked_reason == RevocationReason.ROTATED:
            # An already-rotated token came back: it was copied. End the whole session.
            revoked = await revoke_family(session, token.family_id, RevocationReason.REUSE_DETECTED)
            record_event(
                session,
                AuditEvent.TOKEN_REUSE_DETECTED,
                client=client,
                target_user_id=token.user_id,
                details={"session_id": str(token.family_id), "revoked_tokens": revoked},
            )
            await session.commit()
        raise AuthenticationError(SESSION_EXPIRED)

    if token.expires_at <= datetime.now(UTC):
        await revoke_family(session, token.family_id, RevocationReason.EXPIRED)
        await session.commit()
        raise AuthenticationError(SESSION_EXPIRED)

    user = await session.get(User, token.user_id)
    if user is None or not user.is_active:
        await revoke_family(session, token.family_id, RevocationReason.USER_DEACTIVATED)
        await session.commit()
        raise AuthenticationError(SESSION_EXPIRED)

    issued = await issue_tokens(
        session,
        settings,
        user_id=user.id,
        client=client,
        family_id=token.family_id,
        family_expires_at=token.family_expires_at,
    )
    details: dict[str, object] = {"session_id": str(token.family_id)}
    if grace:
        # The token keeps pointing at the replacement issued first; the session now has two live
        # tokens, so any further reuse of this one is treated as theft.
        details["concurrent_reuse"] = True
    else:
        await session.flush()  # the new row must exist before the old one can point at it
        token.revoked_at = datetime.now(UTC)
        token.revoked_reason = RevocationReason.ROTATED.value
        token.replaced_by_id = issued.refresh_token_id
    record_event(
        session,
        AuditEvent.TOKEN_REFRESHED,
        client=client,
        actor_user_id=user.id,
        target_user_id=user.id,
        details=details,
    )
    await session.commit()
    return issued


async def _concurrent_rotation(session: AsyncSession, settings: Settings, token: RefreshToken) -> bool:
    """Whether a rotated token came back because of a concurrent refresh, not because it was copied.

    True only if it was rotated at most REFRESH_REUSE_GRACE_SECONDS ago, its replacement has not
    been used or revoked, and that replacement is the session's only live token: so a rotated token
    is honoured at most once, and never after the session has moved on. The caller holds the row
    lock on ``token``; the replacement is locked too, so a refresh with it cannot run alongside.
    """
    window = settings.REFRESH_REUSE_GRACE_SECONDS
    if (
        not window
        or token.revoked_reason != RevocationReason.ROTATED
        or token.revoked_at is None
        or token.replaced_by_id is None
        or datetime.now(UTC) - token.revoked_at > timedelta(seconds=window)
    ):
        return False
    successor = await session.get(RefreshToken, token.replaced_by_id, with_for_update=True)
    if successor is None or successor.revoked_at is not None:
        return False
    live = await session.scalar(
        select(func.count())
        .select_from(RefreshToken)
        .where(RefreshToken.family_id == token.family_id, RefreshToken.revoked_at.is_(None))
    )
    return live == 1


async def logout(session: AsyncSession, *, raw_token: str | None, client: ClientInfo) -> None:
    """End the session the cookie belongs to. Succeeds silently if there is nothing to end."""
    if not raw_token:
        return
    token = await find_refresh_token(session, raw_token)
    if token is None:
        return
    revoked = await revoke_family(session, token.family_id, RevocationReason.LOGOUT)
    if revoked:
        record_event(
            session,
            AuditEvent.LOGOUT,
            client=client,
            actor_user_id=token.user_id,
            target_user_id=token.user_id,
            details={"session_id": str(token.family_id)},
        )
    await session.commit()


async def change_password(
    session: AsyncSession,
    settings: Settings,
    *,
    principal: AuthenticatedUser,
    current_password: str,
    new_password: str,
    client: ClientInfo,
) -> None:
    """Change the caller's password and sign out every other session they have."""
    user = await session.get(User, principal.id, with_for_update=True)
    if user is None or not await to_thread.run_sync(verify_password, current_password, user.password_hash):
        raise InvalidInputError("current_password", "The current password is incorrect.")
    if reason := password_policy_violation(
        new_password, min_length=settings.PASSWORD_MIN_LENGTH, email=user.email
    ):
        raise InvalidInputError("new_password", reason)
    if new_password == current_password:
        raise InvalidInputError("new_password", "The new password must be different from the current one.")

    user.password_hash = await to_thread.run_sync(hash_password, new_password)
    user.password_changed_at = datetime.now(UTC)
    revoked = await revoke_user_sessions(
        session, user.id, RevocationReason.PASSWORD_CHANGED, keep_family_id=principal.session_id
    )
    record_event(
        session,
        AuditEvent.PASSWORD_CHANGED,
        client=client,
        actor_user_id=user.id,
        target_user_id=user.id,
        details={"revoked_sessions": revoked},
    )
    await session.commit()
