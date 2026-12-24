# Stage 3.8.6: activation readiness report (post Phase E)

**Status: ACTIVATION EXECUTED on 2026-12-24 (SUCCESS; see section 8).** Sections 1–7 record the review as it stood before activation; nothing was changed during that review.
- Verified on 2026-12-24 with read-only checks against the local benchmark database (`127.0.0.1:5433/dsh_ai_brain_benchmark`) and the local Qdrant (`127.0.0.1:6333`), at Git checkpoint `404dd01`.
- Activation needs explicit, separate authorization.
- This report builds on [STAGE_3_8_6_ACTIVATION_ASSESSMENT.md](STAGE_3_8_6_ACTIVATION_ASSESSMENT.md) and corrects its rollback section (section 6 below).

## 1. Read-only verification

Three independent checks were run:
- `phase_e_index.py --verify-only`: SUCCESS, report `phase_e_20261224-184240-1575cc`;
- a separate script, written for this review, comparing Qdrant points with PostgreSQL;
- direct SQL in `begin read only … rollback`.

A snapshot taken before the review was identical to the one taken after Phase E.

| # | Check | Result | Evidence |
|---|---|---|---|
| 1 | Both versions have verified indexing runs | **Yes** | `0a03418c…` (catalog), status `verified`, 167/167 points, 0 missing, 0 failed; `4e3cffb0…` (voice guide), status `verified`, 3/3 |
| 2 | Exactly 170 vectors indexed | **Yes** | Qdrant exact count 170; 170 embeddings in PostgreSQL |
| 3 | No missing vectors | **Yes** | 0 embedded chunks without a point; reconciliation reports 0 missing |
| 4 | No duplicate points | **Yes** | 170 distinct point IDs and 170 distinct chunk IDs in the payloads |
| 5 | Point IDs match the PostgreSQL chunks | **Yes** | Every ID equals `uuid5(namespace, space_key|chunk_id)` and the chunk's `qdrant_point_id` |
| 6 | Payload associations valid | **Yes** | Version per point matches the chunk's chunking run (167 for `77399894…`, 3 for `9019c37e…`); all 170 payloads equal payloads rebuilt from PostgreSQL; all vectors within 1e-5 |
| 7 | Both documents approved | **Yes** | Both versions have `approval_status='approved'`; 4 approval rows, unchanged since the upload |
| 8 | Activation prerequisites | **Versions: met. Sources: not yet** | Versions are `indexed` with a verified run (required by `activate_version`). Sources are `pending_review`, which blocks retrieval but not version activation |
| 9 | No implicit agent access | **Yes** | 0 access rules and 0 role mappings; all 5 agents inactive with a `public` ceiling; 0 retrieval events. The code creates no rule or mapping on activation |
| 10 | Activation reversible | **Partly** | See section 6: version activation is one-way; source and agent switches are reversible |

## 2. Lifecycle status before activation (for the state after activation, see section 8)

| Object | ID | Status | Sensitivity | Other |
|---|---|---|---|---|
| Source `podcast-episodes-catalog` | `8163c3c8-b8ff-4864-bba5-0acc20ba632f` | `pending_review` | internal | |
| Source `founder-voice-guide` | `13aa177c-c2ce-431b-ba24-c701247b001b` | `pending_review` | internal | |
| Document "Podcast Episodes Catalog" | `b8c1cb45-3220-449e-88ac-4f783b161b65` | `registered` | internal | no current version |
| Document "Founder Voice, Story & Podcast Guide" | `ffa9534a-abc6-430e-bb30-0f962e960f18` | `registered` | internal | no current version |
| Version (catalog) | `77399894-9c77-4bad-82fb-9f5ac22a0faa` | `indexed` | | approval `approved`, not activated, not superseded |
| Version (voice guide) | `9019c37e-0254-4147-8966-7c3aa3d562a1` | `indexed` | | approval `approved`, not activated, not superseded |
| Collection | `58887189-c852-48af-8490-b2b49eee8d67` | `active` | | `bench_bge-m3_1024_dbb45fbeb309`, reconciled |

Both documents and both sources are **`internal`**. Every agent's ceiling is `public`, so even an active agent with rules would be denied (sensitivity). An evaluation agent needs an `internal` ceiling; see the Phase F design.

## 3. Retrieval eligibility (code: `app/modules/knowledge/access.py`, `agent_policy.py`, `retrieval/search.py`)

A chunk is returned only if **all** of these hold, checked in PostgreSQL after Qdrant:
- the user holds `knowledge.read`, and the agent is active and mapped to one of the user's roles (there is no `super_admin` bypass);
- the source, the document and the current version are all active, and the version is approved;
- the effective sensitivity is within the agent's ceiling;
- a live (unexpired) document rule applies, or otherwise a source rule; `restricted` content needs a document rule;
- the chunk belongs to the version's verified indexing run in the searched collection, and its payload provenance matches.

Every request is audited in `knowledge_retrieval_events`, with an HMAC of the query and never the query text.

**Before activation, nothing was retrievable**, for four independent reasons: the sources are not active, the documents and versions are not active, no agent is active, and no rule exists.

## 4. Required activation API calls (executed 2026-12-24; see section 8)

All of them go through the application API, run by a user holding `knowledge.approve` (the local super-admin account has it). They are made one at a time, with no direct SQL and no automatic retries.

| # | Call | Precondition | Permission |
|---|---|---|---|
| 1 | `POST /knowledge/documents/b8c1cb45-…/versions/77399894-…/activate` | version `indexed`, verified run ✔ | `knowledge.manage` and `knowledge.approve` |
| 2 | `POST /knowledge/documents/ffa9534a-…/versions/9019c37e-…/activate` | same ✔ | same |
| 3 | `GET /knowledge/sources/8163c3c8-…` (read the ETag), then `POST …/status` with `{"status":"approved","reason":…}` and header `If-Match` | `pending_review` | `knowledge.approve`; If-Match is mandatory |
| 4 | `GET` again (new ETag), then `POST …/status` with `{"status":"active","reason":…}` and `If-Match` | `approved` | same |
| 5–6 | Steps 3–4 for source `13aa177c-…` | | |

Steps 1–2 and 3–6 do not depend on each other; retrieval needs all of them.

**Activation script (prepared 2026-12-24, after the project manager tried to run it, which counts as authorization to prepare it):**
- `%LOCALAPPDATA%\dsh-benchmark\phase_activate.py` (SHA-256 `0e01b304d438093f`, 30,743 B), with `phase_activate_tests.py` (`e08e84242b29d920`, 26,008 B): **102/102 passed**, ruff clean.
- It loads `phase_e_index.py` only with its verified hash (`c9d2e0e3ffcfc353`).
- **Preflight:** the exact start state above, plus the full Phase E index verification.
- **Snapshots:** full-row hashes with only the lifecycle columns excluded; a full hash of the 8 out-of-scope sources; audit action counts; and a fingerprint of every Qdrant point (ID, payload, vector).
- **Sequence:** the 6 calls in order. A fresh ETag is read before every source change, and the script stops at the first failure.
- **After the run:** exactly +8 knowledge audit rows (2, 2 and 4 by action), and every other row and the fingerprint unchanged.
- **After a failure:** the script records what changed, but does not judge it. The preflight then refuses to start, so a partial state is reviewed by hand.
- **Real read-only checks:** `--preflight-only` gave PREFLIGHT_OK (`phase_activate_20261224-185436-ed10b1`). `--verify-only` gave FAILED, as expected before activation (`phase_activate_20261224-185440-437a54`). Snapshots before and after showed no change.

## 5. Expected database changes and audit records

| Table | Change |
|---|---|
| `knowledge_document_versions` | 2 rows: `indexed → active`, `activated_at` set |
| `knowledge_documents` | 2 rows: `registered → active`, `current_version_id` set, `updated_by_id` set |
| `knowledge_sources` | 2 rows: `pending_review → approved → active`, `updated_by_id` set |
| `knowledge_audit_logs` | +8: `version.active` ×2, `document.activated` ×2, `source.status_changed` ×4 |
| `audit_logs`, `refresh_tokens`, `users.last_login_at` | the operator's login and logout |
| **Unchanged** | approvals, agents, agent roles and access rules, roles and permissions, chunks, runs, embeddings, indexing runs, the collection, Qdrant (170 points) |

## 6. Rollback procedure (corrected)

The state machine in `app/modules/knowledge/constants.py` decides what can be undone.

| Switch | Reversible? | How |
|---|---|---|
| Source `active` | **Yes** | `active → paused` (and back with `paused → active`), with `knowledge.approve` and If-Match. A paused source makes all of its documents unretrievable at once. **This is the recommended off-switch** |
| Agent | **Yes** | `POST /knowledge/agents/{key}/deactivate` (`agents.manage`); deleting access rules or role mappings also removes access |
| Version `active` | **No** | `active → superseded` happens only when another version is activated; `active → archived` is final. There is no endpoint that deactivates a version |
| Document `active` | **No** | Archiving (`knowledge.manage`) is final; there is no restore endpoint |

**Consequence:** after version activation, the documents can only be taken out of retrieval reversibly by pausing their sources or by controlling agent access. Archiving is permanent and should not be used as a rollback in the benchmark. The earlier assessment's statement that "a version is replaced only by activating another version" is correct, but it does not make clear that there is no undo.

## 7. Risks and dependencies

1. **Version activation is irreversible.** This is low risk in the isolated benchmark database (it does not touch Neon or production), but it needs a conscious decision.
2. **Source approval is an approval-related decision.** Moving a source to `approved` and `active` records that the source was reviewed. In the benchmark this is a technical validation by the project manager, not an owner approval. That should be stated in the `reason` text and in the report, and must not be carried over to Neon or production.
3. **Sensitivity:** the content is `internal`. The evaluation agent needs an `internal` ceiling, which takes `knowledge.approve` and is audited. It must not get `confidential` or `restricted`.
4. **Activation alone grants nothing.** Retrieval tests also need the Phase F agent, its role mapping, its rules and an evaluator user.
5. **Runtime dependencies for retrieval:** the API, the `query-embedder` launcher target (BGE-M3, local model, downloads off) and Qdrant. The launcher provides the audit HMAC key and the query-embedding token.
6. **Other sources:** the benchmark database contains 10 sources, all `pending_review`. Only the 2 listed here are in scope.

## 8. Execution record (2026-12-24, run by the project manager in their own terminal)

| Run | Time (local) | Result | Note |
|---|---|---|---|
| `phase_activate_20261224-185522-5a3609` (`--preflight-only`) | 18:55:22 | PREFLIGHT_OK | |
| `phase_activate_20261224-185525-361828` | 18:55:25 | **FAILED at login (401)** | Wrong password. Stopped before any activation call. Only changes: 1 failed-login record and its audit entry; nothing else changed (checked by snapshot) |
| `phase_activate_20261224-185551-064e7d` (`--verify-only`) | 18:55:51 | FAILED, as expected | nothing was active |
| `phase_activate_20261224-185701-3871a3` | 18:57:01–18:57:29 | **SUCCESS** (exit 0) | the 6 calls, in order |
| `phase_activate_20261224-185729-0054eb` (`--verify-only`) | 18:57:29 | SUCCESS | end state and 170-point index verified |

**Steps of the successful run:**
1. Catalog version activated.
2. Voice guide version activated.
3. `podcast-episodes-catalog`: `pending_review → approved`, then `approved → active`.
4. `founder-voice-guide`: `pending_review → approved`, then `approved → active`.

Each source change used a fresh ETag. Logout returned 204; the one process started was stopped, and no launcher process was left.

**Script snapshot comparison (all changes allowed):**

| Item | Before → after |
|---|---|
| `audit:version.active` | 0 → 2 |
| `audit:document.activated` | 0 → 2 |
| `audit:source.status_changed` | 0 → 4 |
| `knowledge_audit_logs` | 34 → 42 |
| `audit_logs` | 19 → 21 (login and logout) |
| `refresh_tokens` | 7 → 8 |
| `login_attempts` | 2 → 1 (a successful login clears that email's failed attempts: `app/modules/authentication/rate_limit.py:70`) |
| lifecycle checksums of versions, documents and sources | changed |

Every other row hash, including the 8 out-of-scope sources, and the fingerprint of all Qdrant points (ID, payload, vector) are unchanged.

**Independent read-only check afterwards (direct SQL and Qdrant, outside the script):**
- **Versions:** both `active`, approval `approved`, `activated_at` set, not superseded.
- **Documents:** both `active`, `current_version_id` pointing to their own version.
- **Sources:** the 2 benchmark sources `active`; the other 8 still `pending_review`.
- **Audit:** exactly 8 new knowledge audit rows (`version.active` ×2, `document.activated` ×2, `source.status_changed` ×4), all at 18:57:27 with an actor recorded. All 4 source changes carry the reason "… technical validation by the project manager, not an owner approval …".
- **Unchanged:**
  - 5 agents inactive, 0 access rules, 0 role mappings;
  - 4 approval rows (the latest still from the upload);
  - 2 verified indexing runs (170 points), and 170 chunks indexed with 1 section chunk pending;
  - Qdrant exact count 170;
  - 0 retrieval events.
- No benchmark process left running, and no email address in the reports.

**State after activation:** the content side of retrieval is ready (source, document and version active and approved). **Nothing is retrievable yet**, because no agent is active and no agent has an access rule or role mapping. That is Phase F ([STAGE_3_8_6_PHASE_F_EVALUATION_AGENT_DESIGN.md](STAGE_3_8_6_PHASE_F_EVALUATION_AGENT_DESIGN.md)), which needs separate authorization.

**Off-switch:** pause the 2 sources (`active → paused`, `knowledge.approve` and If-Match). The version activation itself cannot be undone (section 6).
