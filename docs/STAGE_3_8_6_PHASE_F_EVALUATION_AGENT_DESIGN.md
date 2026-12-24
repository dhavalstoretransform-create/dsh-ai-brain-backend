# Stage 3.8.6 Phase F: evaluation agent design

**Status: ENDPOINT IMPLEMENTED (section 3); SETUP DONE in the local benchmark database on 2026-12-24 (section 4.2).** `retrieval_eval` is active with the `internal` ceiling, 2 document `retrieve` rules expiring 2027-01-23 14:19:33 UTC, and the `member` mapping. One evaluator user exists with only the `member` role. The five seeded agents are unchanged. No retrieval request has been made (Phase G).

Approved earlier decisions this design follows:
1. The evaluation agent comes from a new, audited `POST /knowledge/agents` endpoint (`agents.manage`). It is always created inactive, with a `public` ceiling and no rules, and the endpoint gets tests.
2. The evaluator uses the existing `member` role.
3. Claude drafts the labels and the project manager confirms them (Phase H).

## 1. What exists (inspected)

- **Agent records** (`knowledge_agents`): `agent_code` (`^[A-Z][A-Z0-9_]{1,31}$`, unique), `registry_key` (`^[a-z][a-z0-9_]{1,48}$`, unique), name, description, `is_active` (default false), `max_sensitivity_level` (default `public`), metadata.
  - The five agents were seeded by migration `0004`.
  - **There is no create endpoint.** `app/modules/agents/registry.py` (`AgentRegistry`) is not used anywhere; agents exist only as database rows.
- **Administration** (`/knowledge/agents/{key}/…`, all `agents.manage`): activate, deactivate, sensitivity ceiling, access rules (put, delete) and roles (put, delete). Anything that widens access also needs `knowledge.approve`.
  - Activation is refused unless there is a role mapping, a live usable rule, a rule granting `retrieve` or `full`, and a valid ceiling. A refused activation is audited.
- **Agent use** (`agent_policy.authorize_agent_use`): `knowledge.read`, the agent active, and an explicit mapping to one of the user's roles. There is no `super_admin` bypass (D7). Every failure gives the same 403.
- **Per-chunk access** (`access.py`): default deny, document rule over source rule, expiry, sensitivity ceiling, `restricted` needs a document rule, and only chunks of the verified indexing run.
- **Retrieval audit:** every request writes one `knowledge_retrieval_events` row in the same transaction as validation. No audit row means no result.
- **Roles:** `member` and `coach` have only `knowledge.read`. There is no endpoint for creating roles, so a new role would need a migration.

## 2. The evaluation agent

| Field | Value | Reason |
|---|---|---|
| `agent_code` | `RETRIEVAL_EVAL` | unique; clearly not a product agent |
| `registry_key` | `retrieval_eval` | matches both the database pattern and the retrieval route pattern |
| `name` | `Retrieval Evaluation (benchmark only)` | |
| `description` | "Evaluation-only agent for the Stage 3.8.6 retrieval benchmark. Not user-facing. Reads only the documents explicitly granted to it." | |
| metadata | `{"purpose": "evaluation", "benchmark_only": true, "stage": "3.8.6"}` | marks the record for audits and later cleanup |
| `is_active` at creation | `false` | approved decision (1) |
| Ceiling at creation | `public` | approved decision (1) |
| Ceiling for the benchmark | **`internal`** | both documents and sources are `internal`; never `confidential` or `restricted` |
| Tools or administrative rights | none | agents have no permissions of their own; administration belongs to users |

The five existing agents (OWNER, LEARNING, COACHING, PLATFORM, SALES) are never read for writing, never changed and never mapped.

## 3. `POST /knowledge/agents` (implemented 2026-12-24)

**Implemented:** the API endpoint, its validation, audit and automated tests.

**Not implemented (section 4, needs separate authorization):** creating the evaluation agent, the evaluator user, the sensitivity configuration, the document access rules, the role mapping and activation. Phase F is therefore **not finished**.

### Endpoint

`POST /api/v1/knowledge/agents` → **201 Created** with `AgentResponse`.

| Part | File |
|---|---|
| Request schema `AgentCreate` | `app/modules/knowledge/agent_schemas.py` |
| Service `create_agent` | `app/modules/knowledge/agents.py` |
| Route | `app/api/v1/endpoints/knowledge_agents.py` |

No migration: the existing `knowledge_agents` table and its constraints are used as they are. The existing patterns are reused unchanged: the route dependency `require_permission`, the `transaction(session)` helper, `record_knowledge_event`, `AgentResponse` and `_view`.

### Request (`AgentCreate`; unknown fields are rejected with 422)

| Field | Rule |
|---|---|
| `agent_code` | required; `^[A-Z][A-Z0-9_]{1,31}$` (the database `agent_code_format` CHECK) |
| `registry_key` | required; `^[a-z][a-z0-9_]{1,48}$` (the database `registry_key_format` CHECK) |
| `name` | required; trimmed; 1–100 characters |
| `description` | optional; trimmed; at most 2000 characters |
| `metadata` | optional; flat: at most 20 keys `^[a-z][a-z0-9_]{0,39}$`; values boolean, integer or text of at most 200 characters; no nesting, lists or null |
| `reason` | optional; the project's `Reason` type |

Not accepted, because any unknown field gives 422: `is_active`, `active`, `enabled`, `max_sensitivity_level`, `sensitivity_ceiling`, `roles`, `role_mappings`, `access_rules`, `document_access_rules`, `source_access_rules`, `permissions`, `id`, `created_by_id`, `updated_by_id`.

### Response (`AgentResponse`, the existing schema)

`id`, `agent_code`, `registry_key`, `name`, `description`, `is_active` (always `false`), `max_sensitivity_level` (always `public`), `access_rule_count` (0), `roles` (`[]`), `activation_prerequisites_met` (`false`), `activation_problems` (`["no_role_mapping", "no_access_rule", "no_content_rule"]`), `created_at`, `updated_at`.

### Errors

| Status | When |
|---|---|
| 401 | not signed in |
| 403 `permission_denied` | no `agents.manage` |
| 422 | invalid, missing or unknown fields |
| 409 `conflict` | the `agent_code` or `registry_key` is already used |

### Authorization

- The route dependency `require_permission(agents.manage)` **and** the service check `_require(actor, MANAGE, "create", …)`: two layers.
- **No role-name bypass.** `super_admin` can create only because its seeded role holds `agents.manage`; with that permission removed it gets 403 (tested).
- `knowledge.approve` is not needed, because a new agent reaches nothing (D4). Widening it later (ceiling, rules, mapping, activation) still needs `knowledge.approve` through the existing routes.

### Defaults (set by the service, not by the caller)

`is_active=false`, `max_sensitivity_level='public'`, no rows in `knowledge_agent_access` or `knowledge_agent_roles`, and `created_by_id` and `updated_by_id` set to the actor.

### Duplicates and existing agents

An existing code or key is refused before any write; a concurrent duplicate is caught at insert. Both give 409 and roll back. Existing agent rows are never read for writing or updated.

### Audit (fail closed)

- One `agent.created` row in `knowledge_audit_logs`: actor, entity (the new agent ID), IP address and user agent, request ID, timestamp, and new values (`agent_code`, `registry_key`, `name`, `is_active`, `max_sensitivity_level`, `metadata`, and `reason` if given). The description is not copied into the audit row; values go through the existing `redact`.
- The audit row is written in the **same transaction** as the agent. If writing the audit row fails (a database error or an exception), the whole request rolls back and no agent exists. This is tested, and a mutation that commits before the audit row makes both of those tests fail.

### Tests (all passing)

| File | Tests | Covers |
|---|---|---|
| `tests/unit/test_agent_create_schema.py` | 30 | valid request; state and grant fields refused; patterns equal the model's CHECK constraints; valid and invalid codes, keys, names, descriptions and metadata |
| `tests/integration/test_knowledge_agent_create_api.py` | 56 | 401; 403 for `coach`, `member`, and `member` with `knowledge.approve`; `admin` (`agents.manage` only) creates an inactive `public` agent with 0 rules and 0 mappings and one audit row; minimal body and trimming; 15 privilege-related fields give 422, even for `owner`; 21 invalid values give 422; 4 missing-field cases give 422; code, key or both clashing gives 409 with the existing agent byte-identical and no audit row; creating twice gives 409 and keeps the first; other agents untouched; a new agent cannot be activated (409, audited) or used by anyone, `super_admin` included; `super_admin` without `agents.manage` gives 403; `super_admin` creates through its permission; an audit failure (database error, or exception) leaves no agent and no audit row |

**Results (isolated runner, database `127.0.0.1:5433/dsh_ai_brain_test`, `.env` not read):**
- focused endpoint tests: 56/56;
- schema tests: 30/30;
- agent, authorization and knowledge-module tests (`test_agent_*`, `test_auth`, `test_knowledge_*`, `test_retrieval_search_api`): **538 passed**;
- **full suite: 2044 passed, 3 skipped, 0 failed** (7 min 53 s). That is the previous 1958 plus 86 new tests. The skips are the same as before: 2 model-download tests and 1 POSIX-only sandbox test.

**Mutation checks** (the file was restored byte for byte after each):
- new agents created active: 2 tests fail;
- a commit before the audit row: both audit-failure tests fail;
- the service permission check removed: still blocked by the route dependency (403), as intended.

### Benchmark database after implementation (read-only check)

The 5 agents are unchanged: inactive, `public`, and their `updated_at` is still the seed time. There are 0 access rules, 0 role mappings, 0 retrieval events and 0 `agent.created` audit rows. A snapshot of the benchmark database and Qdrant is identical to the one taken after activation. The tests ran only against `dsh_ai_brain_test`.

## 4. Benchmark setup sequence (after authorization; each step through the API and audited)

| # | Step | API | Permission |
|---|---|---|---|
| 1 | Create the evaluator user, role `member` only | `POST /users` (`roles: ["member"]`; the password is entered at a terminal prompt) | `users.create` |
| 2 | Create the agent | `POST /knowledge/agents` (new) | `agents.manage` |
| 3 | Set the ceiling to `internal` | `PUT /knowledge/agents/retrieval_eval/sensitivity-ceiling` | `agents.manage` and `knowledge.approve` |
| 4 | **Document rules**, `retrieve`, for exactly the 2 documents, each with `expires_at` (for example 30 days) | `PUT /knowledge/agents/retrieval_eval/access-rules` ×2 | `agents.manage` and `knowledge.approve` |
| 5 | Map the `member` role | `PUT /knowledge/agents/retrieval_eval/roles/member` | `agents.manage` and `knowledge.approve` |
| 6 | Activate the agent | `POST /knowledge/agents/retrieval_eval/activate` | `agents.manage` and `knowledge.approve` |

**Least-privilege choices:**
- **Document rules rather than source rules**, so that a future document added to either source is not granted automatically.
- **`retrieve` rather than `full`**: chunks only, no full-text access.
- **A rule expiry**, so the grant is time-limited.
- **An evaluator user with only `knowledge.read`**, through `member`. The evaluation runner signs in as this user, never as the super-admin.

### 4.1 Prepared setup script (outside the repository)

`%LOCALAPPDATA%\dsh-benchmark\phase_f_setup.py` (SHA-256 prefix `a4dc645f10407bfd`) runs the sequence above through the application API. It loads the activation script as its library and refuses to run if that file's hash differs from `0e01b304d438093f`.

| Mode | What it does |
|---|---|
| `--preflight-only` | Read-only checks, then stops. No prompt, no API process. |
| (no argument) | Preflight, prompts, the 6 steps, read-back, logout, cleanup, after-snapshot. |
| `--verify-only` | Read-only check of the end state. |

**Preflight (read-only; any failure means REFUSED and nothing starts):**
- isolation: no inherited database or Qdrant variables, the launcher hash, the secrets file, containers bound to loopback only, port 8001 free, no launcher process running;
- the database revision is `0009_agent_authorization`;
- the activation end state still holds (2 versions, 2 documents and 2 sources active);
- exactly the five seeded agents, all inactive and `public`; no `retrieval_eval`; 0 access rules; 0 role mappings; 0 retrieval events;
- the `member` role holds exactly `knowledge.read`;
- the index: 170 points, every ID, payload and vector compared with PostgreSQL; collection configuration checked;
- a before-snapshot.

**Prompts:** the administrator's email and password, then the new evaluator's email and password (entered twice). Passwords are read with `getpass`, are never written anywhere, and are removed from every error message. The script refuses before starting anything when a value is empty, the two evaluator passwords differ, the evaluator email is the administrator's, or the evaluator password equals the administrator's. After login it requires `users.create`, `agents.manage` and `knowledge.approve` before any write.

**Fail-stop:** each step must return its exact expected status and content (for example, the user's roles must be exactly `["member"]` and the new agent inactive and `public`). The first failure stops the run, and nothing is retried. A repeated run is refused at preflight because `retrieval_eval` already exists. Cleanup (logout, stopping only the API process this script started) runs in a `finally` block with Ctrl+C ignored.

**After-snapshot (must match exactly, or the result is FAILED):**

| Change | Expected |
|---|---|
| `users`, `user_roles` | +1 each |
| `knowledge_agents` | +1 |
| `knowledge_agent_access` | +2 |
| `knowledge_agent_roles` | +1 |
| `knowledge_audit_logs` | +6: `agent.created`, `agent.sensitivity_updated`, `agent_access.created` ×2, `agent_role.granted`, `agent.activated` |
| `audit_logs`, `refresh_tokens`, `login_attempts` | change from user creation, login and logout (counted, not judged) |
| every pre-existing row of `users` (except `last_login_at`/`updated_at`), `user_roles`, `knowledge_agents` (the five seeded agents), the two audit tables | unchanged (full-row hashes over the pre-existing IDs) |
| every other table: roles, permissions, sources, documents, versions, chunks, collections, indexing runs, approvals, jobs, retrieval events | unchanged (full-row hashes) |
| Qdrant | unchanged (fingerprint over every point's ID, payload and vector) |

The end state is also checked directly: the new agent is active, `internal`, purpose `evaluation`, created by the operator; exactly 2 allow rules, document-level, `retrieve`, for the 2 documents, expiring within 30 days; exactly one mapping, `member`; exactly one new active user, whose only role is `member`.

**Verification so far (no write):**
- `phase_f_setup_tests.py` (SHA-256 prefix `1414cebe03d6f122`): 154/154 pass. The tests use a fake API that applies the real rules (password policy, duplicate 409s, unknown fields refused, past expiry refused, activation prerequisites), and cover the start and end states, the snapshot rules, static safety and every result code.
- Two failures found while writing the tests were fixed in the script. First, the new rule and mapping rows would have been reported as unexpected changes; those tables are now hashed over their pre-existing IDs. Second, the prompt stage was missing from the report.
- A real `--preflight-only` against the benchmark database (report `phase_f_setup_20261224-193905-502d8a`): PREFLIGHT_OK. The database and Qdrant snapshot was byte-identical before and after.
- An earlier preflight attempt (`phase_f_setup_20261224-193849-7f2c1e`) was REFUSED, as designed. The index check it reused expects versions in `indexed` status, which activation ended. The preflight now uses the index checks of the activation script's `--verify-only`.

**Execution attempts by the operator (both stopped safely, nothing created):**
- `phase_f_setup_20261224-194036-5c4de2`: REFUSED at the prompt. The evaluator password equalled the administrator password. No login and no write.
- `phase_f_setup_20261224-194417-767cbd`: FAILED at `create-user`. `POST /users` returned 422 `validation_error` (the application's password policy). It was the first write and it was rejected, so no user, agent, rule or mapping exists. The run added only the login and logout (`audit_logs` 21 → 23) and one refresh token, already revoked. All other rows and Qdrant are unchanged (after-snapshot and an independent SQL check).
- Fix: the script now applies the application's password rules before anything starts: 12 to 128 characters, no leading or trailing space, at least 4 different characters, and not containing the part of the evaluator email before the @ when that part is 4 or more characters. The prompt states these rules. The server's common-password list is still checked only by the server. Rerun of `--preflight-only` after the fix (`phase_f_setup_20261224-194620-21949b`): PREFLIGHT_OK.

- `phase_f_setup_20261224-194831-c8f00a`: **SUCCESS** (section 4.2).

**Not done by the script:** no retrieval request (that is Phase G), no source, document, version or index change, and no change to the five seeded agents.

### 4.2 Execution record (run `20261224-194831-c8f00a`, SUCCESS; verified independently)

Run by the operator at their own terminal; started 19:48:31 and finished 19:49:35 local time (UTC+5:30). All 7 API steps returned the expected status and content. Logout returned 204, the one API process the script started was stopped, and no launcher process was left running.

**Independent read-only verification (SQL, the script's `--verify-only` run `20261224-195010-768dc3` = SUCCESS, snapshots):**

| Check | Result |
|---|---|
| `RETRIEVAL_EVAL` / `retrieval_eval` | active, `internal`, metadata `{"purpose": "evaluation", "benchmark_only": true, "stage": "3.8.6"}`, created by the super-admin |
| Access rules | exactly 2: document-level, `retrieve`, allow, for *Podcast Episodes Catalog* and *Founder Voice, Story & Podcast Guide*; expire 2027-01-23 14:19:33 UTC; no source rule |
| Role mappings | exactly 1: `member` |
| Evaluator user | 1 new user, active, roles exactly `member` (`is_verified` false; login and retrieval do not check it) |
| Five seeded agents | inactive, `public`, seed metadata, `updated_at` still the seed time 08:41:52 UTC |
| `knowledge_audit_logs` | +6 exactly: `agent.created`, `agent.sensitivity_updated`, `agent_access.created` ×2, `agent_role.granted`, `agent.activated`; each with an actor and a reason saying it is not an owner decision |
| `audit_logs` | +4: `auth.login_succeeded`, `users.created`, `users.roles_assigned`, `auth.logout`; 0 unrevoked refresh tokens |
| Everything else | unchanged: pre-existing rows of all tables (full-row hashes), documents and sources (2 active, 8 `pending_review`), versions, chunks, index, approvals, roles and permissions; 0 retrieval events; Qdrant fingerprint (170 points) unchanged |
| Reports | sanitized: no email or password in either report |

**Rollback, if needed (through the API, audited):** deactivate the agent, revoke the `member` mapping, delete the two rules (or let them expire on 2027-01-23), and deactivate the evaluator user. See section 7.

## 5. Open issue: the `member` mapping

Mapping `member` lets **every** `member` user use the evaluation agent. In the benchmark database the evaluator would be the only `member`, so the effect is limited to that user. Elsewhere, this mapping would be too broad.

Options:
- **(a)** Keep `member`, as approved, for the isolated benchmark only. Record that it must never be done on Neon or production. **Chosen by the project manager on 2026-12-24 ("prepare the evaluation agent setup with the member role").** The preflight requires that `member` holds exactly `knowledge.read`.
- **(b)** Add a dedicated `evaluator` role (only `knowledge.read`) through a migration, then map only that role. This is cleaner, but it is a schema and data change that needs its own approval.

## 6. Verification after setup (read-only)

- The agent row: active, `internal` ceiling, 2 document rules (`retrieve`, with expiry), 1 mapping (`member`).
- The five original agents are unchanged (row hashes).
- Audit rows: `agent.created`, ceiling changed, rule ×2, role granted, agent activated.
- Phase G (not part of the setup script): retrieval as the evaluator returns only chunks of the 2 documents. The super-admin is denied with 403 (no bypass). A user without a mapped role is denied.
- Phase G: each request writes exactly one `knowledge_retrieval_events` row.

## 7. Teardown and rollback (all reversible, through the API)

Deactivate the agent, then revoke the role, then delete the rules (or let them expire). Lower the ceiling back to `public` if needed. Deactivate the evaluator user with `PATCH /users/{id}/status`. The agent row, the user row and the audit trail remain; there is no agent delete endpoint, by design.
