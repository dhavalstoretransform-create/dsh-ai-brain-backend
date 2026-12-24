# Local Benchmark Administrator Bootstrap Plan

> **Current status (updated 2026-12-24): executed, PASS.** The bootstrap ran once through
> `bench_run.py bootstrap-admin` (launcher `c0840291ec3b6a45`) and created one `super_admin` in
> `dsh_ai_brain_benchmark` only. It was verified by separate read-only checks and a login test (V1–V11). See
> "Execution record" at the end of this document. Do not run the bootstrap again: the launcher refuses when
> `users` is not empty.

Original status when this plan was written: **prepared, not executed.** No user had been created, and nothing had
been written to any database, Qdrant collection or configuration.

Facts used here were checked read-only on 2026-12-24.

- The target is the local database `dsh_ai_brain_benchmark` (Docker container `dsh-ai-brain-postgres-1`,
  `127.0.0.1:5433`).
- Its Alembic revision is `0009_agent_authorization`, and the `users` table has 0 rows.

This plan creates the first administrator account the ingestion checklist needs. That checklist is
`docs/STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md`; this plan covers its step P4.

---

## 1. Existing authentication architecture

| Area | Implementation | Relevance to the bootstrap |
|---|---|---|
| User model | `app/modules/users/models.py`, table `users`: `email` (unique), `password_hash`, `first_name`, `last_name`, `is_active` (default true), `is_verified`, `last_login_at`, `password_changed_at` | One row; no plaintext column exists |
| Roles and permissions | Tables `roles`, `permissions`, `role_permissions` and `user_roles`, seeded by migrations `0002` and `0004`. Code checks permission codes, never role names; the one exception is the `super_admin` guard. Roles and permissions are loaded from PostgreSQL **on every request**, not from the token. | Role changes take effect at once |
| Password hashing | `app/core/security.py`: Argon2id via `argon2-cffi`. The policy follows NIST SP 800-63B: ≥ `PASSWORD_MIN_LENGTH` (12), ≤ 128, a blocklist, no leading or trailing spaces, and the password must not contain the email name. | Reused unchanged by `create_user` |
| Tokens | Short-lived HS256 JWT (`sub` = user id, `sid` = session id), signed with `SECRET_KEY`. Refresh tokens are 256-bit random values; only their SHA-256 is stored, in `refresh_tokens`. | The bootstrap issues no tokens |
| Login | `POST /api/v1/auth/login` `{email, password}`. It needs the CSRF header `X-CSRF-Protection: 1` and an `Origin` listed in `CORS_ORIGINS`. It returns `access_token` and sets the refresh cookie. It writes the audit events `auth.login_succeeded` / `auth.login_failed`. | Used for verification |
| Current user | `GET /api/v1/auth/me` returns the user, roles and permissions | Used for verification |
| Registration | `POST /api/v1/auth/register` and `POST /api/v1/users` both need `users.create`. **There is no public sign-up.** A role can only be assigned by an actor who holds every permission of that role (`_ensure_can_grant`). | Unusable while there are 0 users |
| Bootstrap CLI | `scripts/create_super_admin.py` (`python -m scripts.create_super_admin`). It prompts for email and names, reads the password with `getpass` (asked twice), and asks a y/N confirmation that shows the database host. It **refuses if any super_admin exists**, then calls the normal `users.service.create_user(actor=None)`. | The supported first-admin path |
| Last-admin guard | `_ensure_not_last_super_admin`: the last active super_admin cannot be deactivated or demoted through the API | Affects rollback (section 7) |
| Security audit | Table `audit_logs`: `created_at`, `event_type`, `actor_user_id`, `target_user_id`, `ip_address`, `user_agent`, `request_id`, `details`. Forbidden detail keys (passwords, tokens) are dropped. Each row is mirrored to the app log as ids only. | Records `users.created` and `users.roles_assigned` |
| Knowledge audit | Table `knowledge_audit_logs`: `created_at` (`clock_timestamp()`), `actor_id`, `action`, `entity_type`, `entity_id`, redacted `old_values` / `new_values`, `ip_address`, `user_agent`, `request_id`. **Append-only, enforced by a trigger.** | Records every ingestion and approval action |
| Approvals | `decide_approval` sets `approved_by_id = actor.id` and `approved_at` on the version. It adds a `knowledge_approvals` row (`actor_id`, `status`, `comment`; append-only, enforced by a trigger) and a knowledge audit status-change row. | The actor is always the logged-in user |
| Settings | `app/core/config.py`, pydantic-settings with `env_file=".env"` **relative to the working directory**. Process environment variables override `.env`. Required fields: `DATABASE_URL` (must start `postgresql+asyncpg://`), `QDRANT_URL` and `SECRET_KEY` (≥ 32 characters). `get_settings()` is evaluated lazily; no module calls it at import time. | The key point for Neon isolation (section 3) |

There are no database triggers on `users`, `user_roles` or `audit_logs`. Every foreign key that points at
`users` is either `ON DELETE SET NULL` (audit and actor columns) or `CASCADE` (`user_roles`, `refresh_tokens`).

---

## 2. Bootstrap options

| | A. Existing bootstrap CLI | B. Registration endpoint plus role assignment | C. New dedicated command |
|---|---|---|---|
| Works with 0 users | **Yes**; it is designed for exactly this case | **No**: `/auth/register` and `/users` need an authenticated `users.create` holder, and none exists | Yes |
| Hashing and policy | Existing `create_user` (Argon2id, NIST policy, duplicate-email check) | Same | Must reuse `create_user` to be safe |
| Idempotent and non-overwriting | Refuses if a super_admin exists; `create_user` refuses a duplicate email (`ConflictError`). It never updates an existing row. | n/a | Would duplicate these guards |
| Neon isolation | **Weak on its own.** It connects wherever `DATABASE_URL` points; `.env` points at Neon. The only guard is a printed host and a y/N prompt. | n/a | Could build guards in |
| Code change | None | None, but it cannot work | New repository code, tests and review |

**Recommendation: A, run through a guarded launcher kept outside the repository.**

- The launcher adds only the isolation checks the CLI lacks: local host, exact database name, revision `0009`,
  zero users, and no `.env`.
- It then calls the unchanged `scripts.create_super_admin.main()`. No application code changes and no new
  authentication path is created.
- Option B is impossible in this state.
- Option C is only worth it if this bootstrap will be repeated often. Even then it should wrap `create_user`, as
  the launcher does.

### Role choice

The bootstrap path can only grant `super_admin`. The benchmark setup needs these permissions:
`knowledge.manage`, `knowledge.approve`, `knowledge.read`, `agents.manage`, `roles.manage`, `roles.read`,
`users.create`, `users.read` and `users.deactivate`.

| Role | Covers the need? | Issue |
|---|---|---|
| `super_admin` | Yes | Also holds `users.update` and `system.manage`. A search of `app/` found no endpoint that checks `system.manage` today. |
| `owner` | Yes | **The role name would identify the operator as the owner.** That conflicts with the evidence requirement in section 5. |
| `admin` | **No** | Lacks `knowledge.approve` and `roles.manage`. Granting them would mean changing role permissions, which is not allowed. |

So the bootstrap account is a `super_admin`, named as an operator, not as the owner.

- Its extra permissions (`users.update` and `system.manage`) grant nothing the ingestion run uses. They are
  accepted as a known limitation (section 8).
- No permission is granted beyond what the seeded role already holds, and no role permissions are modified.

---

## 3. Security controls

| Requirement | How it is met |
|---|---|
| Target only `dsh_ai_brain_benchmark` | The launcher builds `DATABASE_URL` itself, always as `postgresql+asyncpg://…@127.0.0.1:5433/dsh_ai_brain_benchmark`, then re-checks the parsed URL and `current_database()` before the CLI runs |
| Host is local | The parsed host must be `127.0.0.1`, and the port must be `5433`. `inet_server_addr()` must be loopback or empty (a socket connection). |
| Database name exact | URL path and `current_database()` must both equal `dsh_ai_brain_benchmark` |
| Revision `0009` | `alembic_version.version_num` must equal `0009_agent_authorization` |
| Never read or expose Neon credentials | `.env` is read by **pydantic-settings through `dotenv.dotenv_values()`**, not `load_dotenv()`, so `PYTHON_DOTENV_DISABLED=1` does **not** stop it (verified with python-dotenv 1.2.4 and pydantic-settings 2.16.4; see the security review). The launcher therefore sets `Settings.model_config["env_file"] = None` **before the first `get_settings()` call**, which removes the dotenv source entirely. As defence in depth it also changes into an empty working directory and sets `PYTHON_DOTENV_DISABLED=1`. It refuses if an inherited `DATABASE_URL` or any libpq `PG*` variable is present. The local database password is typed at a `getpass` prompt and never printed. |
| Never connect to Neon or production | The URL is built from fixed local parts, never from `.env` or the inherited environment. `APP_ENV` is forced to `development`. Qdrant is never contacted by the bootstrap, but `QDRANT_URL` is set to the local `http://127.0.0.1:6333` because it is required. |
| Existing hashing | `create_user` calls `hash_password`, which uses Argon2id |
| No plaintext storage | Only `password_hash` is stored. The password lives only in process memory and is never written to a file, environment variable, argument or history. |
| No hardcoded credentials | Email, names and both passwords are typed at runtime. `SECRET_KEY` is a fresh `secrets.token_urlsafe(48)` per launcher run; the bootstrap issues no tokens with it. |
| No secret logging | The launcher prints only the host, port, database, revision and user count. The CLI prints the email and the new user id. The audit mirror logs ids only. |
| Idempotent and no overwrite | Three layers: the launcher refuses if `users` has any row, the CLI refuses if a super_admin exists, and `create_user` refuses a duplicate email. Everything is one transaction, committed once. |
| Audit identity | The bootstrap writes `users.created` and `users.roles_assigned` with `target_user_id` = the new administrator and `actor_user_id` = NULL, which is how the trusted bootstrap is marked (see 8). Every later action through the API records the administrator's id as the actor. |

### Guarded launcher (prepared, **not created or run**)

Save it as `C:\Users\Admin\AppData\Local\Temp\claude\s\549789078976\scratchpad\bench_bootstrap.py`, outside the
repository, and run it as shown in section 4.

```python
"""Guarded launcher: create the first super_admin in dsh_ai_brain_benchmark only."""
import asyncio, getpass, ipaddress, os, secrets, sys, tempfile
from urllib.parse import quote

BACKEND = r"D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND"
HOST, PORT, DB, REVISION = "127.0.0.1", 5433, "dsh_ai_brain_benchmark", "0009_agent_authorization"

def refuse(msg: str) -> None:
    sys.exit(f"REFUSED: {msg}")

if "DATABASE_URL" in os.environ:
    refuse("DATABASE_URL is already set in this environment; open a fresh terminal")
_pg = sorted(k for k in os.environ if k.upper().startswith("PG"))
if _pg:
    refuse(f"libpq variables are set ({', '.join(_pg)}); open a fresh terminal")
os.environ["PYTHON_DOTENV_DISABLED"] = "1"   # stops load_dotenv() only; see env_file patch below

user = input("Local PostgreSQL user (POSTGRES_USER of the Docker container): ").strip()
password = getpass.getpass("Local PostgreSQL password (not shown): ")
if not user or not password:
    refuse("local database user and password are required")

os.environ["DATABASE_URL"] = f"postgresql+asyncpg://{quote(user, safe='')}:{quote(password, safe='')}@{HOST}:{PORT}/{DB}"
os.environ["QDRANT_URL"] = "http://127.0.0.1:6333"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
os.environ["APP_ENV"] = "development"
del password

os.chdir(tempfile.mkdtemp(prefix="bench_bootstrap_"))   # empty directory: no .env is ever read
sys.path.insert(0, BACKEND)

from sqlalchemy import text                               # noqa: E402
from sqlalchemy.engine import make_url                    # noqa: E402
from app.core.config import Settings, get_settings        # noqa: E402
from app.database.session import Database                 # noqa: E402

# Remove the dotenv source before settings are first built (pydantic-settings ignores PYTHON_DOTENV_DISABLED).
Settings.model_config["env_file"] = None
if get_settings.cache_info().currsize:
    refuse("settings were built before the dotenv source was removed")
settings = get_settings()   # cached: the CLI's own get_settings() returns this same validated object
url = make_url(settings.DATABASE_URL.get_secret_value())
if (url.host, url.port, url.database) != (HOST, PORT, DB):
    refuse("settings do not point at the local benchmark database")

async def preflight() -> None:
    database = Database(settings)
    try:
        async with database.session_factory() as s:
            await s.execute(text("SET TRANSACTION READ ONLY"))
            db = (await s.execute(text("select current_database()"))).scalar_one()
            addr = (await s.execute(text("select inet_server_addr()::text"))).scalar_one()
            rev = (await s.execute(text("select version_num from alembic_version"))).scalar_one()
            users = (await s.execute(text("select count(*) from users"))).scalar_one()
    finally:
        await database.dispose()
    print(f"host={url.host}:{url.port} database={db} server_addr={addr or 'socket'} revision={rev} users={users}")
    if db != DB: refuse("current_database() mismatch")
    if addr is not None and not ipaddress.ip_interface(addr).ip.is_private:   # loopback or Docker bridge
        refuse("server address is not a loopback or private (Docker bridge) address")
    if rev != REVISION: refuse(f"revision is {rev}, expected {REVISION}")
    if users != 0: refuse("users already exist; the bootstrap never overwrites or adds to existing users")

asyncio.run(preflight())

import scripts.create_super_admin as cli                  # noqa: E402
if cli.get_settings() is not settings:
    refuse("the CLI would not use the validated settings object")
cli.main()   # unchanged CLI: prompts, confirms, refuses if a super_admin exists, uses create_user
```

Notes on the launcher:

- Dotenv isolation does not rest on the working directory. The `env_file = None` patch removes the dotenv source
  from pydantic-settings, and the `cache_info()` guard proves settings were not built earlier. The identity check
  `cli.get_settings() is settings` proves the CLI's two connections (the super_admin check and the creation) use the
  same validated object as the preflight. The probe that established this is recorded in
  `docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_SECURITY_REVIEW.md`.

- Inside the container, `inet_server_addr()` reports the container's own address, usually on the Docker bridge
  `172.x`. The authoritative locality checks are the fixed `127.0.0.1:5433` host and port, plus the container's
  port binding (V4).
- It is run with `python -I`, so neither the current directory nor user site-packages is on `sys.path`. The
  backend is added explicitly.

---

## 4. Exact commands

Run these in a **new** PowerShell terminal: not one where the user's own `uvicorn` or workers run, and not one
where `DATABASE_URL` is set.

```powershell
# 0. Containers are local and bound to loopback
docker ps --filter "name=dsh-ai-brain-postgres-1" --format "{{.Names}} {{.Ports}}"
#    expected: dsh-ai-brain-postgres-1 127.0.0.1:5433->5432/tcp

# 1. No inherited database URL in this terminal (must print False)
Test-Path Env:DATABASE_URL

# 2. Run the guarded launcher with the project venv (isolated mode)
& "D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe" -I `
  "C:\Users\Admin\AppData\Local\Temp\claude\s\549789078976\scratchpad\bench_bootstrap.py"
```

Prompts, in order:

1. The local database user, then the password (hidden).
2. The preflight line: `host=127.0.0.1:5433 database=dsh_ai_brain_benchmark … revision=0009_agent_authorization users=0`.
3. The CLI's own line: `Database host: 127.0.0.1 (environment: development)`.
4. Email, first name, last name, password twice (hidden), then `Create super administrator … on 127.0.0.1? [y/N]`.

Answer the CLI prompts with these values:

| Field | Value | Reason |
|---|---|---|
| Email | `benchmark-operator@example.com` (or the operator's own local-only alias) | It must pass email validation; `.invalid` and `.test` are rejected. It must not be the owner's address. |
| First / last name | `Benchmark` / `Operator` | Names the operator role, not a person posing as the owner |
| Password | New, ≥ 12 characters, unique, never reused from Neon or any other system | Keep it in a password manager only |

Answer `y` only if the host shown is `127.0.0.1`.

### Environment variables

| Variable | Bootstrap (set by the launcher) | Later benchmark API and workers |
|---|---|---|
| `DATABASE_URL` | Built in-process from the prompts; local only | Same local URL. **Never** taken from `.env`. |
| `QDRANT_URL` | `http://127.0.0.1:6333` | Same |
| `SECRET_KEY` | Random per run; unused by the bootstrap | One fixed random value per benchmark session (it signs JWTs) |
| `APP_ENV` | `development` | `development` |
| `QDRANT_COLLECTION_PREFIX` | not needed | `bench` |
| `STORAGE_LOCAL_ROOT` | not needed | `storage/benchmark` (an absolute path when run from a clean directory) |
| `EMBEDDING_*`, `RETRIEVAL_AUDIT_HMAC_KEY`, `QUERY_EMBEDDING_SERVICE_TOKEN`, `CORS_ORIGINS` | not needed | See the readiness document |

The checklist's section 7 currently overrides `.env` rather than avoiding it. Overriding still lets the process
parse the Neon URL from `.env` before replacing it. To meet "never read Neon credentials" for the API and workers
too, run them the same way as the launcher: from an empty working directory, with `--app-dir` pointing at the
backend and every setting supplied as an environment variable. An empty directory alone is sufficient for the
API and workers only because `env_file=".env"` is resolved against the working directory with no parent search
(`env_file_depth` 0). `PYTHON_DOTENV_DISABLED=1` does **not** help there, because pydantic-settings uses
`dotenv_values()`. **Resolved:** checklist section 7 now starts every process through the launcher in
`docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`, which applies the same `env_file = None` patch.

---

## 5. Approval audit: who acted versus who decided

What the existing APIs record for each approval action:

| Field | Where it is recorded |
|---|---|
| Acting user | `knowledge_audit_logs.actor_id`, `knowledge_approvals.actor_id` and `knowledge_document_versions.approved_by_id`, all equal to the logged-in user's id |
| Action | `knowledge_audit_logs.action` (for example a status change) and `knowledge_approvals.status` (`approved` / `rejected` / `changes_requested`) |
| Resource | `entity_type` + `entity_id`, plus `document_id` / `version_id` on the approval row |
| Timestamp | `knowledge_audit_logs.created_at` (`clock_timestamp()`), `knowledge_approvals.created_at`, `approved_at` |
| Metadata | Redacted `old_values` / `new_values`; `ip_address`, `user_agent`, `request_id`; the free-text `comment` on the approval |

The audit trail will show **the operator** (`Benchmark Operator`) as the actor of every database action. That is
true, and it must stay that way. Owner approval evidence is kept separate:

1. **Evidence record, outside the database.** The owner's written decisions D1–D5 are kept with name, date and
   decision text, either as the filled table in the checklist or in a git-ignored
   `evaluation/annotation/owner_decisions.private.md`. The operator computes that file's SHA-256 after the owner
   signs off.
2. **Reference in the database.** Each approval `comment`, and each `reason` on status, agent and rule changes,
   cites the decision and not an identity claim. For example:
   `"Recorded by benchmark operator on the owner's written decision D1 (2026-12-XX), evidence sha256:<prefix>"`.
3. **No impersonation.** The operator account holds no `owner` role, carries no owner name, and has no owner
   email. Nothing written in the database states that the owner performed the action.
4. **Known gap.** The application does not enforce separation of duties: the uploader can approve their own
   version. Owner evidence is a procedural control, not a technical one.

---

## 6. Verification procedure

All checks are read-only unless noted. They print no passwords, tokens or hashes.

| # | Check | How | Expected |
|---|---|---|---|
| V1 | Account created once | `select count(*), bool_and(is_active), bool_and(is_verified) from users;` | `1 | t | t` |
| V2 | Correct role | `select r.name from user_roles ur join roles r on r.id = ur.role_id;` | exactly `super_admin` |
| V3 | Hash, not plaintext | `select left(password_hash, 10) from users;` | starts with `$argon2id$` (print the prefix only) |
| V4 | Database isolation | `docker ps` port binding; `select current_database(), (select version_num from alembic_version);` | `127.0.0.1:5433->5432`; `dsh_ai_brain_benchmark`, `0009_agent_authorization` |
| V5 | Bootstrap audit | `select event_type, actor_user_id is null, target_user_id = (select id from users) from audit_logs order by created_at;` | `users.created | t | t`, `users.roles_assigned | t | t` |
| V6 | Authentication | Start the benchmark API in clean mode on port 8001. A small `getpass`-based client posts to `/api/v1/auth/login` (headers `X-CSRF-Protection: 1`, `Origin: http://localhost:5173`), then calls `/auth/me`. It prints only the status codes, email, roles and the sorted permission codes. | `200`; roles `["super_admin"]`; the 11 seeded permission codes |
| V7 | Login audited with the real actor | `select event_type, actor_user_id = (select id from users) from audit_logs where event_type like 'auth.%';` | `auth.login_succeeded | t` |
| V8 | Seeded agents untouched | `select registry_key, is_active, max_sensitivity_level, updated_at from knowledge_agents order by 1;` plus counts on `knowledge_agent_access` and `knowledge_agent_roles` | 5 agents, all `f | public`, `updated_at` unchanged from before; 0 rules; 0 mappings |
| V9 | No other changes | Row counts of `roles` (5), `permissions` (11), `role_permissions` (31), `knowledge_sources` (10, all `pending_review`), `knowledge_documents` (0) | unchanged |
| V10 | Neon untouched | The launcher never loaded `.env`, and its preflight printed `127.0.0.1:5433`. **Do not connect to Neon to check.** Evidence is the launcher output, plus the fact that no process in this run had a Neon `DATABASE_URL`. | — |
| V11 | Qdrant untouched | `GET http://127.0.0.1:6333/collections` (read-only) | same list as before (currently empty) |

Read-only SQL runs as
`docker exec dsh-ai-brain-postgres-1 psql -U <local user> -d dsh_ai_brain_benchmark -Atc "set default_transaction_read_only=on; …"`.

Before running the launcher, record the baseline for V8 and V9, so that "unchanged" can be compared exactly.

---

## 7. Rollback procedure

| Situation | Rollback |
|---|---|
| A launcher or CLI check refuses | Nothing changed. Fix the cause and re-run. |
| The CLI fails mid-way | `create_user` commits once at the end, so a failure leaves no user, no role row and no audit row. Re-check V1 (expect 0). |
| Created, but **not used yet** (no login, no knowledge actions) | In one guarded transaction against `dsh_ai_brain_benchmark` only: `DELETE FROM users WHERE email = '<operator email>';`. This cascades `user_roles` and `refresh_tokens`. The two `audit_logs` rows remain, with actor and target set to NULL, which is the intended history-preserving behaviour. Verify V1 = 0. |
| Created **and used** (knowledge actions exist) | **Do not delete.** Append-only tables (`knowledge_audit_logs`, `knowledge_approvals`) reference the user. Deletion sets those references to NULL, which loses attribution. Instead: (1) end sessions by changing the password with `POST /auth/password`; (2) after a replacement administrator exists, deactivate the account through the API, since the last super_admin can't be deactivated; or (3) if no replacement is wanted, leave it active with a rotated password kept offline. A direct SQL `UPDATE users SET is_active = false` is possible but unaudited, and should be used only with an explicit owner decision. |
| Password lost | There is no reset flow without an existing administrator. Option: delete the account if unused (above). If it has been used, a direct SQL hash replacement would be unaudited and needs an explicit owner decision. |

Rollback never touches Neon, the dev database `dsh_ai_brain`, Qdrant or the seeded agents.

---

## 8. Known limitations

1. **Bootstrap audit has no actor.** `users.created` and `users.roles_assigned` are written with
   `actor_user_id = NULL`, because the CLI runs as a trusted bootstrap.
   - The new administrator is identified as `target_user_id`.
   - Every action from the first login onwards records the administrator as the actor.
   - Adding an actor to the bootstrap events would need a code change, which this plan does not make.
2. **The role is broader than strictly needed.** `super_admin` includes `users.update` and `system.manage`; no
   endpoint checks `system.manage` today. No narrower existing role works without changing role permissions.
3. **No separation of duties.** One account uploads and approves. Owner approval is recorded procedurally
   (section 5), not enforced.
4. **Single administrator.** The last-super-admin guard means the account cannot be deactivated through the API
   until a second super_admin exists.
5. **The existing CLI alone is not Neon-safe.** Run as `python -m scripts.create_super_admin` from the backend
   folder, it loads `.env` and would target Neon. It also **connects before any prompt**: the existing
   super_admin check runs a query right after printing the host. Its only guard is the y/N prompt shown later.
   Always use the launcher.
6. **Resolved:** the checklist's environment section now uses the benchmark launcher
   (`docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`) for every process.
7. **The local database password** comes from the operator's knowledge of the Docker container's
   `POSTGRES_PASSWORD`. The launcher never reads `.env` to obtain it.
8. **Locality of `inet_server_addr()`.** Inside Docker it reports the bridge address. Locality rests on the fixed
   loopback host and port and on the container's `127.0.0.1` port binding.

---

## Execution record (2026-12-24)

### How it was run

- **Method:** `bench_run.py bootstrap-admin`, launcher SHA-256 prefix `c0840291ec3b6a45`. This is a new target in
  the runtime-verified benchmark launcher, and it **replaces the standalone launcher** in section 3.
  - It applies every isolation check from `docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`.
  - It takes the local database credentials from the protected secrets file, so the operator is not asked for
    them.
  - It also refuses unless `users` is empty, and confirms that `scripts.create_super_admin` uses the validated
    settings object before calling its unchanged `main()`.
- **The operator ran it interactively.** The launcher printed:
  - `db=127.0.0.1:5433/dsh_ai_brain_benchmark … downloads=off`
  - `current_database=dsh_ai_brain_benchmark server_addr=172.18.0.2/32 revision=0009_agent_authorization`
  - `users=0`
  - `Database host: 127.0.0.1 (environment: development)`
- **Account identity:** the operator's **own** name and email were used instead of the generic
  "Benchmark Operator". That identifies the real administrator. It is not the owner's identity, so section 5
  still applies: approvals made with this account cite the owner's written decisions and never claim to be the
  owner.

### Verification (read-only; executed)

| # | Check | Result |
|---|---|---|
| V1 | One user, active, verified | PASS (1, true, true) |
| V2 | Role | PASS: `super_admin` only. `granted_by_id` is NULL, the mark of the trusted bootstrap. |
| V3 | Password stored as a hash | PASS: `$argon2id$…`, 97 characters. The only other password-named column is `password_changed_at`, a timestamp. |
| V4 | Database identity | PASS: `dsh_ai_brain_benchmark`, `0009_agent_authorization`, container bound to `127.0.0.1:5433` |
| V5 | Bootstrap audit | PASS: `users.created` and `users.roles_assigned` (`details.added = ["super_admin"]`), both with `actor_user_id` NULL, `target_user_id` = the new user, and `ip_address` NULL |
| — | Effective permissions | All 11 seeded codes, as expected for `super_admin` |
| V8 | Seeded agents unchanged | PASS: snapshot diff shows no change to agents, roles, rules or mappings (5 agents inactive and `public`, 0 rules, 0 mappings) |
| V9 | No other changes | PASS: the full snapshot diff differs only in `users` 0→1, `user_roles` 0→1, `audit_logs` 0→2, and tuple inserts 4970→4974 (exactly these 4 rows). Updates and deletes are unchanged at 366/28. |
| V10 | Neon untouched | The launcher never opens `.env` and printed only `127.0.0.1:5433`. The bootstrap made no network connection beyond the local container. |
| V11 | Qdrant unchanged | PASS: no collections |
| V6 | Authentication | PASS: `login_check.py` started the API through the launcher on `127.0.0.1:8001`. Results: health 200, login 200, `/auth/me` 200 with roles `["super_admin"]` and all 11 permission codes, logout 204 (refresh cookie forwarded), clean shutdown, no `REFUSED`. No token or password was printed. |
| V7 | Login audited with the real actor | PASS: `auth.login_succeeded` and `auth.logout`, both with `actor_user_id` = `target_user_id` = the administrator and `ip_address` 127.0.0.1. The refresh token was revoked at logout (1 total, 1 revoked). The diff after login: `audit_logs` 2→4, `refresh_tokens` 0→1, tuple writes +3 inserts and +2 updates (`last_login_at`, token revocation). Agents, sources, roles, rules and mappings are unchanged; Qdrant has no collections. |

**Bootstrap status: PASS.** The local administrator exists in `dsh_ai_brain_benchmark` only and authenticates through the isolated API. Every action from the first login onward is audited under this account.
