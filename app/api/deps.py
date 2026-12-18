"""Shared FastAPI dependencies: settings, database session, auth and RBAC."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import decode_token
from app.database.session import get_db_session
from app.modules.authentication.schemas import Principal, Role

SettingsDep = Annotated[Settings, Depends(get_settings)]
DbSession = Annotated[AsyncSession, Depends(get_db_session)]

_bearer = HTTPBearer(auto_error=False)


def get_current_principal(
    settings: SettingsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    if credentials is None:
        raise AuthenticationError()
    claims = decode_token(settings, credentials.credentials, expected_type="access")
    known_roles = {role.value for role in Role}
    roles = frozenset(Role(r) for r in claims.get("roles", []) if r in known_roles)
    return Principal(subject=str(claims["sub"]), roles=roles)


CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def require_roles(*roles: Role) -> Callable[[Principal], Principal]:
    """Dependency factory: ``Depends(require_roles(Role.ADMIN))``."""

    def _check(principal: CurrentPrincipal) -> Principal:
        if not principal.has_any_role(*roles):
            raise PermissionDeniedError()
        return principal

    return _check
