"""seed initial roles and permissions

Revision ID: 0002_seed_roles_permissions
Revises: 0001_auth_schema
Create Date: 2026-12-21 12:00:00

Data is copied here literally (not imported from app code) so this migration produces the
same result forever, even after app.modules.users.permissions changes. Later changes to
roles or permissions get their own migration or go through the roles API.
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_seed_roles_permissions"
down_revision: str | Sequence[str] | None = "0001_auth_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS = {
    "users.read": "View user accounts",
    "users.create": "Create user accounts",
    "users.update": "Edit user accounts and their roles",
    "users.deactivate": "Activate and deactivate user accounts",
    "roles.read": "View roles and their permissions",
    "roles.manage": "Change which permissions a role grants",
    "knowledge.read": "Use the knowledge base",
    "knowledge.manage": "Add and manage knowledge sources",
    "agents.manage": "Configure AI agents",
    "system.manage": "Manage system-level settings",
}

_USER_ADMIN = ["users.read", "users.create", "users.update", "users.deactivate", "roles.read"]

ROLES = {
    "super_admin": ("Full platform access, including system settings", list(PERMISSIONS)),
    "owner": (
        "Business owner: manages staff, roles, knowledge and agents",
        [*_USER_ADMIN, "roles.manage", "knowledge.read", "knowledge.manage", "agents.manage"],
    ),
    "admin": (
        "Administrator: manages users, knowledge and agents",
        [*_USER_ADMIN, "knowledge.read", "knowledge.manage", "agents.manage"],
    ),
    "coach": ("Coach: uses the knowledge base", ["knowledge.read"]),
    "member": ("Member: uses the knowledge base", ["knowledge.read"]),
}

permissions_table = sa.table(
    "permissions", sa.column("id", sa.Uuid), sa.column("code", sa.String), sa.column("description", sa.String)
)
roles_table = sa.table(
    "roles",
    sa.column("id", sa.Uuid),
    sa.column("name", sa.String),
    sa.column("description", sa.String),
    sa.column("is_system", sa.Boolean),
)
role_permissions_table = sa.table(
    "role_permissions",
    sa.column("id", sa.Uuid),
    sa.column("role_id", sa.Uuid),
    sa.column("permission_id", sa.Uuid),
)


def upgrade() -> None:
    permission_ids = {code: uuid.uuid4() for code in PERMISSIONS}
    role_ids = {name: uuid.uuid4() for name in ROLES}

    op.bulk_insert(
        permissions_table,
        [
            {"id": permission_ids[code], "code": code, "description": text}
            for code, text in PERMISSIONS.items()
        ],
    )
    op.bulk_insert(
        roles_table,
        [
            {"id": role_ids[name], "name": name, "description": text, "is_system": True}
            for name, (text, _) in ROLES.items()
        ],
    )
    op.bulk_insert(
        role_permissions_table,
        [
            {"id": uuid.uuid4(), "role_id": role_ids[name], "permission_id": permission_ids[code]}
            for name, (_, codes) in ROLES.items()
            for code in codes
        ],
    )


def downgrade() -> None:
    # Fails (FK RESTRICT) while any user still holds one of these roles: that is intended.
    op.execute(
        role_permissions_table.delete().where(
            role_permissions_table.c.role_id.in_(
                sa.select(roles_table.c.id).where(roles_table.c.name.in_(list(ROLES)))
            )
        )
    )
    op.execute(roles_table.delete().where(roles_table.c.name.in_(list(ROLES))))
    op.execute(permissions_table.delete().where(permissions_table.c.code.in_(list(PERMISSIONS))))
