"""Permission codes, and the initial role definitions used by the seed migration.

Application code checks permission codes (``require_permission(Permissions.USERS_READ)``),
never role names. Which roles hold which permissions is data in PostgreSQL; the mapping
below is only the initial seed (migrations ``0002_seed_roles_permissions`` and, for
``knowledge.approve``, ``0004_kms_seed``).

Owner deliberately does not hold every permission: private member and coaching records
(later stages) are protected by resource-level checks, not by a global "see everything" role.
"""

from enum import StrEnum


class Permissions(StrEnum):
    USERS_READ = "users.read"
    USERS_CREATE = "users.create"
    USERS_UPDATE = "users.update"
    USERS_DEACTIVATE = "users.deactivate"
    ROLES_READ = "roles.read"
    ROLES_MANAGE = "roles.manage"
    KNOWLEDGE_READ = "knowledge.read"
    KNOWLEDGE_MANAGE = "knowledge.manage"
    KNOWLEDGE_APPROVE = "knowledge.approve"
    AGENTS_MANAGE = "agents.manage"
    SYSTEM_MANAGE = "system.manage"


PERMISSION_DESCRIPTIONS: dict[Permissions, str] = {
    Permissions.USERS_READ: "View user accounts",
    Permissions.USERS_CREATE: "Create user accounts",
    Permissions.USERS_UPDATE: "Edit user accounts and their roles",
    Permissions.USERS_DEACTIVATE: "Activate and deactivate user accounts",
    Permissions.ROLES_READ: "View roles and their permissions",
    Permissions.ROLES_MANAGE: "Change which permissions a role grants",
    Permissions.KNOWLEDGE_READ: "Use the knowledge base",
    Permissions.KNOWLEDGE_MANAGE: "Add and manage knowledge sources",
    Permissions.KNOWLEDGE_APPROVE: "Approve, reject and activate knowledge content",
    Permissions.AGENTS_MANAGE: "Configure AI agents",
    Permissions.SYSTEM_MANAGE: "Manage system-level settings",
}

SUPER_ADMIN_ROLE = "super_admin"  # the only role name code needs (last-super-admin guard)

_ALL = frozenset(Permissions)
_USER_ADMIN = frozenset(
    {
        Permissions.USERS_READ,
        Permissions.USERS_CREATE,
        Permissions.USERS_UPDATE,
        Permissions.USERS_DEACTIVATE,
        Permissions.ROLES_READ,
    }
)

INITIAL_ROLES: dict[str, tuple[str, frozenset[Permissions]]] = {
    SUPER_ADMIN_ROLE: ("Full platform access, including system settings", _ALL),
    "owner": (
        "Business owner: manages staff, roles, knowledge and agents",
        _USER_ADMIN
        | {
            Permissions.ROLES_MANAGE,
            Permissions.KNOWLEDGE_READ,
            Permissions.KNOWLEDGE_MANAGE,
            Permissions.KNOWLEDGE_APPROVE,
            Permissions.AGENTS_MANAGE,
        },
    ),
    "admin": (
        "Administrator: manages users, knowledge and agents",
        _USER_ADMIN | {Permissions.KNOWLEDGE_READ, Permissions.KNOWLEDGE_MANAGE, Permissions.AGENTS_MANAGE},
    ),
    "coach": ("Coach: uses the knowledge base", frozenset({Permissions.KNOWLEDGE_READ})),
    "member": ("Member: uses the knowledge base", frozenset({Permissions.KNOWLEDGE_READ})),
}

DEFAULT_ROLE = "member"
