# Stage 3.8.2 Part B – Agent Authorisation

**Status: implemented and tested on the local `*_test` database. Migration 0009 has not been
applied to Neon.** All five agents (OWNER, LEARNING, COACHING, PLATFORM, SALES) stay inactive. No
role mapping and no access rule is created by the migration or by any code path. Every one is an
owner decision, made through the API below.

The B1 design (Part A) left four open questions. The owner's decisions (Part B spec, D1–D7) replace
them, as follows.

## 1. Decisions

| # | Decision | Where |
|---|---|---|
| D1 | User roles are mapped to agents in a PostgreSQL table, `knowledge_agent_roles`. | migration 0009, `KnowledgeAgentRole` |
| D2 | Retrieval keeps `knowledge.read`. There is no `knowledge.retrieve` permission. | `agent_policy.authorize_agent_use` |
| D3 | Activation needs every prerequisite (§4). | `agent_policy.activation_problems` |
| D4 | Changes that widen access need `agents.manage` **and** `knowledge.approve`. Changes that narrow it need `agents.manage` only (§3). | `knowledge.agents`, `knowledge.service` |
| D5 | Queries are recorded as HMAC-SHA256 hex plus key id plus character count, never as text. A missing key fails closed. | `retrieval.hashing`, `retrieval.audit` |
| D6 | Retrieval events are append-only for 90 days by default (configurable, at least 30). After that only the controlled purge can remove them. | trigger in 0009, `scripts/purge_retrieval_events.py` |
| D7 | `super_admin` gets no implicit agent access. It needs an explicit mapping like any other role. | `authorize_agent_use` |

With the seeded roles, `owner` and `super_admin` hold both permissions. `admin` holds only
`agents.manage`, so an administrator can always make an agent safer but never widen what it reaches.
`coach` and `member` cannot administer agents.

## 2. Data model (migration `0009_agent_authorization`, additive, no seed)

### `knowledge_agent_roles`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `agent_id` | uuid FK `knowledge_agents` ON DELETE CASCADE | |
| `role_id` | uuid FK `roles` ON DELETE RESTRICT, indexed | a role in use by an agent cannot be dropped |
| `reason` | text, default `''` | |
| `granted_by_id` | uuid FK `users` ON DELETE SET NULL | |
| `created_at` | timestamptz default `now()` | |

The pair `(agent_id, role_id)` is unique (`uq_knowledge_agent_roles_agent_role`), so a mapping can
never be duplicated. The table is empty after migration. **With no mapping, no user can use the agent.**

### `knowledge_retrieval_events` (append-only)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `created_at` | timestamptz default `clock_timestamp()` | |
| `user_id` | uuid FK `users` ON DELETE SET NULL | |
| `agent_id` | uuid FK `knowledge_agents` ON DELETE RESTRICT, nullable | |
| `endpoint` | `search` \| `context` | check |
| `collection_id` | uuid FK `knowledge_vector_collections` RESTRICT, nullable | |
| `query_hmac` | char(64) lowercase hex, nullable | check format |
| `query_key_id` | varchar(32), nullable | check format; null exactly when `query_hmac` is null |
| `query_chars` | int ≥ 0 | |
| `k`, `candidate_count`, `authorized_count`, `returned_count` | int ≥ 0 | check: returned ≤ authorised ≤ candidates |
| `returned_chunk_ids` | uuid[], at most 20, at most `returned_count` | ids only |
| `latency_ms` | int ≥ 0 | |
| `outcome` | `ok` \| `denied` \| `rate_limited` \| `unavailable` \| `invalid` | check |

Indexes: `created_at`, `(agent_id, created_at)`, `(user_id, created_at)`. The table has no column
for query text, chunk text or vectors.

The trigger `trg_knowledge_retrieval_events_guard` (function `kms_retrieval_events_guard()`) runs
BEFORE UPDATE OR DELETE:
- **UPDATE** is refused, with one exception: the `users` foreign key may clear `user_id` when that
  user is deleted, provided no other column changes.
- **DELETE** is refused unless the transaction has set `dsh.retrieval_events_purge = 'on'` and
  `dsh.retrieval_events_retention_days ≥ 30`, and the row is older than that period on the
  database clock. If the flag is set but a row is still inside its period, the database raises
  "still within its retention period".

`downgrade()` refuses while either table has rows ("agent authorization data exists … Nothing was
changed."). Only empty tables are dropped.

## 3. Administration API

Prefix `/api/v1/knowledge/agents`. `{agent_key}` is the registry key (`owner`, `learning`,
`coaching`, `platform`, `sales`). `{role_id}` is a role id; a role name is accepted too.

| Method and path | `agents.manage` | `knowledge.approve` | Success | Audit action |
|---|---|---|---|---|
| `GET /` | ✓ | | 200 | – |
| `GET /{agent_key}` | ✓ | | 200 | – |
| `POST /{agent_key}/activate` | ✓ | ✓ | 200; 409 if prerequisites unmet | `agent.activated`; `agent.activation_refused` |
| `POST /{agent_key}/deactivate` | ✓ | | 200 | `agent.deactivated` |
| `PUT /{agent_key}/sensitivity-ceiling` | ✓ | when raising | 200 | `agent.sensitivity_updated` |
| `GET /{agent_key}/access-rules` | ✓ | | 200 | – |
| `PUT /{agent_key}/access-rules` | ✓ | for metadata / retrieve / full | 201 created, 200 replaced | `agent_access.created` / `agent_access.updated` |
| `DELETE /{agent_key}/access-rules/{rule_id}` | ✓ | | 204 | `agent_access.deleted` |
| `GET /{agent_key}/roles` | ✓ | | 200 | – |
| `PUT /{agent_key}/roles/{role_id}` | ✓ | ✓ | 201 created, 200 already mapped | `agent_role.granted` |
| `DELETE /{agent_key}/roles/{role_id}` | ✓ | | 204 | `agent_role.revoked` |

Behaviour:
- `agents.manage` is checked by the route dependency. `knowledge.approve` is checked in
  `app.modules.knowledge.agents` (and again in `knowledge.service.set_agent_access` and
  `set_agent_active`) **before anything is written**. A refused request changes nothing and writes
  no audit row. It is logged as `agent_admin.denied`, with ids only, as Stage 2 logs every 403.
- Request bodies forbid unknown fields. Every change accepts an optional `reason` (at most 500
  characters), which is recorded in the audit row.
- Activate, deactivate, ceiling and role grant are idempotent: repeating the current state writes
  nothing and returns 200.
- `PUT access-rules` takes exactly one existing `source_id` or `document_id` and replaces that
  target's rule. `expires_at` must be timezone-aware and in the future. Validation errors return 422.
- Removing a rule falls back to the next rule in precedence, or to default deny.
- A refused activation returns 409 `activation_prerequisites_not_met`. `details` lists each unmet
  prerequisite. The refusal is audited in its own transaction after the refused one has been rolled back.
- Responses describe configuration only: no document text, no chunk content, no secrets.
- Each audit row (`knowledge_audit_logs`) records the actor, the agent (entity `agent`) or rule
  (entity `agent_access`), the old and new values, the reason, the request id, the IP address and
  the user agent.

## 4. Activation prerequisites (D3)

`activation_problems` returns, in this order:

| Code | Met when |
|---|---|
| `no_role_mapping` | at least one role is mapped to the agent |
| `no_access_rule` | at least one unexpired source or document rule exists whose target is usable (source not rejected or archived; document not archived, and its source usable) |
| `no_content_rule` | at least one such rule grants `retrieve` or `full` (`metadata` gives nothing to retrieve) |
| `invalid_sensitivity` | the ceiling is a known sensitivity level |

`GET /{agent_key}` returns `activation_prerequisites_met` and `activation_problems` for an inactive
agent. Prerequisites are checked only at activation. Later changes (a rule expiring, a mapping being
removed) do not deactivate the agent; they reduce what it serves, down to nothing.

## 5. Agent use and content access

`authorize_agent_use(session, user, agent_key)` is the check Stage 3.8.3 calls first. It raises the
same 403 for every failure, so a caller learns nothing about agents they cannot use. It requires:

1. the user holds `knowledge.read` (D2);
2. the agent exists and is active;
3. one of the user's roles is mapped to the agent. There is no exception for `super_admin` (D7).

Content is then decided per chunk in PostgreSQL by `app.modules.knowledge.access` (unchanged in
Part B):
- default deny;
- a document rule overrides a source rule;
- expired rules authorise nothing;
- restricted content needs a document-level rule;
- the effective sensitivity of a chunk never exceeds the agent's ceiling;
- only chunks of the version's verified indexing run are served.

Qdrant payload filters are an optimisation, not an authorisation boundary.

## 6. Retrieval audit (D5, D6)

**Hashing.** `QueryHasher` computes `HMAC-SHA256(key, NFC(query))` and stores it as 64 hex
characters, with the key id and the character count. Identical queries under one key share a
digest, so repeated queries can be grouped without being readable.

**Settings.** All come from the environment and have empty placeholders in `.env.example`:

| Setting | Default | Notes |
|---|---|---|
| `RETRIEVAL_AUDIT_HMAC_KEY` | none | at least 32 characters, `SecretStr` |
| `RETRIEVAL_AUDIT_HMAC_KEY_ID` | `k1` | `^[a-z0-9][a-z0-9_-]{0,31}$` |
| `RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS` | none | `"id:key,id:key"`, `SecretStr` |
| `RETRIEVAL_AUDIT_REQUIRED` | `true` | |
| `RETRIEVAL_AUDIT_RETENTION_DAYS` | `90` | 30–3650 |

**Rotation.** To rotate, set a new key and key id, and move the old pair into
`RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS`. `QueryHasher.matches(query, key_id, hmac)` still checks rows
made under a previous key. The active id may not also be listed as a previous key.

**Fail closed.** When the audit is required and no key is set, `record_retrieval_event` raises
`AuditKeyMissingError` (503 `retrieval_audit_unavailable`), so retrieval cannot run unaudited. The
application still starts; only retrieval refuses.

**Secrecy.** Keys are `SecretStr`, hidden from `repr`, never returned, and never logged.
Configuration errors name the setting, never its value: Settings now sets
`hide_input_in_errors=True`, which also stops other rejected settings (for example a database URL)
from being echoed.

**Writing events.** `record_retrieval_event` is the only writer. It stores at most the first 20
returned chunk ids, and the full count in `returned_count`.

**Retention purge.** Run the operator script:

```
python -m scripts.purge_retrieval_events            # dry run: counts expired rows
python -m scripts.purge_retrieval_events --delete   # deletes them
```

The script prints the database host and name only. In one transaction it computes the cutoff from
the database clock (retention minus one minute of margin), sets the two transaction-local settings,
deletes in batches of 5000, and switches the flag off. It records the purge in the Stage 2
`audit_logs` table as `knowledge.retrieval_events_purged`, with the count, the period and the
cutoff. No API route updates or deletes retrieval events. The trigger refuses any row inside its
retention period even if the application code were wrong.

## 7. Service-layer tightening

- `knowledge.service.set_agent_access` now requires `knowledge.approve` for any level other than
  `deny`. Its audit action is `agent_access.created` or `agent_access.updated` (previously
  `agent_access.set`), and `old_values` now include the reason and the expiry.
- `knowledge.service.set_agent_active(..., True)` now requires `knowledge.approve`, locks the agent,
  and raises `ActivationRefusedError` if any prerequisite is unmet.

No other application code calls these functions.

## 8. Rollout

1. Done: migration 0009, the service, the API and the tests, on the local `*_test` database only.
2. Pending: the owner approves applying 0009 to the Neon development database, and sets
   `RETRIEVAL_AUDIT_HMAC_KEY` in the deployment environment.
3. Pending: the owner makes each decision through the API, per agent: which roles, which sources or
   documents at which level, which ceiling, and when to activate.
4. Stage 3.8.3: the retrieval endpoints call `authorize_agent_use`, `authorize_chunk_ids` and
   `record_retrieval_event` for every request, including denied and failed ones.
