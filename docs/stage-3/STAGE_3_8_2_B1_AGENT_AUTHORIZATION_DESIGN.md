# Stage 3.8.2 B1 – Agent Authorisation Design

**Status: design for review. Nothing here is implemented.** There is no migration 0009, no agent
administration API, and no change to `set_agent_access` or `set_agent_active` in the codebase.
Implementation needs the owner's approval of this document.

## 1. Goal

Before Stage 3.8.3 serves retrieval, the platform needs three things it does not have:
1. a record of **which users may use which agent** (today any `knowledge.read` holder could call
   any agent once retrieval exists);
2. an **administration path** for the owner to activate agents and set their ceiling, rules and
   role mappings (today only service functions exist, and they need only `agents.manage`);
3. a **retrieval log** that supports audit and abuse review without storing what users asked.

Non-goals: no grants, no activations, no role mappings, no per-agent source choices. Those are the
owner's decisions (D7), made through the API once it exists.

## 2. Decisions

| # | Decision |
|---|---|
| D3 | Map user roles to agents in a PostgreSQL table, `knowledge_agent_roles`, not in `AgentRegistry` configuration. |
| D4 | Retrieval keeps `knowledge.read`. No `knowledge.retrieve` permission. |
| D5 | `agents.manage` **and** `knowledge.approve` for: activating an agent, raising its sensitivity ceiling, granting metadata / retrieve / full access, adding a role mapping. `agents.manage` alone for safety reductions: deactivating, lowering the ceiling, deny rules, removing a rule, removing a role mapping. |
| D6 | The retrieval log stores the query's SHA-256 and character length only, never its text. |
| D7 | Which roles, sources and ceiling each agent gets is the owner's decision. None is pre-set. |

With the seeded roles, `owner` and `super_admin` hold both permissions; `admin` holds only
`agents.manage`, so an administrator can always make an agent safer but never widen it.

## 3. Data model (migration 0009, additive, no seed)

### `knowledge_agent_roles`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `agent_id` | uuid FK `knowledge_agents` ON DELETE CASCADE | |
| `role_id` | uuid FK `roles` ON DELETE RESTRICT, indexed | a role in use by an agent cannot be dropped silently |
| `reason` | text, default `''` | |
| `granted_by_id` | uuid FK `users` ON DELETE SET NULL | |
| `created_at` | timestamptz default `now()` | |

Unique `(agent_id, role_id)`. Empty after migration. **No mapping means no user may use the agent**,
whatever its access rules say.

### `knowledge_retrieval_events` (append-only)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `created_at` | timestamptz default `clock_timestamp()` | |
| `user_id` | uuid FK `users` ON DELETE SET NULL | |
| `agent_id` | uuid FK `knowledge_agents` ON DELETE RESTRICT | nullable: the request may name no valid agent |
| `endpoint` | `search` \| `context` | |
| `collection_id` | uuid FK `knowledge_vector_collections` RESTRICT | nullable |
| `query_sha256` | char(64) hex, nullable | D6 |
| `query_chars` | int ≥ 0 | D6 |
| `k`, `candidate_count`, `authorized_count`, `returned_count` | int ≥ 0 | check: returned ≤ authorised ≤ candidates |
| `returned_chunk_ids` | uuid[], at most 20 | ids only |
| `latency_ms` | int ≥ 0 | |
| `outcome` | `ok` \| `denied` \| `rate_limited` \| `unavailable` \| `invalid` | |

Indexes `(agent_id, created_at)` and `(user_id, created_at)`. UPDATE and DELETE refused by the
existing `kms_append_only('user_id')` trigger function (only the FK may clear `user_id` when the
user is deleted). There is no column for query text, chunk text or vectors.

The hash is unsalted SHA-256 so identical queries can be grouped. Short, common queries can be
guessed from it; if that is unacceptable, use HMAC-SHA-256 with a server secret instead (open
question Q2).

`downgrade()` refuses while either table has rows. Applied to the local test database only until
the owner approves Neon.

## 4. Administration API

Prefix `/api/v1/knowledge/agents`. `{agent_key}` is the registry key (`owner`) or agent code (`OWNER`).

| Method and path | `agents.manage` | `knowledge.approve` |
|---|---|---|
| `GET /`, `GET /{agent_key}` | ✓ | |
| `POST /{agent_key}/activate` | ✓ | ✓ |
| `POST /{agent_key}/deactivate` | ✓ | |
| `PUT /{agent_key}/sensitivity-ceiling` | ✓ | when raising |
| `GET /{agent_key}/access-rules` | ✓ | |
| `PUT /{agent_key}/access-rules` (one source or one document) | ✓ | for metadata / retrieve / full |
| `DELETE /{agent_key}/access-rules/{rule_id}` | ✓ | |
| `GET /{agent_key}/roles` | ✓ | |
| `PUT /{agent_key}/roles/{role_name}` | ✓ | ✓ |
| `DELETE /{agent_key}/roles/{role_name}` | ✓ | |

Behaviour:
- Bodies forbid unknown fields; every change accepts an optional `reason` (≤ 500 characters).
- Activate, deactivate, ceiling and role grant are idempotent: repeating the current state writes
  nothing and no audit row.
- `PUT access-rules` takes exactly one existing `source_id` or `document_id` and replaces that
  target's rule; `expires_at` must be timezone-aware and in the future.
- Removing a rule falls back to the next rule in precedence, or to default deny.
- Activation has no further precondition: an active agent without an allowing rule and a role
  mapping still serves nothing.
- Responses never include document text.

The same rules are enforced in the service layer, not only in route dependencies:
`knowledge.service.set_agent_access` requires `knowledge.approve` for any level other than `deny`,
and `set_agent_active(..., True)` requires it for activation. This tightens today's behaviour
(both need only `agents.manage`); no application code path calls them today except tests.

Audit (`knowledge_audit_logs`): `agent.activated`, `agent.deactivated`,
`agent.sensitivity_ceiling_set`, `agent_role.granted`, `agent_role.revoked` (entity `agent`, so
the existing entity-type check needs no change), `agent_access.set`, `agent_access.removed`
(entity `agent_access`). Reasons are recorded when given.

## 5. How Stage 3.8.3 uses it

For a search or context request by user U for agent A over collection C:
1. U holds `knowledge.read` (D4), else 403.
2. A exists and is active, and one of U's roles is mapped to A in `knowledge_agent_roles`, else
   `denied` (the response does not reveal which check failed).
3. The query is embedded in C's space; Qdrant is searched with payload pre-filters for efficiency only.
4. Every hit is re-checked in PostgreSQL with `authorize_chunk_ids(session, A, ids, collection_id=C)`
   (Part A: verified serving run, approvals, ceiling, rules, default deny).
5. One `knowledge_retrieval_events` row is written for every request, including denied and failed ones.

## 6. Rollout

1. Owner approves this design (and answers the open questions).
2. Implement migration 0009, the service, the API and the service tightening; test against the
   local `*_test` database only.
3. Owner approves applying 0009 to the Neon development database.
4. Owner makes each D7 decision through the API: per agent, which roles, which sources or
   documents at which level, which ceiling, and when to activate.

A prototype of step 2 was written during this stage and removed from the repository
before review. It is kept outside the repository, as a reference only, and is not part of this
proposal unless approved.

## 7. Test plan

- Every route needs `agents.manage` (403 for `coach`).
- Widening actions return 403 for `admin` and succeed for `owner`; reductions succeed for `admin`.
- Rule validation (one target, target exists, aware future expiry, unknown fields 422);
  replacement instead of duplication; removal falls back to default deny.
- Idempotence writes no second row or audit entry.
- Nothing activates or grants as a side effect (a rule never activates an agent).
- Migration: tables empty after upgrade, no agent changed, no query-text column, events
  append-only and bounded, downgrade refuses while rows exist, `alembic check` clean.

## 8. Open questions for the owner

- **Q1.** Should activation require at least one role mapping and one allowing rule, or stay
  unconditional (an active agent with neither still serves nothing)?
- **Q2.** Plain SHA-256 or keyed HMAC-SHA-256 for `query_sha256`?
- **Q3.** Retention period for `knowledge_retrieval_events` (append-only rows grow without limit).
- **Q4.** Should `super_admin` bypass role mappings for testing, or be mapped explicitly like any role?
