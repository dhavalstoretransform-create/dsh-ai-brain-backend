"""Failed-login rate limiting backed by PostgreSQL (shared by every API instance).

* Failures are counted per email and per client IP in a sliding window
  (``LOGIN_FAILURE_WINDOW_SECONDS``). At the threshold, further attempts for that email
  or IP are refused with 429 until enough failures age out of the window. There is no
  permanent lockout, so an attacker cannot lock a real user out for good.
* Refused attempts are not recorded, so a blocked attacker cannot extend the block.
* A transaction-scoped advisory lock per email serialises concurrent attempts for the
  same account, so parallel requests cannot slip past the threshold.
* All time arithmetic happens in SQL against the database clock.
"""

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import RateLimitedError
from app.modules.authentication.models import LoginAttempt

_RETRY_AFTER_SQL = text(
    """
    SELECT CEIL(EXTRACT(EPOCH FROM (created_at + make_interval(secs => :window) - now())))::int
    FROM login_attempts
    WHERE {column} = :value AND created_at > now() - make_interval(secs => :window)
    ORDER BY created_at DESC
    OFFSET :offset LIMIT 1
    """
)


class LoginRateLimiter:
    def __init__(self, settings: Settings) -> None:
        self._window = settings.LOGIN_FAILURE_WINDOW_SECONDS
        self._max_per_email = settings.LOGIN_MAX_FAILURES_PER_EMAIL
        self._max_per_ip = settings.LOGIN_MAX_FAILURES_PER_IP

    async def lock(self, session: AsyncSession, email: str) -> None:
        """Serialise attempts for one email until the transaction ends."""
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"login:{email}", 0))))

    async def ensure_allowed(self, session: AsyncSession, email: str, ip_address: str) -> None:
        since = func.now() - func.make_interval(0, 0, 0, 0, 0, 0, self._window)
        email_count = (
            select(func.count())
            .select_from(LoginAttempt)
            .where(LoginAttempt.email == email, LoginAttempt.created_at > since)
            .scalar_subquery()
        )
        ip_count = (
            select(func.count())
            .select_from(LoginAttempt)
            .where(LoginAttempt.ip_address == ip_address, LoginAttempt.created_at > since)
            .scalar_subquery()
        )
        row = (await session.execute(select(email_count, ip_count))).one()
        by_email, by_ip = int(row[0]), int(row[1])

        if by_email >= self._max_per_email:
            raise RateLimitedError(await self._retry_after(session, "email", email, self._max_per_email))
        if by_ip >= self._max_per_ip:
            raise RateLimitedError(
                await self._retry_after(session, "ip_address", ip_address, self._max_per_ip)
            )

    async def record_failure(self, session: AsyncSession, email: str, ip_address: str) -> None:
        session.add(LoginAttempt(email=email, ip_address=ip_address))

    async def clear(self, session: AsyncSession, email: str) -> None:
        """After a successful login, forget that account's earlier failures (IP counts stay)."""
        await session.execute(delete(LoginAttempt).where(LoginAttempt.email == email))

    async def _retry_after(self, session: AsyncSession, column: str, value: str, limit: int) -> int:
        # When the limit-th most recent failure leaves the window, the count drops below the limit.
        statement = text(_RETRY_AFTER_SQL.text.format(column=column))  # column is one of two literals
        seconds = (
            await session.execute(statement, {"value": value, "window": self._window, "offset": limit - 1})
        ).scalar()
        return max(1, int(seconds or 1))


async def purge_expired_login_attempts(session: AsyncSession, settings: Settings) -> int:
    """Delete failures older than the window (they no longer count). For a periodic job."""
    since = func.now() - func.make_interval(0, 0, 0, 0, 0, 0, settings.LOGIN_FAILURE_WINDOW_SECONDS)
    result = await session.execute(delete(LoginAttempt).where(LoginAttempt.created_at <= since))
    return int(getattr(result, "rowcount", 0) or 0)
