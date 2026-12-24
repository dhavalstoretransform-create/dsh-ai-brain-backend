# Stage 3.8.6 – Benchmark Environment Runtime Verification Report

Date: 2026-12-24

> **Current status (updated 2026-12-24): PASS, from Run 3** (section "Run 3: actual execution", near the end).
> Run 3 used launcher `1d453968460cc1ca`. The sections below are kept as the history of the earlier attempts.

**Original status of this report: FAIL (blocked before execution).** It was superseded by Run 3.

The required external launcher and secrets file do not exist at `%LOCALAPPDATA%\dsh-benchmark\`. The task says to
stop when secrets are missing, so no process was started and no database or Qdrant connection was made. No
runtime check below is marked as passed.

---

## 1. Verification objective

Start the benchmark API once through the external launcher. Confirm its read-only database preflight against
`127.0.0.1:5433/dsh_ai_brain_benchmark` at revision `0009_agent_authorization`, run a minimal health check, stop
the API cleanly, and confirm nothing changed.

## 2. Launcher version

| Copy | Location | Status |
|---|---|---|
| Documented source | `docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`, "Source" section | Present |
| Working copy | `C:\Users\Admin\AppData\Local\Temp\claude\s\549789078976\scratchpad\bench_run.py` (11,341 bytes) | Present. **Identical to the documented source** (compared programmatically). SHA-256 prefix `9219f7b87264bad0`. |
| Required runtime copy | `%LOCALAPPDATA%\dsh-benchmark\bench_run.py` | **Missing.** The folder does not exist. |

## 3. Files inspected

- `docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`
- `docs/STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md` (section 7)
- `docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_PLAN.md`
- `docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_SECURITY_REVIEW.md`
- The scratchpad `bench_run.py`
- `app/main.py` (lifespan)
- `app/api/v1/endpoints/health.py`

## 4. Discrepancies between documentation and code (reported before any execution)

| # | Finding | Severity |
|---|---|---|
| D1 | The checklist (7.2) and the launcher document expect the launcher at `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`. It was never installed there. The only copy is in a session scratchpad that may be cleared. | **Blocking** |
| D2 | The secrets file `%LOCALAPPDATA%\dsh-benchmark\bench-secrets.json` does not exist. `init` has not been run. | **Blocking** |
| D3 | This task requires appropriate secrets-file permissions. **The launcher does not check file permissions or ACLs at all**; neither document claims it does. On Windows the file would inherit the ACL of `%LOCALAPPDATA%`, which is currently `NT AUTHORITY\SYSTEM`, `BUILTIN\Administrators` and the `Admin` user, all with full control and no other principals. That is appropriate, but only as an inherited default. | Gap; not blocking |
| D4 | The launcher's Qdrant check covers only the configured URL string (`http://127.0.0.1:6333`) and the prefix (`bench`). The API lifespan then pings Qdrant and PostgreSQL read-only (`check_dependencies` uses `database.ping` and `qdrant.ping`; read from the code). That matches this task's "endpoint and prefix only". | Consistent |
| D5 | The launcher has no version identifier. The SHA-256 above serves as its revision. | Minor |

Otherwise the documented behaviour matches the code. That covers the audit hook, the inherited-variable refusal,
the `cache_info()` guard before `env_file = None`, the fixed URL parts, the settings checks, the read-only
preflight, the `app.state.settings is settings` identity check, the in-process uvicorn with no reload, and
`os._exit(3)` on every refusal. This was established by **inspection only**, so it is not counted as a runtime
pass.

## 5. Results by required check

| Check | Result | Evidence |
|---|---|---|
| 3.1 Launcher exists | **FAIL** | The external folder is absent |
| 3.2 Secrets file exists | **FAIL** | Absent |
| 3.3 Secrets file outside the repository | Not run | No file. The launcher refuses an in-repository path; earlier dry-run test 2 confirmed this. |
| 3.4 Secrets permissions | Not run | No file. Gap D3. |
| 3.5–3.10 Credentials not printed, inherited-variable refusal, hook, `env_file` disabled, no prior settings, settings identity | **Not verified at runtime in this milestone** | The earlier dry-run suite passed 19/19 with fake secrets and no connections (launcher document). That evidence predates this milestone and does not cover the real preflight. |
| 4. Database preflight | **Not run** | Blocked |
| 5. API startup and health | **Not run** | Blocked |
| 6. No unintended changes | Not applicable | No process was started and no connection was opened, so there is no before/after state to compare |
| `.env` access | Not run at runtime | In this milestone the repository `.env` was not read by me or by any process I started |
| Neon or production contact | **No claim made** | No process was started in this milestone. Nothing here can confirm the state of Neon or production. |

## 6. Actions taken in this milestone

All actions were read-only:

- listed `%LOCALAPPDATA%\dsh-benchmark\`, which is missing;
- compared the documented source with the scratchpad launcher;
- read `app/main.py` and `app/api/v1/endpoints/health.py`;
- read the ACL of `%LOCALAPPDATA%` with `icacls`.

Nothing else was done: no database, Qdrant, git or service operation was performed.

## 7. Required before re-running this verification

1. **Install the launcher.** Copy the documented source to `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`, then
   confirm its SHA-256 prefix is `9219f7b87264bad0`.
2. **Create the secrets file.** The operator runs it personally in a fresh PowerShell terminal, because it
   prompts for the local PostgreSQL user and password and the local Qdrant API key:
   `& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\bench_run.py" init`
3. **Optional (closes D3).** Add a launcher check that refuses a secrets file whose ACL grants access to anyone
   other than the current user, `SYSTEM` and `Administrators`. Alternatively, accept the inherited ACL and record
   `icacls` output as part of the verification.
4. Re-run this verification with the API in a fresh terminal: `& $PY -I $BR api --dry-run`, then `& $PY -I $BR api`.
   Do a health and readiness check, stop with Ctrl+C, then run the read-only after-checks.

## 8. Final status

**FAIL.** The preconditions D1 and D2 are not met, so the verification was not executed. Do not proceed to
ingestion.

---

## Addendum (2026-12-24, after this report): preconditions partly resolved

These changes were made at the user's request after the failed run. **The runtime verification itself has not
been re-run**, so the FAIL status above stands.

| Item | Status |
|---|---|
| D1 Launcher installed | **Done.** `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`, 14,302 bytes, SHA-256 prefix `d925c54a4acb186d`. It matches the documented source. The folder's access list allows only SYSTEM, Administrators and `Admin`. |
| D3 Permission check | **Done.** The launcher now refuses a secrets file that is a symbolic link or accessible to any principal other than the current user, SYSTEM, Administrators or OWNER RIGHTS. `init` removes inheritance and restricts the file to those principals. The test suite now has 23 tests, all passed, including refusals for `Everyone` and `BUILTIN\Users` read access. |
| D5 Revision | The launcher's revision is now `d925c54a4acb186d`; the earlier `9219f7b87264bad0` is superseded |
| Smoke test of the installed copy | `api --dry-run` refused with exit 3 because `bench-secrets.json` is missing. This is the expected fail-closed result. |
| D2 Secrets file | **Still open.** The operator must run `init` in a fresh terminal and type the local PostgreSQL user and password and the local Qdrant API key |


## Addendum 2 (2026-12-24): re-run attempt stopped at the precondition check

The user reported that `init` was done. The read-only precondition checks found:

| Check | Result |
|---|---|
| `%LOCALAPPDATA%\dsh-benchmark\bench-secrets.json` | **Does not exist.** The folder contains only `bench_run.py`. |
| Search for `bench-secrets*.json` under the user profile and `D:\Dr. Sarah` (depth 6) | Nothing found |
| Inherited managed or `PG*` variables in the verification shell | None |
| Port 8001 | Free |
| Containers | `dsh-ai-brain-postgres-1` on `127.0.0.1:5433` and `dsh-ai-brain-qdrant-1` on `127.0.0.1:6333`, both healthy |

The secrets file is missing, so the verification was **not run**. No process was started and no database or Qdrant
connection was made. **The status remains FAIL (blocked by D2).**

## Addendum 3 (2026-12-24): second re-run attempt stopped at the precondition check

After a second report that `init` was done:

- `%LOCALAPPDATA%\dsh-benchmark\` (user `Admin`) still contains only `bench_run.py`.
- No `bench-secrets*.json` exists in any `C:\Users\*\AppData\Local\dsh-benchmark`.
- No `bench-secrets*.json` exists on `C:\` or `D:\` (searched to depth 7).

The verification was **not run**, and no process or connection was made. **The status remains FAIL (blocked by D2).**

---

## Run 1: actual execution (2026-12-24, 15:05 local)

**Result: FAIL.** The launcher's real database preflight was refused because the stored PostgreSQL password is
wrong. The launcher failed closed as designed, the API never started, and nothing changed.

### Launcher and secrets (executed)

| Check | Result | Evidence |
|---|---|---|
| Launcher present | PASS | `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`, SHA-256 prefix `d925c54a4acb186d`, the documented revision |
| Secrets file present, outside the repository | PASS | `C:\Users\Admin\AppData\Local\dsh-benchmark\bench-secrets.json`, 482 bytes, created 15:04:11, not a reparse point |
| Secrets permissions | PASS | `icacls`: `BUILTIN\Administrators:(F)`, `NT AUTHORITY\SYSTEM:(F)`, `DESKTOP-EL013SD\Admin:(F)`. No inherited `(I)` entries, no other principals. The launcher's own check accepted the file (it got past step 2). |
| No inherited managed or `PG*` variables | PASS | None in the verification shell; the launcher did not refuse at step 1 |
| `api --dry-run` | PASS | Exit 0. It printed `db=127.0.0.1:5433/dsh_ai_brain_benchmark qdrant_prefix=bench storage=…\storage\benchmark downloads=off` and `dry run OK`. That means the `.env` hook was installed and never triggered, settings did not exist before isolation, `env_file` was removed, and the API's `app.state.settings` was the validated object (all checked by the launcher before it printed OK). |
| Real database preflight | **FAIL** | `REFUSED: database preflight failed: OperationalError`, exit 3. The settings line before it shows the target `127.0.0.1:5433/dsh_ai_brain_benchmark`. |
| API startup, health and readiness, graceful stop | **Not reached** | The process exited at the preflight, before importing `app.main` |

### Cause (read-only diagnosis, no values disclosed)

- The PostgreSQL container log at the same moment shows
  `FATAL: password authentication failed for user "dsh_app"`, matched by the `host all all all scram-sha-256` rule.
  So the launcher reached the **local** container and was rejected at authentication.
- The entered user name `dsh_app` **matches** the container's `POSTGRES_USER`.
- The stored password does **not** match the container's `POSTGRES_PASSWORD`. The lengths differ, and the
  mismatch is not caused by leading or trailing whitespace. The comparison was done in memory and printed only
  true or false.
- **Conclusion:** the wrong value was entered at the `init` password prompt. Per this task, nothing was repaired.

### Credential exposure

- The API log was scanned for every stored secret (PostgreSQL password, Qdrant key, `SECRET_KEY`, HMAC key,
  service token). **None was found.**
- No `postgresql+asyncpg://` connection string and no `neon` text appears in the log.
- No secret value was printed by any verification step.

### Before and after state

Read-only `psql` was run through `docker exec` as the container's own `POSTGRES_USER`. No `.env` was read.

| Item | Before | After |
|---|---|---|
| `current_database` / alembic | `dsh_ai_brain_benchmark` / `0009_agent_authorization` | identical |
| users / user_roles / refresh_tokens | 0 / 0 / 0 | identical |
| roles / role_permissions | 5 / 31 | identical |
| sources | 10, all `pending_review` (checksum `f216d568…`) | identical |
| documents / versions / chunks / chunk_embeddings | 0 / 0 / 0 / 0 | identical |
| indexing_runs / vector_collections / ingestion_jobs | 0 / 0 / 0 | identical |
| agents | 5, all inactive and `public` (checksum `73a44513…`) | identical |
| agent_roles / agent_access | 0 / 0 | identical |
| audit_logs / knowledge_audit_logs / retrieval_events | 0 / 0 / 0 | identical |
| `pg_stat_database` tuple writes (insert/update/delete) | 4970/366/28 | **identical:** no write happened in the benchmark database |
| Qdrant collections (`GET /collections`, read-only) | none | none |

`diff` of the full before and after snapshots reported no differences.

### Neon and production

- The only connection attempt by the launcher reached the local container. PostgreSQL logged it, and the target
  printed before it was `127.0.0.1:5433`.
- The URL is built from fixed local parts, and `.env` was never opened (the hook would have ended the process).
- No connection to Neon was made by any verification step.

This is evidence about the processes started in this run. It is not an audit of Neon itself.

### Issues

| # | Issue | Action |
|---|---|---|
| R1 | The wrong PostgreSQL password is stored in `bench-secrets.json` | The operator deletes the file and re-runs `init` (it never overwrites), entering the container's `POSTGRES_PASSWORD`. Then re-run this verification. |
| R2 | `init` cannot detect a wrong password, because it makes no connection | Optional improvement: have `init` test the credentials with one read-only `select 1` against the fixed local target before saving |

### Final status, Run 1

**FAIL.** All launcher isolation and secrets checks passed, but the actual database preflight failed on
authentication, so API startup was not verified. No unauthorized database or Qdrant change occurred. Do not
proceed to ingestion.

## Run 2 attempt (2026-12-24): stopped before the real preflight

- `bench-secrets.json` still has the Run 1 timestamp (15:04:11), so it was **not** recreated. `init` refuses to
  overwrite an existing file.
- The in-memory comparison still shows the stored password does not match the container's `POSTGRES_PASSWORD`.
- `api --dry-run` passed again (exit 0), and the before snapshot is identical to Run 1.
- The real run was **not started**, because it would fail authentication again. Nothing changed.

**Status: FAIL (R1 open).**

## Fix for R1 and R2 (2026-12-24, at the user's request)

- **R1:** the old `bench-secrets.json` (15:04:11, with the wrong PostgreSQL password) was deleted. The folder now
  holds only `bench_run.py`. The operator must run `init` again.
- **R2:** `init` now makes a read-only login test before saving:
  - it refuses inherited `PG*` variables;
  - it makes one PostgreSQL connection to `127.0.0.1:5433/dsh_ai_brain_benchmark` with read-only on and confirms
    `current_database()`;
  - it checks the Qdrant key with `GET /collections`.

  On failure it prints only the error type and saves nothing.
- The launcher was reinstalled: 16,390 bytes, SHA-256 prefix `6473441b7c1431ed`. It matches the documented source.
- Tests: 25/25 passed, including a wrong-password refusal (one failed login attempt against the local container).
  The database snapshot after the tests was identical to the Run 2 baseline, including the tuple write counters.
- The runtime verification has **not** been re-run. **The status remains FAIL until a successful run.**

---

## Run 3: actual execution (2026-12-24, 15:15 local): **PASS**

### Launcher and secrets (executed)

| Check | Result | Evidence |
|---|---|---|
| Launcher revision | PASS | `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`, 19,072 bytes, SHA-256 prefix `1d453968460cc1ca`. It matches `docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`. Tests: 26/26 passed. |
| Secrets file created | PASS | `init --from-containers`, exit 0. It printed `Read local credentials from dsh-ai-brain-postgres-1 and dsh-ai-brain-qdrant-1 (values not shown)`, then `Login test OK: PostgreSQL 127.0.0.1:5433/dsh_ai_brain_benchmark (read-only) and Qdrant http://127.0.0.1:6333`. Container bindings were verified as loopback only. The repository `.env` was not read. |
| Secrets location and permissions | PASS | `C:\Users\Admin\AppData\Local\dsh-benchmark\bench-secrets.json`, outside the repository. `icacls` shows only `BUILTIN\Administrators`, `NT AUTHORITY\SYSTEM` and `DESKTOP-EL013SD\Admin`, with no inherited entries. The launcher's own permission check accepted it. |
| Inherited variables | PASS | None present. The launcher did not refuse at step 1. |
| `.env` hook installed and never triggered; no settings before isolation; `env_file` removed | PASS | `api --dry-run` exit 0, plus both real runs. Any `.env` open or a pre-existing settings instance would have ended the process with `REFUSED`, and none appeared. |

### Actual database preflight (executed)

`[bench] current_database=dsh_ai_brain_benchmark server_addr=172.18.0.2/32 revision=0009_agent_authorization`.
The target line before it was `db=127.0.0.1:5433/dsh_ai_brain_benchmark qdrant_prefix=bench storage=…\storage\benchmark downloads=off`.
`172.18.0.2` is the container's address on the private Docker bridge network, which the launcher accepts.
**PASS.**

### API startup (executed twice)

The second run was made only to fix the network observation; see the issues table.

| Check | Result | Evidence |
|---|---|---|
| Starts through the launcher | PASS | `Application startup complete`, then `Uvicorn running on http://127.0.0.1:8001`. No reload; single process. |
| Uses the validated settings | PASS | The launcher checks `app.main.app.state.settings is settings` and that exactly one settings instance exists before running uvicorn. The process got past that check. |
| Host and port | PASS | The server process's only listening socket is `127.0.0.1:8001` (`Get-NetTCPConnection`, run 2) |
| Network connections | PASS | Run 2 showed only `127.0.0.1 → 127.0.0.1:5433` (the local PostgreSQL container), plus an internal loopback socket pair (asyncio's self-pipe). The log shows every Qdrant request going to `http://127.0.0.1:6333`. **No remote address appeared.** |
| Health | PASS | `GET /api/v1/health` returned `200 {"status":"healthy",…}` |
| Readiness | PASS | `GET /api/v1/health/readiness` returned `200 {"status":"ready","checks":{"postgres":"up",…,"qdrant":"up"}}`. These read-only probes were the only endpoints called. |
| Startup Qdrant contact | PASS | `GET http://127.0.0.1:6333/collections` 200, a read-only listing |
| Graceful stop | PASS | Ctrl+Break to the API's process group. The log shows `Shutting down`, then `app.main: Shutdown complete`, `Application shutdown complete` and `Finished server process`, about 0.2 seconds after the signal, with no forced kill. Afterwards port 8001 was closed and the server processes were gone. |

### Credential exposure (executed)

- The API log was scanned for every stored secret: **none found**, in either run.
- No connection string and no `neon` text appears in the log.
- No verification step printed a secret value.

### Before and after state (executed)

Read-only `psql` was run through `docker exec` as the container's `POSTGRES_USER`.

- **No differences** between the full before and after snapshots, by `diff`. That covers:
  - migration `0009_agent_authorization`;
  - users 0, user_roles 0, refresh_tokens 0;
  - roles 5, role_permissions 31;
  - sources 10, all `pending_review`, same checksum;
  - documents, versions, chunks and embeddings all 0;
  - indexing runs, collections and jobs all 0;
  - 5 agents, all inactive and `public`, same checksum;
  - agent_roles 0, agent_access 0;
  - all audit and retrieval-event tables 0.
- PostgreSQL's `pg_stat_database` tuple counters stayed at **4970/366/28** (insert/update/delete), so no row
  was written in the benchmark database.
- Qdrant collections: none before, none after.
- `storage/benchmark` was not created.
- The git working tree is unchanged by this run.

### Neon and production

During the observed run the API process had no connection to any non-loopback address, and `.env` was never
opened. The only database it reached was the local container, which identified itself as
`dsh_ai_brain_benchmark`. **No process started by this verification contacted Neon or production.**

This is evidence about this run's processes. It is not an audit of Neon itself.

### Issues and limitations

| # | Item | Impact |
|---|---|---|
| L1 | Exit code 3 after a graceful stop. uvicorn re-raises the captured Ctrl+Break after a clean shutdown, and the Windows C runtime reports that as exit code 3. That is the same code the launcher uses for `REFUSED`. | Cosmetic. Distinguish by the log (`REFUSED:` versus `Application shutdown complete`). Optional: give `refuse()` a unique exit code. |
| L2 | The venv `python.exe` is a redirector, so the server runs as its child process. Run 1's network observation queried the redirector's PID and saw nothing. | Fixed in run 2 by observing the child PID |
| L3 | The `pg_stat_activity` session query returned no output in either run (a quoting issue in the helper) | Not needed for the conclusion; the TCP table gives the network evidence |
| L4 | `init` without `--from-containers` depends on pasting into hidden prompts, which failed repeatedly | Use `init --from-containers` |
| L5 | Two API start-and-stop cycles were run, the second only to collect network evidence | Both were read-only; the state was identical afterwards |

### Final status

**PASS.** All launcher checks passed. The actual database preflight succeeded and confirmed
`dsh_ai_brain_benchmark` at `0009_agent_authorization` on `127.0.0.1:5433`. The API started, passed health and
readiness, and stopped cleanly. No `.env` file was opened, no credentials were exposed, and there were no
database, Qdrant or storage changes. Ingestion has **not** started; it still needs the owner decisions D1–D5 and
the administrator bootstrap.
