# Stage 3.1 – KMS Migration Guide

| Revision | Kind | What it does |
|---|---|---|
| `0003_kms_schema` | schema, additive | Creates 13 tables (`knowledge_*`, `ingestion_*`), their indexes and constraints, 3 trigger functions and 5 triggers. Touches no existing table. |
| `0004_kms_seed` | data, idempotent | Adds permission `knowledge.approve` (super_admin and owner), 5 inactive agents and 10 sources in `pending_review`. `ON CONFLICT DO NOTHING` everywhere. |

Chain: `0001_auth_schema` → `0002_seed_roles_permissions` → `0003_kms_schema` → `0004_kms_seed` (head).

Migrations never run at application startup. Apply them explicitly.

## What was verified (local Docker PostgreSQL only)

* Upgrade from `0002` to head; downgrade to `0002`; upgrade again (main and `_test` databases).
* `alembic check`: no differences between models and schema after upgrade.
* Seed idempotence: `stamp 0003_kms_schema` + `upgrade head` with the rows present gives the same
  counts and does not overwrite edited rows (automated test).
* Downgrade to `0002` keeps Stage 2 data (users) and restores the 10 Stage 2 permissions (automated test).
* Offline SQL (`upgrade 0002_seed_roles_permissions:head --sql`) renders. It contains no `DROP`,
  `DELETE`, `TRUNCATE`, and no `ALTER` of a Stage 2 table.

**Neon development: migrated on 2026-12-21** (owner-authorised, after the M1 fix).
* `0002_seed_roles_permissions` → `0004_kms_seed`, and `alembic check` reports no drift.
* Read-only verification passed 13/13: 13 tables, 35 FKs / 73 CHECKs / 11 UNIQUE / 56 indexes, 5 triggers
  including the M1 fix, 10 `pending_review` sources, 5 inactive agents, 0 access rules.
* Stage 2 data unchanged: 5 users (row fingerprint identical), 5 roles, 5 role assignments, 19 refresh
  tokens, 39 audit rows.
* The only Stage 2-table changes were the intended ones: `knowledge.approve` added (permissions
  10 → 11), granted to owner and super_admin (role_permissions 29 → 31).
* A Neon branch backup was not created by the agent (no console access). Neon point-in-time restore
  is the fallback.

Production has not been migrated.

## Applying to an environment (for example Neon development)

1. **Authorisation.** Get explicit approval for the target environment.
2. **Backup.** On Neon, create a branch (or use point-in-time restore) of the target database before
   migrating.
3. **Check the target without printing credentials.**
   ```powershell
   .\venv\Scripts\alembic.exe current      # expected: 0002_seed_roles_permissions
   ```
4. **Preview the SQL** (no connection needed):
   ```powershell
   .\venv\Scripts\alembic.exe upgrade 0002_seed_roles_permissions:head --sql > kms_upgrade.sql
   ```
   Review it, then delete the file. It contains no secrets, but it does not belong in the repository.
5. **Apply.**
   ```powershell
   .\venv\Scripts\alembic.exe upgrade head
   .\venv\Scripts\alembic.exe current      # expected: 0004_kms_seed (head)
   .\venv\Scripts\alembic.exe check        # expected: No new upgrade operations detected.
   ```
6. **Verify (read-only SQL).**
   ```sql
   SELECT count(*) FROM knowledge_sources;                                   -- 10
   SELECT DISTINCT status FROM knowledge_sources;                            -- pending_review
   SELECT agent_code, is_active, max_sensitivity_level FROM knowledge_agents; -- 5 rows, false, public
   SELECT count(*) FROM knowledge_agent_access;                              -- 0
   SELECT r.name FROM role_permissions rp
     JOIN roles r ON r.id = rp.role_id JOIN permissions p ON p.id = rp.permission_id
    WHERE p.code = 'knowledge.approve';                                      -- owner, super_admin
   SELECT count(*) FROM users;                                               -- unchanged
   ```

Effect on running sessions: permissions are loaded from the database on every request, so existing
owner and super_admin sessions gain `knowledge.approve` immediately. Nobody loses a permission.

## Rolling back

| Command | Effect | Safety |
|---|---|---|
| `alembic downgrade 0003_kms_schema` | Removes the seeded sources and agents and the `knowledge.approve` permission | **Refuses** if any access rule references a seeded agent. Fails (FK RESTRICT) if a seeded source already has documents, references or jobs. |
| `alembic downgrade 0002_seed_roles_permissions` | **Drops all KMS tables and their data** | Destructive. Never run it against production. On development, only after a backup. |

Stage 2 tables and data are never touched by either downgrade.

## Notes for developers

* Tests run only against the local `*_test` database (guard in `tests/conftest.py`). The migration
  tests downgrade and re-upgrade it; that is acceptable only because it is a disposable local database.
* `tests/helpers.py::reset_database` truncates `users … CASCADE`, which empties every KMS table
  too. KMS tests therefore create their own data. Seed checks re-run the seed migration.
* Triggers are not visible to autogenerate. A future migration that changes version or chunk columns
  must update the column lists in `kms_protect_version` / `kms_protect_chunk` as well.
* Adding a controlled value (for example a new source type) requires a new migration that drops and
  re-creates the relevant CHECK constraint, plus an update to `app/modules/knowledge/constants.py`.
