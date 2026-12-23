"""Write audit events. Events are added to the caller's session and committed with its work."""

import logging
import uuid
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.logging import request_id_ctx
from app.modules.audit.models import AuditLog

logger = logging.getLogger("app.audit")

# Keys that must never be written to an audit entry, even by mistake.
_FORBIDDEN_DETAIL_KEYS = frozenset({"password", "new_password", "current_password", "token", "authorization"})


class AuditEvent(StrEnum):  # values are event names, not secrets
    LOGIN_SUCCEEDED = "auth.login_succeeded"
    LOGIN_FAILED = "auth.login_failed"
    LOGIN_RATE_LIMITED = "auth.login_rate_limited"
    LOGOUT = "auth.logout"
    TOKEN_REFRESHED = "auth.token_refreshed"  # noqa: S105
    TOKEN_REUSE_DETECTED = "auth.token_reuse_detected"  # noqa: S105
    PASSWORD_CHANGED = "auth.password_changed"  # noqa: S105
    USER_CREATED = "users.created"
    USER_UPDATED = "users.updated"
    USER_ACTIVATED = "users.activated"
    USER_DEACTIVATED = "users.deactivated"
    ROLES_ASSIGNED = "users.roles_assigned"
    ROLE_PERMISSIONS_CHANGED = "roles.permissions_changed"
    RETRIEVAL_EVENTS_PURGED = "knowledge.retrieval_events_purged"  # Stage 3.8.2 retention purge


def record_event(
    session: AsyncSession,
    event: AuditEvent,
    *,
    client: ClientInfo | None = None,
    actor_user_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    safe_details = {k: v for k, v in (details or {}).items() if k.lower() not in _FORBIDDEN_DETAIL_KEYS}
    session.add(
        AuditLog(
            event_type=event.value,
            actor_user_id=actor_user_id,
            target_user_id=target_user_id,
            ip_address=client.ip_address if client else None,
            user_agent=client.user_agent if client else None,
            request_id=request_id_ctx.get(),
            details=safe_details,
        )
    )
    # Mirror to the application log (ids and event type only) for log-based alerting.
    logger.info("audit %s actor=%s target=%s", event.value, actor_user_id, target_user_id)
