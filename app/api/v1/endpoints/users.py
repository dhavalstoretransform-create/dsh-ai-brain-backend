"""User and role management endpoints. Every route checks a permission on the server."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import ClientDep, DbSession, SettingsDep, require_permission
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.users import service
from app.modules.users.permissions import Permissions
from app.modules.users.schemas import (
    RolePermissionsUpdate,
    RoleResponse,
    UserCreate,
    UserPage,
    UserResponse,
    UserStatusUpdate,
    UserUpdate,
)

users_router = APIRouter(prefix="/users", tags=["users"])
roles_router = APIRouter(prefix="/roles", tags=["roles"])


UsersReader = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_READ))]
UsersCreator = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_CREATE))]
UsersEditor = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_UPDATE))]
UsersDeactivator = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_DEACTIVATE))]
RolesReader = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.ROLES_READ))]
RolesManager = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.ROLES_MANAGE))]


@users_router.get("", response_model=UserPage)
async def list_users(
    _: UsersReader,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    is_active: bool | None = None,
) -> UserPage:
    return await service.list_users(
        session, page=page, page_size=page_size, search=search, is_active=is_active
    )


@users_router.get("/{user_id}", response_model=UserResponse)
async def get_user(user_id: uuid.UUID, _: UsersReader, session: DbSession) -> UserResponse:
    return await service.get_user(session, user_id)


@users_router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate,
    actor: UsersCreator,
    session: DbSession,
    settings: SettingsDep,
    client: ClientDep,
) -> UserResponse:
    return await service.create_user(session, settings, actor=actor, data=body, client=client)


@users_router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: uuid.UUID,
    body: UserUpdate,
    actor: UsersEditor,
    session: DbSession,
    client: ClientDep,
) -> UserResponse:
    return await service.update_user(session, actor=actor, user_id=user_id, data=body, client=client)


@users_router.patch("/{user_id}/status", response_model=UserResponse)
async def set_user_status(
    user_id: uuid.UUID,
    body: UserStatusUpdate,
    actor: UsersDeactivator,
    session: DbSession,
    client: ClientDep,
) -> UserResponse:
    return await service.set_user_status(session, actor=actor, user_id=user_id, data=body, client=client)


@roles_router.get("", response_model=list[RoleResponse])
async def list_roles(_: RolesReader, session: DbSession) -> list[RoleResponse]:
    return await service.list_roles(session)


@roles_router.put("/{role_name}/permissions", response_model=RoleResponse)
async def set_role_permissions(
    role_name: str,
    body: RolePermissionsUpdate,
    actor: RolesManager,
    session: DbSession,
    client: ClientDep,
) -> RoleResponse:
    return await service.set_role_permissions(
        session, actor=actor, role_name=role_name, codes=body.permissions, client=client
    )
