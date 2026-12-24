# Security Review – Local Benchmark Administrator Bootstrap

Reviewed on 2026-12-24.

| Item | Detail |
|---|---|
| Scope | `scripts/create_super_admin.py`, its import chain, and the launcher in `docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_PLAN.md` |
| Target | `dsh_ai_brain_benchmark` |
| Installed versions | python-dotenv **1.2.4**, pydantic-settings **2.16.4** |
| Status | Review only |

What was **not** done:

- The launcher was not run, and no user was created.
- No database records or permissions were changed, and no migrations or agents were touched.
- No connection was made to Neon or production. The only database access was read-only queries on the local
  benchmark database.
- Nothing was committed.

**Verdict:** safe to execute **with the corrected launcher**, now in the plan. The original launcher relied on
the working directory alone for dotenv isolation. That held, but it was the only layer. The plan was updated to
remove the dotenv source explicitly and to correct a related assumption. No unresolved issue blocks a safe
bootstrap. One follow-up, F1, must be fixed before the *ingestion* steps run; it does not affect the bootstrap.

---

## 1. Existing bootstrap script (`scripts/create_super_admin.py`)

Execution order of `main()`:

1. `get_settings()`: builds `Settings` (an `lru_cache` singleton) from environment variables and `.env`.
2. Prints `Database host: <host> (environment: …)`, the host only.
3. **`_super_admin_exists()` opens a database connection and runs a count query.** This happens **before** any
   prompt or confirmation.
4. Prompts for email and names, reads the password twice with `getpass`, then asks a y/N confirmation that shows
   the host.
5. `_create()` opens a second connection with the **same** `settings` object and calls
   `users.service.create_user(actor=None, client=None)`.

Findings:

| Question | Finding |
|---|---|
| Where `DATABASE_URL` is read | Only `Settings.DATABASE_URL` (`app/core/config.py`). The script reads it once for the printed host (`urlsplit(...).hostname`). `Database.__init__` (`app/database/session.py`) reads it via `split_database_url`. `alembic/env.py` also reads it, but it is not imported by the script. |
| Where `.env` can be loaded | Only by pydantic-settings, through `Settings.model_config["env_file"] = ".env"`, resolved against the **current working directory** with `env_file_depth` 0 (no parent search). A repository-wide search of `app/`, `scripts/` and `alembic/` found no `load_dotenv`, `dotenv_values` or other manual `.env` reading. |
| Does an imported module call `load_dotenv()` | No. An audit-hook probe (section 2) recorded every `.env*` file opened during the full import of `scripts.create_super_admin` and the first `get_settings()`. Only pydantic-settings' read of `./.env` appeared. |
| Engines at import time | None. No module creates an engine or calls `get_settings()` at import. |
| Connection before confirmation | **Yes** (step 3). Run bare from the backend folder, the script would connect to Neon and query it before any prompt. That is a read-only count, but it is still a Neon connection. **The script must not be run bare.** |
| Argon2id | Yes. `create_user` calls `app.core.security.hash_password`, which is `argon2.PasswordHasher()` (Argon2id), in a worker thread. The password policy (`password_policy_violation`) is applied first. Only `password_hash` is stored. |
| Duplicate and existing-admin checks | (a) The script refuses if any user holds `super_admin`. (b) `create_user` refuses an existing normalised email (`strip().lower()`) with `ConflictError`. (c) The database enforces `uq_users_email`, a unique index on `email`. Neither check holds a lock, so two bootstraps running at the same moment with different emails could both pass. The launcher's zero-users preflight has the same gap. For a single local operator this risk is negligible. |
| Audit records | One transaction writes `users.created` and `users.roles_assigned` (`details.added = ["super_admin"]`) with `actor_user_id = NULL` and `target_user_id` = the new user. `ip_address`, `user_agent` and `request_id` are NULL. The app-log mirror prints ids only. A failure before `commit()` leaves no user, no role and no audit row. |

---

## 2. Dotenv isolation

### Does `PYTHON_DOTENV_DISABLED=1` work?

python-dotenv 1.2.4 supports the variable, but **only in `load_dotenv()`**: `_load_dotenv_disabled()` is
checked at `dotenv/main.py:418`. `dotenv_values()` does not check it.

pydantic-settings reads `.env` with `dotenv_values()` (`sources/providers/dotenv.py:92`). So
**`PYTHON_DOTENV_DISABLED=1` does not prevent the application from reading `.env`.**

### Probe (executed; no database connection; scratch files removed)

The setup:

- A temporary directory containing a sentinel `.env` (`APP_NAME=SENTINEL_FROM_DOTENV`).
- `PYTHON_DOTENV_DISABLED=1` set.
- A dummy `DATABASE_URL` to a closed local port. Nothing connected.
- An audit hook recording every `.env*` file opened.
- The full import of `scripts.create_super_admin`, then `get_settings()`.

| Mode | `.env` files opened | `APP_NAME` | Conclusion |
|---|---|---|---|
| Unpatched | `['.env']` | `SENTINEL_FROM_DOTENV` | `.env` **is read** despite `PYTHON_DOTENV_DISABLED=1` |
| `Settings.model_config["env_file"] = None` set before the first `get_settings()` | none | `DSH AI Brain` (default) | **Complete isolation:** no file opened, no value taken |

### Required method (now in the plan)

These measures are layered; the first one is sufficient on its own:

1. Set `Settings.model_config["env_file"] = None` **before** the first `get_settings()` call. This removes the
   dotenv source from pydantic-settings, so isolation no longer depends on the working directory.
2. Guard with `get_settings.cache_info().currsize == 0`, proving settings were not built earlier with `.env`.
3. Change into an empty temporary directory. This is defence in depth.
4. Set `PYTHON_DOTENV_DISABLED=1`. This covers any third-party `load_dotenv()` call; none was found.
5. Refuse if `DATABASE_URL` is inherited, and refuse if any `PG*` libpq variable is set (`PGHOST`, `PGSERVICE`,
   `PGPASSFILE` and similar). The URL fully specifies host, port, database, user and password, so asyncpg would
   not use those variables. Refusing them is cheap insurance.

---

## 3. Launcher requirements

The corrected launcher is in plan section 3.

| Requirement | Met | How |
|---|---|---|
| Lives outside the repository | ✅ | Scratchpad path; it is not created yet |
| Does not load the repository `.env` | ✅ | `env_file = None`, empty working directory, verified by probe |
| Rejects an inherited `DATABASE_URL` before setting its own | ✅ | This is its first check, followed by the `PG*` refusal |
| Builds the connection string itself | ✅ | Fixed `127.0.0.1`, `5433`, `dsh_ai_brain_benchmark`; user and password are percent-encoded |
| Hidden password prompt | ✅ | `getpass.getpass` |
| Never prints credentials | ✅ | Prints host, port, database, server address, revision and user count only. The CLI prints the email and id. |
| Sets `PYTHON_DOTENV_DISABLED=1` | ✅ | Set as defence in depth; not relied on (section 2) |
| Explicit local URL | ✅ | Also re-checked after parsing: `(host, port, database) == ("127.0.0.1", 5433, "dsh_ai_brain_benchmark")` |
| Verifies 127.0.0.1 and port 5433 | ✅ | Parsed URL check. `inet_server_addr()` must be loopback or private (the Docker bridge). |
| Verifies database name | ✅ | URL path and `current_database()` |
| Verifies migration 0009 | ✅ | `alembic_version.version_num == "0009_agent_authorization"` |
| Verifies zero users | ✅ | `count(*) from users == 0` |
| Stops immediately on failure | ✅ | Every check calls `sys.exit("REFUSED: …")`, and the CLI is imported and called only after `asyncio.run(preflight())` returns |
| All connections use the validated target | ✅ | `get_settings` is an `lru_cache`. The launcher checks `cli.get_settings() is settings`, so the CLI's two `Database(settings)` instances use the object the preflight validated. |

Residual points, not blockers:

- **R1.** The built `DATABASE_URL`, including the local password, sits in `os.environ` for the life of the
  process. Settings requires it there. No child process is started, and the password is local-only. Close the
  terminal afterwards.
- **R2.** Correctness rests on the operator running the launcher, not `python -m scripts.create_super_admin`. The
  plan says so (limitation 5).
- **R3.** The launcher compiles, as a syntax check of the plan's code block, but it has **not** been executed by
  design. Its first real run is the bootstrap itself, and each of its refusals is a safe stop.

---

## 4. Permission review

Actual grants in `dsh_ai_brain_benchmark` (read-only query):

| Role | Permissions |
|---|---|
| `super_admin` | `agents.manage`, `knowledge.approve`, `knowledge.manage`, `knowledge.read`, `roles.manage`, `roles.read`, **`system.manage`**, `users.create`, `users.deactivate`, `users.read`, `users.update` (all 11) |
| `owner` | the same, **minus `system.manage`** |

| Permission | What it enables | Risk in the isolated benchmark |
|---|---|---|
| `users.update` | `PATCH /api/v1/users/{id}`: edit users and their roles. This is the only endpoint that checks it. The owner role also holds it. | Low. Only accounts in the benchmark database are affected. The operator could change the evaluator user's roles, and every change is audited (`users.updated` / `users.roles_assigned`). |
| `system.manage` | No endpoint or service in `app/` checks it today. | None at present. It would become relevant only if a future stage adds a `system.manage` endpoint and the benchmark API runs that code. |

There is no narrower option without changing role permissions, which is out of scope. `admin` lacks
`knowledge.approve` and `roles.manage`, and `owner` would mislabel the operator. **Accept `super_admin` for the
local operator.**

---

## 5. Audit review

| Check | Result |
|---|---|
| Bootstrap is distinguishable from normal creation | **Yes, by inference.** Bootstrap is the only path that calls `create_user(actor=None, client=None)`. Both API paths (`/auth/register`, `/users`) pass an authenticated actor and a client. Bootstrap rows therefore have `actor_user_id`, `ip_address` and `user_agent` all NULL. There is no explicit `"bootstrap": true` marker; adding one would need a code change. |
| New user recorded as target | Yes: `target_user_id` = the new user on both rows |
| First login records the correct actor | Yes: `auth.login_succeeded` with `actor_user_id = target_user_id` = the user (`authentication/service.py`) |
| Later actions record the correct actor | Yes. Knowledge actions write `knowledge_audit_logs.actor_id = actor.id`. Approvals also set `knowledge_approvals.actor_id` and `knowledge_document_versions.approved_by_id`. Both tables are append-only, enforced by trigger. |
| Owner evidence not attributed to the operator | Yes, procedurally. The operator account is `super_admin`, named "Benchmark Operator", with a non-owner email. Owner decisions live outside the database and are cited in `comment`/`reason` text. Nothing records the owner as the actor. |

Integrity limitations:

- `audit_logs` has **no** append-only trigger. Only the knowledge audit tables have one. A local PostgreSQL
  superuser could alter security audit rows.
- Deleting a user sets its `audit_logs` references to NULL (`ON DELETE SET NULL`), so deletion erases
  attribution. The plan's rollback forbids deleting a used account for this reason.

---

## 6. Final verification checklist

| # | Area | Check | Pass condition |
|---|---|---|---|
| 1 | Correct target | The launcher preflight line | `host=127.0.0.1:5433 database=dsh_ai_brain_benchmark revision=0009_agent_authorization users=0`; the CLI shows `Database host: 127.0.0.1` |
| 2 | No Neon connection | A fresh terminal, where `Test-Path Env:DATABASE_URL` is False and there are no `PG*` variables; launcher used, never the bare CLI | The launcher's refusal checks pass; no `neon` host is printed anywhere |
| 3 | No production connection | `APP_ENV=development` is forced; the URL is fixed to loopback | The preflight matches #1 |
| 4 | Dotenv isolation | `env_file = None` set before the first `get_settings()`; `cache_info()` guard; empty working directory | No `REFUSED: settings were built before…`; verified by the probe in section 2 |
| 5 | Password hashing | `select left(password_hash, 10) from users;` | `$argon2id$` |
| 6 | Duplicate protection | Launcher users = 0; CLI super_admin check; `uq_users_email` | Exactly 1 user afterwards. A second launcher run refuses with `users already exist`. |
| 7 | Permissions | `/auth/me` after login (V6 in the plan) | roles `["super_admin"]`; the 11 codes above; no role or permission rows changed (`role_permissions` = 31) |
| 8 | Audit behaviour | `audit_logs` rows | `users.created` + `users.roles_assigned` (actor NULL, target = user); after login, `auth.login_succeeded` (actor = user) |
| 9 | Existing agents unchanged | `knowledge_agents` before and after (`registry_key`, `is_active`, `max_sensitivity_level`, `updated_at`); access rules and mapping counts | Identical; 5 agents inactive with a `public` ceiling; 0 rules; 0 mappings |
| 10 | Rollback limitations understood | Plan section 7 | Unused account: `DELETE` is allowed (audit references become NULL). Used account: never delete; rotate the password. API deactivation is blocked while it is the last super_admin. |

Capture a baseline for #7 and #9 before running the launcher.

---

## 7. Changes made to the plan

`docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_PLAN.md` was corrected, because it contained an inaccurate or incomplete
security assumption:

- **Security controls row.** It now states that pydantic-settings uses `dotenv_values()`, that
  `PYTHON_DOTENV_DISABLED` does not cover it, and that the launcher removes `env_file`.
- **Launcher code**, which now:
  - refuses if `PG*` variables are set;
  - sets `PYTHON_DOTENV_DISABLED=1`;
  - sets `Settings.model_config["env_file"] = None` with a `cache_info()` guard;
  - checks `cli.get_settings() is settings` before calling `cli.main()`.
- **Notes on the launcher.** They now explain why isolation no longer rests on the working directory.
- **Environment section and limitation 5.** These record that the bare CLI connects before any prompt, and how
  the API and workers must be isolated.

---

## 8. Open issues

| # | Issue | Blocks the bootstrap? | Action |
|---|---|---|---|
| F1 | The checklist's environment section (`STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md` section 7) starts the API and workers from the backend folder with environment overrides. pydantic-settings would still **read `.env`, including the Neon URL, into the process** before the override wins. | No. **Resolved 2026-12-24:** checklist section 7 now uses `docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md` for every process (19/19 isolation tests passed) | Before P3, change that section to run the API and workers from an empty directory (`--app-dir` for uvicorn) with every setting supplied as an environment variable, or through a launcher with the same `env_file = None` patch |
| F2 | There is no lock between the "no super_admin / zero users" checks and the insert | No (one local operator) | Run one launcher at a time |
| F3 | Bootstrap audit rows carry no explicit bootstrap marker; it is inferred from NULL actor and client fields | No | Accept, or add a marker in a future reviewed code change |
| F4 | `audit_logs` is not append-only at the database level | No | Accept for the local benchmark; note it for production hardening |
