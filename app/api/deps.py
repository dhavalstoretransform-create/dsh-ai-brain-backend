"""Shared FastAPI dependencies: settings, database session, client info, authentication, RBAC.

Authorization is always decided here, on the server, from database state:
* ``get_current_user`` validates the access token, then loads the user, their roles and
  permissions, and checks that the token's session (refresh-token family) is still active.
  Deactivation, logout and role changes therefore apply on the very next request.
* ``require_permission(...)`` is the normal way to protect an endpoint. ``require_role``
  exists for rare cases; prefer permissions so roles stay data, not code.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import decode_access_token
from app.database.session import get_db_session
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.users.service import load_principal


def get_app_settings(request: Request) -> Settings:
    """The settings the running app was created with (tests can pass their own)."""
    return request.app.state.settings


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
ClientDep = Annotated[ClientInfo, Depends(ClientInfo.from_request)]

_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    settings: SettingsDep,
    session: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthenticatedUser:
    if credentials is None:
        raise AuthenticationError()
    claims = decode_access_token(settings, credentials.credentials)
    user = await load_principal(session, claims.user_id, claims.session_id)
    if user is None:  # unknown, deactivated, or session revoked/expired
        raise AuthenticationError("Invalid or expired token.")
    return user


# Alias with the intent spelled out, for router-level ``dependencies=[Depends(...)]``.
require_authenticated_user = get_current_user

CurrentUser = Annotated[AuthenticatedUser, Depends(get_current_user)]


def require_permission(*codes: str) -> Callable[[AuthenticatedUser], Awaitable[AuthenticatedUser]]:
    """Dependency factory: the caller must hold every listed permission."""

    async def _check(user: CurrentUser) -> AuthenticatedUser:
        if not user.has_permission(*codes):
            raise PermissionDeniedError()
        return user

    return _check


def require_role(*names: str) -> Callable[[AuthenticatedUser], Awaitable[AuthenticatedUser]]:
    """Dependency factory: the caller must hold at least one listed role."""

    async def _check(user: CurrentUser) -> AuthenticatedUser:
        if not user.has_role(*names):
            raise PermissionDeniedError()
        return user

    return _check
