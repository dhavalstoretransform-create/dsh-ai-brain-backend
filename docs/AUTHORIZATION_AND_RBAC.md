# Authorization and RBAC

What an authenticated user may do. Authorization is decided **only on the server**, from database
state, on every request. Frontend guards hide screens for convenience and are never relied on.

## Model

```
users ──< user_roles >── roles ──< role_permissions >── permissions
```

* A user can hold several roles. A role grants a set of permissions. A user's permissions are the
  union of their roles' permissions.
* Roles and permissions are rows in PostgreSQL. Code checks **permission codes**, never role names
  (the one exception is the last-super-admin guard).
* Permission codes live in `app/modules/users/permissions.py` (`Permissions` enum).

## Initial roles (seed migrations `0002_seed_roles_permissions` and `0004_kms_seed`)

| Permission | super_admin | owner | admin | coach | member |
|---|:-:|:-:|:-:|:-:|:-:|
| `users.read` | ✓ | ✓ | ✓ | | |
| `users.create` | ✓ | ✓ | ✓ | | |
| `users.update` | ✓ | ✓ | ✓ | | |
| `users.deactivate` | ✓ | ✓ | ✓ | | |
| `roles.read` | ✓ | ✓ | ✓ | | |
| `roles.manage` | ✓ | ✓ | | | |
| `knowledge.read` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `knowledge.manage` | ✓ | ✓ | ✓ | | |
| `knowledge.approve` | ✓ | ✓ | | | |
| `agents.manage` | ✓ | ✓ | ✓ | | |
| `system.manage` | ✓ | | | | |

`knowledge.approve` (Stage 3.1) separates approving and activating knowledge content from
registering it. See [stage-3/KMS_SECURITY_AND_ACCESS_CONTROL.md](stage-3/KMS_SECURITY_AND_ACCESS_CONTROL.md).

**Owner is not "see everything".** No permission grants access to private member or coaching
records. When those records arrive, each will be protected by a resource-level check (for example
"the member themself, or their assigned coach"), applied in the service that loads the record.
Holding a powerful role does not bypass that check.

## Dependencies (`app/api/deps.py`)

| Dependency | Use |
|---|---|
| `get_current_user` / `CurrentUser` | Any signed-in user; returns `AuthenticatedUser` |
| `require_authenticated_user` | Same, for `dependencies=[Depends(...)]` on a router |
| `require_permission(*codes)` | Caller must hold **every** listed permission (403 otherwise) |
| `require_role(*names)` | Caller must hold **any** listed role. Prefer permissions |

```python
UsersReader = Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_READ))]


@router.get("/users")
async def list_users(_: UsersReader, session: DbSession) -> UserPage: ...
```

## Escalation rules (`app/modules/users/service.py`)

These rules prevent privilege escalation without hard-coding a role hierarchy:

1. **Grant only what you hold.** You can assign a role only if you already hold every permission it
   grants. An admin therefore cannot create an owner or super_admin; an owner cannot create a super_admin.
2. **Manage only your subset.** You can edit, re-role or (de)activate a user only if their permissions
   are a subset of yours. An admin cannot deactivate an owner.
3. **Not yourself.** You cannot change your own roles or account status (you can edit your name).
4. **Role permissions.** Changing a role's permissions (`PUT /roles/{name}/permissions`, needs
   `roles.manage`) is limited to permissions you hold; you cannot edit a role you hold; the
   `super_admin` role is fixed.
5. **Last super admin.** The last active super administrator cannot be deactivated or demoted. A
   PostgreSQL advisory lock makes this hold under concurrent requests.

Role and permission changes apply on the user's next request (permissions are loaded per request).

## Adding a permission

1. Add it to `Permissions` and `PERMISSION_DESCRIPTIONS`.
2. Write an Alembic data migration that inserts it into `permissions` and grants it to the right roles
   (copy literal values into the migration; do not import app code).
3. Protect the endpoint with `require_permission(Permissions.NEW_CODE)`.
4. Add tests for 401 (anonymous), 403 (missing permission) and 200.
