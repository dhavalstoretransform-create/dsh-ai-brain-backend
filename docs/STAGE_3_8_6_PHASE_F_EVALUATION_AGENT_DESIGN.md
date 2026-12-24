# Stage 3.8.6 Phase F: evaluation agent design

**Status: ENDPOINT IMPLEMENTED (section 3); SETUP NOT DONE.** No agent, user, role mapping or rule has been created in the benchmark database. The setup (section 4) needs explicit authorization.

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

## 5. Open issue: the `member` mapping

Mapping `member` lets **every** `member` user use the evaluation agent. In the benchmark database the evaluator would be the only `member`, so the effect is limited to that user. Elsewhere, this mapping would be too broad.

Options:
- **(a)** Keep `member`, as approved, for the isolated benchmark only. Record that it must never be done on Neon or production. **Recommended for now.**
- **(b)** Add a dedicated `evaluator` role (only `knowledge.read`) through a migration, then map only that role. This is cleaner, but it is a schema and data change that needs its own approval.

## 6. Verification after setup (read-only)

- The agent row: active, `internal` ceiling, 2 document rules (`retrieve`, with expiry), 1 mapping (`member`).
- The five original agents are unchanged (row hashes).
- Audit rows: `agent.created`, ceiling changed, rule ×2, role granted, agent activated.
- Retrieval as the evaluator returns only chunks of the 2 documents. The super-admin is denied with 403 (no bypass). A user without a mapped role is denied.
- Each request writes exactly one `knowledge_retrieval_events` row.

## 7. Teardown and rollback (all reversible, through the API)

Deactivate the agent, then revoke the role, then delete the rules (or let them expire). Lower the ceiling back to `public` if needed. The agent row and the audit trail remain; there is no delete endpoint, by design.
