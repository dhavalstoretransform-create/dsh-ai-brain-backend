"""User management and the authorization rules that protect it.

Escalation rules (no role names hard-coded):
* You can only assign a role whose permissions you already hold.
* You can only manage (edit, re-role, deactivate) a user whose permissions are a subset of yours.
* You cannot change your own roles or status, or the permissions of a role you hold.
* The super_admin role's permissions are fixed, and the last active super admin cannot be
  deactivated or demoted (guarded by an advisory lock against concurrent requests).
"""

import uuid
from dataclasses import dataclass

from anyio import to_thread
from sqlalchemy import delete, distinct, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.config import Settings
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, PermissionDeniedError
from app.core.security import hash_password, password_policy_violation
from app.modules.audit.service import AuditEvent, record_event
from app.modules.authentication.models import RefreshToken, RevocationReason
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.authentication.sessions import revoke_user_sessions
from app.modules.users.models import Permission, Role, RolePermission, User, UserRole
from app.modules.users.permissions import SUPER_ADMIN_ROLE
from app.modules.users.schemas import (
    RoleResponse,
    UserCreate,
    UserPage,
    UserResponse,
    UserStatusUpdate,
    UserUpdate,
)


def normalize_email(email: str) -> str:
    return email.strip().lower()


# --- Queries ---------------------------------------------------------------------------


def _user_roles_subquery():
    return (
        select(func.array_agg(Role.name))
        .select_from(UserRole)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )


def _user_permissions_subquery():
    return (
        select(func.array_agg(distinct(Permission.code)))
        .select_from(UserRole)
        .join(RolePermission, RolePermission.role_id == UserRole.role_id)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(UserRole.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )


def _role_permissions_subquery():
    return (
        select(func.array_agg(Permission.code))
        .select_from(RolePermission)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(RolePermission.role_id == Role.id)
        .correlate(Role)
        .scalar_subquery()
    )


async def load_principal(
    session: AsyncSession, user_id: uuid.UUID, session_id: uuid.UUID
) -> AuthenticatedUser | None:
    """The active user with roles and permissions, if their session is still valid. One query."""
    session_active = exists().where(
        RefreshToken.family_id == session_id,
        RefreshToken.user_id == user_id,
        RefreshToken.revoked_at.is_(None),
        RefreshToken.expires_at > func.now(),
    )
    row = (
        await session.execute(
            select(User, _user_roles_subquery(), _user_permissions_subquery()).where(
                User.id == user_id, User.is_active.is_(True), session_active
            )
        )
    ).one_or_none()
    if row is None:
        return None
    user, roles, permissions = row
    return AuthenticatedUser(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        is_verified=user.is_verified,
        last_login_at=user.last_login_at,
        roles=frozenset(roles or ()),
        permissions=frozenset(permissions or ()),
        session_id=session_id,
    )


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return (
        await session.execute(select(User).where(User.email == normalize_email(email)))
    ).scalar_one_or_none()


@dataclass(frozen=True, slots=True)
class _Access:
    roles: frozenset[str]
    permissions: frozenset[str]


async def _user_access(session: AsyncSession, user_id: uuid.UUID) -> _Access:
    row = (
        await session.execute(
            select(_user_roles_subquery(), _user_permissions_subquery())
            .select_from(User)
            .where(User.id == user_id)
        )
    ).one()
    return _Access(roles=frozenset(row[0] or ()), permissions=frozenset(row[1] or ()))


async def _roles_by_name(session: AsyncSession, names: set[str]) -> dict[str, tuple[Role, frozenset[str]]]:
    rows = (
        await session.execute(select(Role, _role_permissions_subquery()).where(Role.name.in_(names)))
    ).all()
    found = {role.name: (role, frozenset(perms or ())) for role, perms in rows}
    if unknown := sorted(names - found.keys()):
        raise InvalidInputError("roles", f"Unknown role: {unknown[0]}.")
    return found


def _to_response(user: User, roles: list[str] | frozenset[str] | None) -> UserResponse:
    return UserResponse(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        is_active=user.is_active,
        is_verified=user.is_verified,
        roles=sorted(roles or ()),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


# --- Authorization rules --------------------------------------------------------------


def _ensure_can_grant(actor: AuthenticatedUser | None, roles: dict[str, tuple[Role, frozenset[str]]]) -> None:
    if actor is None:  # trusted bootstrap (scripts/create_super_admin.py)
        return
    for name, (_, permissions) in sorted(roles.items()):
        if not permissions <= actor.permissions:
            raise PermissionDeniedError(f"You cannot assign the role '{name}'.")


def _ensure_can_manage(
    actor: AuthenticatedUser, target_id: uuid.UUID, target: _Access, *, allow_self: bool
) -> None:
    if target_id == actor.id and not allow_self:
        raise PermissionDeniedError("You cannot change your own roles or account status.")
    if not target.permissions <= actor.permissions:
        raise PermissionDeniedError("You cannot manage a user who has permissions you do not have.")


async def _ensure_not_last_super_admin(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("super_admin_guard", 0))))
    others = (
        await session.execute(
            select(func.count(distinct(User.id)))
            .select_from(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.name == SUPER_ADMIN_ROLE, User.is_active.is_(True), User.id != user_id)
        )
    ).scalar_one()
    if others == 0:
        raise ConflictError(
            "This is the last active super administrator and cannot be deactivated or demoted."
        )


def _check_password(settings: Settings, password: str, email: str) -> None:
    if reason := password_policy_violation(password, min_length=settings.PASSWORD_MIN_LENGTH, email=email):
        raise InvalidInputError("password", reason)


# --- Commands ---------------------------------------------------------------------------


async def create_user(
    session: AsyncSession,
    settings: Settings,
    *,
    actor: AuthenticatedUser | None,
    data: UserCreate,
    client: ClientInfo | None,
) -> UserResponse:
    email = normalize_email(str(data.email))
    _check_password(settings, data.password, email)
    roles = await _roles_by_name(session, set(data.roles))
    _ensure_can_grant(actor, roles)
    if await get_user_by_email(session, email) is not None:
        raise ConflictError("A user with this email already exists.")

    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=await to_thread.run_sync(hash_password, data.password),
        first_name=data.first_name,
        last_name=data.last_name,
        is_verified=data.is_verified,
    )
    session.add(user)
    await session.flush()
    actor_id = actor.id if actor else None
    for role, _ in roles.values():
        session.add(UserRole(user_id=user.id, role_id=role.id, granted_by_id=actor_id))
    record_event(
        session, AuditEvent.USER_CREATED, client=client, actor_user_id=actor_id, target_user_id=user.id
    )
    record_event(
        session,
        AuditEvent.ROLES_ASSIGNED,
        client=client,
        actor_user_id=actor_id,
        target_user_id=user.id,
        details={"added": sorted(roles), "removed": []},
    )
    await session.commit()
    return _to_response(user, roles.keys())


async def update_user(
    session: AsyncSession,
    *,
    actor: AuthenticatedUser,
    user_id: uuid.UUID,
    data: UserUpdate,
    client: ClientInfo,
) -> UserResponse:
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        raise NotFoundError("User not found.")
    current = await _user_access(session, user_id)
    _ensure_can_manage(actor, user_id, current, allow_self=data.roles is None)

    changed: list[str] = []
    if data.email is not None and (email := normalize_email(str(data.email))) != user.email:
        if await get_user_by_email(session, email) is not None:
            raise ConflictError("A user with this email already exists.")
        user.email = email
        changed.append("email")
    for field in ("first_name", "last_name", "is_verified"):
        value = getattr(data, field)
        if value is not None and value != getattr(user, field):
            setattr(user, field, value)
            changed.append(field)

    roles_now = current.roles
    if data.roles is not None and set(data.roles) != current.roles:
        wanted = await _roles_by_name(session, set(data.roles))
        _ensure_can_grant(actor, wanted)
        if SUPER_ADMIN_ROLE in current.roles and SUPER_ADMIN_ROLE not in wanted and user.is_active:
            await _ensure_not_last_super_admin(session, user_id)
        added, removed = wanted.keys() - current.roles, current.roles - wanted.keys()
        if removed:
            removed_ids = select(Role.id).where(Role.name.in_(removed))
            await session.execute(
                delete(UserRole).where(UserRole.user_id == user_id, UserRole.role_id.in_(removed_ids))
            )
        for name in added:
            session.add(UserRole(user_id=user_id, role_id=wanted[name][0].id, granted_by_id=actor.id))
        record_event(
            session,
            AuditEvent.ROLES_ASSIGNED,
            client=client,
            actor_user_id=actor.id,
            target_user_id=user_id,
            details={"added": sorted(added), "removed": sorted(removed)},
        )
        roles_now = frozenset(wanted)

    if changed:
        record_event(
            session,
            AuditEvent.USER_UPDATED,
            client=client,
            actor_user_id=actor.id,
            target_user_id=user_id,
            details={"fields": changed},
        )
    await session.commit()
    return _to_response(user, roles_now)


async def set_user_status(
    session: AsyncSession,
    *,
    actor: AuthenticatedUser,
    user_id: uuid.UUID,
    data: UserStatusUpdate,
    client: ClientInfo,
) -> UserResponse:
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        raise NotFoundError("User not found.")
    current = await _user_access(session, user_id)
    _ensure_can_manage(actor, user_id, current, allow_self=False)
    if user.is_active == data.is_active:
        return _to_response(user, current.roles)

    if data.is_active:
        user.is_active = True
        record_event(
            session, AuditEvent.USER_ACTIVATED, client=client, actor_user_id=actor.id, target_user_id=user_id
        )
    else:
        if SUPER_ADMIN_ROLE in current.roles:
            await _ensure_not_last_super_admin(session, user_id)
        user.is_active = False
        revoked = await revoke_user_sessions(session, user_id, RevocationReason.USER_DEACTIVATED)
        record_event(
            session,
            AuditEvent.USER_DEACTIVATED,
            client=client,
            actor_user_id=actor.id,
            target_user_id=user_id,
            details={"revoked_sessions": revoked},
        )
    await session.commit()
    return _to_response(user, current.roles)


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> UserResponse:
    row = (
        await session.execute(select(User, _user_roles_subquery()).where(User.id == user_id))
    ).one_or_none()
    if row is None:
        raise NotFoundError("User not found.")
    return _to_response(row[0], row[1])


async def list_users(
    session: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None,
    is_active: bool | None,
) -> UserPage:
    filters = []
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        filters.append(
            or_(
                User.email.ilike(pattern, escape="\\"),
                User.first_name.ilike(pattern, escape="\\"),
                User.last_name.ilike(pattern, escape="\\"),
            )
        )
    if is_active is not None:
        filters.append(User.is_active.is_(is_active))

    total = (await session.execute(select(func.count()).select_from(User).where(*filters))).scalar_one()
    rows = (
        await session.execute(
            select(User, _user_roles_subquery())
            .where(*filters)
            .order_by(User.created_at.desc(), User.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return UserPage(
        items=[_to_response(user, roles) for user, roles in rows], total=total, page=page, page_size=page_size
    )


# --- Roles ------------------------------------------------------------------------------


async def list_roles(session: AsyncSession) -> list[RoleResponse]:
    rows = (await session.execute(select(Role, _role_permissions_subquery()).order_by(Role.name))).all()
    return [
        RoleResponse(
            name=r.name, description=r.description, is_system=r.is_system, permissions=sorted(p or ())
        )
        for r, p in rows
    ]


async def set_role_permissions(
    session: AsyncSession,
    *,
    actor: AuthenticatedUser,
    role_name: str,
    codes: list[str],
    client: ClientInfo,
) -> RoleResponse:
    role = (
        await session.execute(select(Role).where(Role.name == role_name).with_for_update())
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("Role not found.")
    if role.name == SUPER_ADMIN_ROLE:
        raise PermissionDeniedError("The super_admin role's permissions cannot be changed.")
    if role.name in actor.roles:
        raise PermissionDeniedError("You cannot change the permissions of a role you hold.")

    wanted = set(codes)
    known = {
        p.code: p
        for p in (await session.execute(select(Permission).where(Permission.code.in_(wanted)))).scalars()
    }
    if unknown := sorted(wanted - known.keys()):
        raise InvalidInputError("permissions", f"Unknown permission: {unknown[0]}.")
    current = set(
        (
            await session.execute(
                select(Permission.code)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .where(RolePermission.role_id == role.id)
            )
        ).scalars()
    )
    added, removed = wanted - current, current - wanted
    if not (added | removed) <= actor.permissions:
        raise PermissionDeniedError("You can only grant or remove permissions that you hold.")

    if removed:
        removed_ids = select(Permission.id).where(Permission.code.in_(removed))
        await session.execute(
            delete(RolePermission).where(
                RolePermission.role_id == role.id, RolePermission.permission_id.in_(removed_ids)
            )
        )
    for code in added:
        session.add(RolePermission(role_id=role.id, permission_id=known[code].id))
    if added or removed:
        record_event(
            session,
            AuditEvent.ROLE_PERMISSIONS_CHANGED,
            client=client,
            actor_user_id=actor.id,
            details={"role": role.name, "added": sorted(added), "removed": sorted(removed)},
        )
    await session.commit()
    return RoleResponse(
        name=role.name, description=role.description, is_system=role.is_system, permissions=sorted(wanted)
    )
