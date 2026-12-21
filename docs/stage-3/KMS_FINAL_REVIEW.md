# Stage 3.1 – KMS Final Independent Review

Date: 2026-12-21 · Branch `stage-2-authentication` (HEAD `c02714e`, Stage 3.1 uncommitted)
Scope: review only. No features added, no Neon access, nothing committed, pushed or merged.
Update (same day): finding **M1 has been fixed and re-verified**. See "M1 resolution" below.

## How this review was done

Everything below was **executed during this review** against the local Docker PostgreSQL
(`127.0.0.1:5433`). Nothing was run against Neon.

| Check | Method |
|---|---|
| Models vs. migrations | Built the schema from the SQLAlchemy models (`create_all`) in a throwaway local database. Diffed its catalog against the migrated `*_test` database: every column (type, nullability, server default, generated expression), every constraint definition, every index definition (including partial predicates). The throwaway database was dropped afterwards. |
| Relationships | Listed all FKs and their `ON DELETE` actions from `pg_constraint`. |
| Edge cases not covered by the test suite | Temporary probe tests: fail-closed inputs, direct-SQL bypass attempts, audit tampering, self-approval, seed conflict. Run inside rolled-back savepoints, then the probe files were deleted. |
| Stage 2 unchanged | `git diff HEAD` on Stage 2 migrations, tests, models, auth, audit, API, core. |
| Secrets | Pattern scan of all 24 changed or new files; `.env` ignore check. |
| Tests | Stage 2 tests alone, Stage 3.1 tests alone, then the full suite, all with `REQUIRE_SERVICES=1` (so nothing could be skipped). |
| Migrations | `0004 → 0002 → head` round trip, then `stamp 0003` + re-upgrade, then `alembic check`, on the local main database. |

## Summary

| Classification | Count |
|---|---|
| Critical | 0 |
| High | 0 |
| Medium | 0 open (1 found, **fixed**: M1) |
| Low | 6 |
| Passed | 20 of 20 review areas |
| Requires owner decision | 7 |

---

## Medium

No open Medium findings. M1 below is kept as the original record.

### M1 (RESOLVED). Append-only exception lets a database user blank the actor on audit and approval rows

* **What.** `kms_append_only` allows one kind of UPDATE so that the FK `ON DELETE SET NULL` can run
  when a user is deleted: an UPDATE whose only change is `actor_id → NULL`. The trigger does not
  check that the user is actually gone.
* **Probe result.** `UPDATE knowledge_audit_logs SET actor_id = NULL` on a row whose user still exists
  was **allowed**, and the row was anonymised. UPDATE of `action` and DELETE were correctly **blocked**.
  The same applies to `knowledge_approvals`.
* **Impact.** Exploiting it needs direct SQL write access with the application's own database role (for
  example a future SQL-injection bug or a misused admin session). The action, entity and values stay
  intact; only *who did it* can be erased. The design and security docs currently state the exception
  more narrowly than it is.
* **Recommended fix** (small, no architecture change): in `kms_append_only`, additionally require
  `NOT EXISTS (SELECT 1 FROM users WHERE id = (to_jsonb(OLD) ->> actor_column)::uuid)`.
  * Re-run `test_deleting_a_user_keeps_history_with_null_actor` to confirm the legitimate FK path still
    works. Add a test asserting that blanking the actor of an existing user is refused.
  * `0003` has not been applied to any shared database yet, so it can still be edited in place. After
    the Neon migration it would need a new revision.

### M1 resolution

**Change.** One condition added to the trigger function `kms_append_only` in
`alembic/versions/2026_12_21_1524-0003_kms_schema_create_knowledge_management_tables.py`,
plus comment and docstring updates. Edited in place: `0003` had never been applied outside local
Docker. No new migration was created.

```diff
         IF TG_OP = 'UPDATE' AND actor_column IS NOT NULL
            AND (to_jsonb(NEW) ->> actor_column) IS NULL
-           AND (to_jsonb(NEW) - actor_column) = (to_jsonb(OLD) - actor_column) THEN
+           AND (to_jsonb(NEW) - actor_column) = (to_jsonb(OLD) - actor_column)
+           AND NOT EXISTS (SELECT 1 FROM users WHERE id = (to_jsonb(OLD) ->> actor_column)::uuid) THEN
             RETURN NEW;
         END IF;
```

**Why it is safe.**
* PostgreSQL's FK action `ON DELETE SET NULL` issues its `UPDATE … SET actor_id = NULL` after the
  user row is deleted, so the referenced user is gone at that moment and the exception still applies.
  User deletion and audit retention keep working.
* Any other blanking (the user still exists), any change of the actor to another user, and any
  update that changes another column remain refused. DELETE remains refused unconditionally.
* Stage 2 tables, migrations and authentication code are untouched. The trigger only *reads* `users`.
* Applies to `knowledge_approvals` (reviewer/actor) and `knowledge_audit_logs`. `ingestion_job_events`
  has no actor column and was always fully append-only.

**Tests added** (`tests/integration/test_knowledge_db.py`):

| Test | Proves |
|---|---|
| `test_actor_of_an_existing_user_cannot_be_blanked` | Normal approval and audit creation records the actor (2 approval rows, 3 audit rows). A direct `UPDATE … actor_id = NULL`, a change to another existing user, and blanking combined with a comment change are all **refused** on both tables. Rows unchanged afterwards. |
| `test_deleting_a_user_only_clears_that_users_history` | Deleting user A sets A's actor references to NULL while keeping every row (2 approvals, 3 audits). User B's rows are unchanged. A's cleared rows are still append-only (UPDATE and DELETE refused). B's rows still cannot be blanked. |

Existing tests that also cover this: `test_history_tables_are_append_only` (UPDATE and DELETE refused on
approvals, audit logs and job events) and `test_deleting_a_user_keeps_history_with_null_actor`.

**Verification (all executed, local Docker only):**

| Step | Result |
|---|---|
| New tests run against the **old** trigger (before rebuilding the database) | Both **failed** ("DID NOT RAISE"): the tests detect M1 |
| Local test and main databases rebuilt (downgrade to `0002`, upgrade to head) | Fixed function installed (checked in `pg_proc`) |
| Targeted tests (2 new + 2 existing history tests) | 4 passed |
| Stage 2 tests alone | **127 passed** |
| Stage 3.1 tests alone | **82 passed** (80 previous + 2 new) |
| Full suite (`REQUIRE_SERVICES=1`) | **209 passed**, 0 skipped |
| `ruff check` / `ruff format --check` | clean |
| Round trip `head → 0002 → head` on local main DB | clean |
| `alembic check` | No new upgrade operations detected |
| Model vs. migration catalog diff | 176/176 columns, 242/242 constraints, 56/56 indexes identical; 13 tables; 5 triggers |
| Offline SQL (`upgrade 0002_seed_roles_permissions:head --sql`) | Renders and contains the new condition |
| Stage 2 files (`git diff HEAD`) | Unchanged |

**Final result: M1 fixed.** Audit and approval history can no longer be anonymised by a direct
UPDATE while the user exists. Legitimate user deletion still keeps the history with a NULL actor.

Also normalised during this change: line endings of 11 working files that earlier scripted edits had
written as CRLF, restored to LF like the rest of the working tree. Content unchanged.

## Low

| # | Finding | Evidence | Recommendation |
|---|---|---|---|
| L1 | The database guarantees `approval_status = 'approved'` before ingestion or activation, but not that a matching `knowledge_approvals` row exists. Direct SQL can set `approval_status='approved', approved_at=now()` without history. | Probe: allowed. The service path always writes history (tested). | Accept for now. A later hardening could check that a matching approval row exists, in a trigger. |
| L2 | Status *order* is a service rule, not a database rule. Direct SQL can move an approved version straight to `active` without passing through `indexed`. Approval itself cannot be skipped. | Probe: pending → approved/indexed/active **blocked**; approved → active allowed. | Accept; documented in the design doc. |
| L3 | `TRUNCATE` bypasses the append-only triggers. | By design: only the local test reset uses it. | In production, do not grant `TRUNCATE` on KMS tables to the application role. |
| L4 | `0004` uses `ON CONFLICT (slug)` only. A pre-existing source with the same `base_url` under another slug (or an agent with the same `registry_key` under another code) makes the seed **fail** instead of skipping. | Probe: unique violation on `uq_knowledge_sources_base_url`. | Cannot happen on the first run (the tables are created empty by `0003`). It is relevant only if the seed is re-run after manual edits. Accept; mention it in the migration guide. |
| L5 | `set_pipeline_status` and the ingestion job functions accept `actor=None` (trusted worker). Any in-process caller can use it. | Code review. | When endpoints are added, never route user requests to these functions with `actor=None`. |
| L6 | Inheritance is source → document only. Rules on a parent document are not inherited by child documents. An **expired** document-level `deny` falls back to the source rule. | Code review of `decide()` and `retrievable_chunks()`. | Behaviour is consistent and tested. Confirm it is the intended semantics (owner decision D7). |

## Passed

| # | Area | Evidence (executed) |
|---|---|---|
| 1 | 13 KMS tables and relationships | 13 tables present. 35 FKs, all with explicit `ON DELETE`: knowledge structure RESTRICT; access rules and taxonomy links CASCADE; all 16 FKs to `users` SET NULL (no KMS history can cascade-delete with a user). Also present: 73 CHECKs, 11 unique constraints, 8 partial unique indexes, 13 PKs. |
| 2 | Models vs. migrations | Catalog diff: **176/176 columns, 242/242 constraints, 56/56 indexes identical**, with no item only in the models or only in the migration. Triggers exist only in the migration, as intended. |
| 3 | Migrations 0003 / 0004 | `0003` is additive: 13 tables, 3 functions, 5 triggers. The offline SQL rendered during implementation had no DROP/DELETE/TRUNCATE and no ALTER of Stage 2 tables. `0004` seeds `knowledge.approve` (owner, super_admin), 5 inactive agents and 10 `pending_review` sources. Role-permission count is 29 → 31. |
| 4 | Stage 2 unchanged | `git diff HEAD` is empty for `0001`, `0002`, all Stage 2 tests, models, auth, audit, API and core. Tracked edits are limited to `registry.py` (2 imports), `permissions.py` (new `KNOWLEDGE_APPROVE` code, owner seed mapping), README and the RBAC doc. |
| 5 | Constraints and triggers | 21 database tests pass. 5 triggers verified in the catalog. Probes confirmed CHECK enforcement on raw SQL. |
| 6 | Version immutability | Tests: updating `content_hash` or `storage_key` and deleting a version are **refused**; workflow columns can change. Unique `(document_id, version_number)` and `(document_id, content_hash)`. |
| 7 | Approval and activation | Raw-SQL probes: pending → approved/indexed/active **blocked** by `ck_…_approved_before_ingest`; chunk insert for an unapproved version **blocked** by trigger. Tests: approval needs `knowledge.approve`; activation needs `knowledge.approve` plus an indexed, approved version; reject and changes-requested need a reason; full history kept. |
| 8 | One active version per document | Partial unique index `uq_knowledge_document_versions_one_active`. Test: a second active version is refused; activation supersedes the previous one. |
| 9 | Episode deduplication | Test: duplicate `reference_url`, duplicate `(source_id, external_id)`, a second canonical reference and a canonical reference without a document are all refused. The same episode cannot be registered twice for the show. One episode can have many platform references. |
| 10 | Source rules and document overrides | Tests and unit tests: document overrides source in both directions; metadata level gives no content; `restricted` needs a document rule and the ceiling; expired rules are ignored; inactive agent → deny; SQL and Python resolution agree for every level. |
| 11 | `authorize_chunk_ids` fails closed | Probes: unknown agent → 0 chunks; empty list → 0; random ids → 0; unknown document → `not_found` (deny); malformed id → raises (`DataError`), nothing returned; duplicate ids return no extra access. Default with no rule → deny (test). |
| 12 | Old and superseded versions not retrievable | Test: after activating v2, v1's chunks are no longer returned and v2's are. Approved-but-not-active draft chunks are never returned. Retrieval requires the chunk's version to be the document's `current_version_id` **and** `active`. |
| 13 | Archived and rejected content not retrievable | Tests: archived document → `document_not_active`, no chunks. A rejected version cannot be resubmitted, ingested or activated. A paused or `pending_review` source → no chunks. |
| 14 | Audit logs cannot be modified or deleted | Probes: UPDATE of `action` and DELETE **blocked**; same for approvals and job events (test). After the M1 fix, blanking an existing user's actor is also **blocked** (2 new tests). |
| 15 | Seed idempotence | Local main database: counts `10 sources / 5 agents / 11 permissions / 31 role_permissions` identical after the round trip and after `stamp 0003` + re-upgrade. Test: an owner-edited agent name is not overwritten. (See L4 for the one non-idempotent edge.) |
| 16 | No credentials committed | `.env` is ignored by Git and not tracked. The secret-pattern scan of all 24 changed or new files found nothing. Seed data contains only public URLs (Audible tracking query removed). |
| 17 | Stage 2 tests unchanged and passing | No tracked test file changed. **127 passed** when run without the Stage 3.1 test files. |
| 18 | Stage 3.1 tests pass | **80 passed** at review time (21 database, 24 workflow, 5 migration, 30 unit); **82 passed** after the M1 fix (+2 database tests). Full suite **207**, then **209 passed** after the fix, none skipped. `ruff check` and `ruff format --check` clean. |
| 19 | Downgrade and upgrade again | `0004 → 0002`: 0 KMS tables, 0 `kms_*` functions, 10 permissions. Then `→ head` restored everything. The migration test also confirmed that Stage 2 user rows survive the downgrade. The seed downgrade refuses while owner-configured access rules exist (test). |
| 20 | `alembic check` | "No new upgrade operations detected" after the round trip. |

## Requires owner decision

| # | Decision | Current state | Reviewer recommendation |
|---|---|---|---|
| D1 | Agent access matrix | **Default deny holds.** 0 access rules; all 5 agents inactive with a `public` ceiling; all sources `pending_review` (so nothing would be retrievable even with rules). Proposal in `KMS_SECURITY_AND_ACCESS_CONTROL.md` §3. | Keep default deny until the owner approves the matrix line by line. |
| D2 | Should admin get `knowledge.approve`? | super_admin and owner only. | Keep it that way unless the owner wants to delegate. Grant it later through the roles API, which needs no code change. |
| D3 | May users approve their own submissions? | **Allowed** (probe confirmed). | If more than one approver will exist, block self-approval in `decide_approval`. That is a small service change plus a test. With a single owner approver, allowing it avoids a deadlock. |
| D4 | `admin` holds `agents.manage`, so admin can create agent access rules (which decide what agents may expose). | As seeded in Stage 2. | Decide whether access-rule changes should also need `knowledge.approve` or remain with `agents.manage`. |
| D5 | Podcast source URLs | Show URL seeded as written in the PDF (`the-lov-doc-podcast`, flagged `url_needs_verification`). Captivate, Audible and Podcast Addict have episode-level URLs (flagged `needs_show_level_url`). | Owner confirms the correct show page and supplies show-level platform URLs. Correct them with a data migration or a later admin endpoint, not by editing `0004` after it is applied. |
| D6 | Episode identifiers and the FAQ PDF | No episodes registered. Catalog numbering is inconsistent ("E17" vs. "Episode 52, Season 2"). `DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` was not registered (not in the spec's source list). | Confirm an `external_id` convention (proposed `s<season>e<episode>`) before catalog import. Confirm whether the FAQ PDF becomes a source; it can be added as an `internal` document source. |
| D7 | Inheritance semantics (L6) | Source → document only; no parent → child inheritance; expired document `deny` falls back to the source rule. | Confirm, or request parent-document inheritance in a later stage. |

---

## Recommendation

**Git commit: ready.**
* No Critical, High or open Medium findings. M1 is fixed and verified.
* Every review area was verified by execution, and Stage 2 is untouched.
* All 209 tests pass.
* Commit Stage 3.1 as its own commit, preferably on a new branch based on `stage-2-authentication`.

**Neon development migration: safe to proceed after explicit owner authorisation.**
* The migrations are additive and idempotent, and they were verified locally after the M1 fix.
* They change no Stage 2 table or row: they add one permission and two role grants.
* Prerequisites: take a Neon branch or backup first, then follow the steps in `KMS_MIGRATION_GUIDE.md`,
  including the read-only verification queries.

Do not grant any agent access or activate any agent on Neon until decisions D1–D4 are made.
