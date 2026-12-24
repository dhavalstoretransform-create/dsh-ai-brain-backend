# Stage 3.8.6 Phase F: evaluation agent design

**Status: DESIGN ONLY. No agent, user, role mapping or rule has been created.** Implementation and execution need explicit authorization.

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

## 3. Code change needed (Phase F implementation, not yet done)

`POST /knowledge/agents`:
- **Permission:** `agents.manage`. Creation widens nothing: the agent is inactive with no rules, so `knowledge.approve` is not needed. This is consistent with D4.
- **Body:** `agent_code`, `registry_key`, `name`, `description`, `reason`, and optional metadata. `is_active` and `max_sensitivity_level` are **not accepted**; they are always `false` and `public`.
- **Responses:** 201 with the agent view (including the unmet activation prerequisites). 409 on a duplicate code or key; 422 on invalid formats.
- **Audit:** `agent.created` in `knowledge_audit_logs`, with the actor, client and new values, in the same transaction.
- **Tests** (unit and integration):
  - inactive and public at creation, with no rules and no mappings;
  - `is_active` or a ceiling in the body is rejected;
  - duplicate code or key gives 409; the five seeded agents are unchanged;
  - 403 without `agents.manage` (`admin` has it; `member` does not);
  - the audit row is written;
  - a newly created agent cannot be activated (409 listing the prerequisites);
  - `authorize_agent_use` denies it while inactive.

No migration is needed: the table already supports new rows. Existing tests are not modified.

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
