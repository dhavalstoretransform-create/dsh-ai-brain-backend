# Stage 3.8.6 – Owner Approval and Local Ingestion: Execution Checklist

Status: **prepared, not executed.** Nothing in this document has been run. No database rows, Qdrant
collections, files, users, agents, role mappings or access rules have been created or changed.

This checklist covers the first real ingestion into the local benchmark database. It builds on
`docs/STAGE_3_8_6_BENCHMARK_ENVIRONMENT_READINESS.md` and `docs/STAGE_3_8_6_LOCAL_KNOWLEDGE_TRANSFER_PLAN.md`.

Fixed scope:

- Target: the local PostgreSQL database `dsh_ai_brain_benchmark` (container `dsh-ai-brain-postgres-1`,
  `127.0.0.1:5433`, Alembic head `0009`). Its Qdrant collections use the prefix `bench`, and its files are stored
  under `storage/benchmark`.
- Content: only the two owner PDFs, mapped to the two sources that are already seeded.
- Never Neon, never production. Never activate or modify the five seeded agents.

---

## 1. Owner decision checklist (D1–D5)

Each decision must be answered **in writing by the owner** before the step that depends on it.
No step in section 9 runs until its decision is recorded with evidence in the register (1.1).
The owner-facing request is `docs/STAGE_3_8_6_OWNER_DECISION_REQUEST.md`.

**Current status (2026-12-24): all five decisions are PENDING.** No written owner evidence exists. The shared doc
"Stage 3.8.6 owner decisions D1–D5" (rev 9) has an empty decision table.

| # | Decision | Options | Blocks | Status |
|---|---|---|---|---|
| D1 | Approve uploading `DSH_OWNER_VOICE_GUIDE.pdf` as a version of source `founder-voice-guide`, at sensitivity `internal`. | Approve / Reject | Steps E1–E7 for this file | **PENDING** |
| D2 | Approve uploading `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` as a version of source `podcast-episodes-catalog`, at sensitivity `internal`, **with the `pdf_active_content:JS` warning reviewed** (see 3.4). The warning is never suppressed or removed. | Approve (warning reviewed) / Approve after re-export / Reject | Steps E1–E7 for this file | **PENDING** |
| D3 | Approve the two sources moving `pending_review` → `approved` → `active` **in the benchmark database only**, so that they become retrievable. Separate from D1 and D2. | Approve / Reject | Step E8 | **PENDING** |
| D4 | Choose how the evaluation agent is set up (section 5): A dedicated local evaluation agent (minimal direct insert) / B reuse a seeded agent / C build an agent-registration workflow first. | A / B / C | Section 5 steps | **PENDING** |
| D5 | Decide how the 90-question report is used (section 6): as owner-reviewed **draft questions only**, or not at all. Its generic expected-answer templates are never treated as gold answers. | Draft questions only / Do not use | Dataset drafting | **PENDING** |

RECOMMENDATION ONLY (not a decision): the technical preparation recommends D4 = A (section 5.2). The summary in
`docs/STAGE_3_8_6_OWNER_DECISIONS_D1_D5.md` also lists recommendations for D1–D5. None of these is an owner
approval, and none may be recorded as one.

### 1.1 Evidence register

A decision moves from PENDING only when every field below is filled from acceptable written evidence. A verifier
then checks it against the source and sets the verification status. Fields stay empty until then.

| Field | D1 | D2 | D3 | D4 | D5 |
|---|---|---|---|---|---|
| Decision ID | D1 | D2 | D3 | D4 | D5 |
| Owner name | — | — | — | — | — |
| Decision | PENDING | PENDING | PENDING | PENDING | PENDING |
| Decision date | — | — | — | — | — |
| Evidence type (email / message / shared document) | — | — | — | — | — |
| Evidence location or reference | — | — | — | — | — |
| Exact quotation or concise factual summary | — | — | — | — | — |
| Recorded by | — | — | — | — | — |
| Recording date | — | — | — | — | — |
| Verification status | Not verified: no evidence | Not verified: no evidence | Not verified: no evidence | Not verified: no evidence | Not verified: no evidence |

Acceptable evidence:

- an email from the owner;
- a written message from the owner;
- the owner's comment, or the owner's completed decision table, in the shared doc.

Not acceptable:

- assistant recommendations;
- developer assumptions;
- existing implementation choices;
- silence or lack of objection;
- verbal discussions without written confirmation.

If evidence is missing, the decision stays PENDING. Never invent an evidence reference or quotation. Keep private
evidence (email text, for example) out of Git: record a reference and a short factual summary here instead.

### 1.2 Decision dependencies

Each decision unlocks only the activities in its own row. **No decision implies another.** For example, D1
approval does not imply D3 approval, and D3 approval does not approve any document for upload. Administrator
actions, such as clicking approve in the API, carry out an owner decision. They are never a decision in
themselves.

| Decision | Outcome | Unlocks | Does not unlock |
|---|---|---|---|
| D1 | Approve | E1–E7 for `DSH_OWNER_VOICE_GUIDE.pdf` only | Making it retrievable (E8 needs D3); any agent work (D4); the catalog (D2) |
| D1 | Reject | Nothing; the voice guide is not uploaded | — |
| D2 | Approve (warning reviewed) | E1–E7 for the catalog, with the `pdf_active_content:JS` warning kept on record | E8 (D3); D4; the voice guide (D1) |
| D2 | Approve after re-export | Nothing until the owner supplies the re-exported file. It is then hashed and inspected again. Any warning goes back to the owner before E1. | Upload of the current file |
| D2 | Reject | Nothing; the catalog is not uploaded | — |
| D3 | Approve | E8 (sources `approved` → `active`, version activation), **only** for a source whose document was approved under D1 or D2 and has reached `indexed` | Upload of any document; any agent work |
| D3 | Reject | Nothing; documents may be stored and indexed but are never retrievable | — |
| D4 | A | A1 and A2 (section 5.3–5.5): one new inactive agent and one role, then audited configuration. Access rules may name only sources unlocked by D1/D2 and D3. | Changing any of the five seeded agents |
| D4 | B | Planning for a seeded-agent change only. It conflicts with the standing rule that the five seeded agents stay unchanged and inactive, so that conflict must be resolved in writing first. | — |
| D4 | C | A separate development task (new endpoints, tests, review). No A1/A2. | — |
| D5 | Draft questions only | D-1 drafting into git-ignored `*.private.json` files, each item `candidate`. Chunk-candidate generation also needs D3 and D4 (and Q1). Owner labelling is still required before any benchmark run. | Treating the report's templates as gold answers; any benchmark result |
| D5 | Do not use | Nothing from the report; the dataset is built from other owner-approved material | — |

Combined gates: V1 (smoke query) needs D3 and D4 together (plus Q1). Steps that need no owner decision (P2–P5,
W1, W2, Q1 start-up, V2, X) are administrator steps only. P4 (local super_admin) is already done.

Recording an owner decision:

- The benchmark database has no account for the real owner. Approvals in the database are therefore performed
  by the local operator account (the super_admin created in step P4).
- Every `comment` and `reason` field must cite the written decision, for example
  `"Owner decision D1, 2026-12-XX"`. The audit log then links each database action to the owner's decision.
- The application does **not** enforce separation of duties. No code check stops the uploader from approving their
  own version, so the written owner decision is the only control here.

---

## 2. PDF and source mapping

Source of the files: `D:\Dr. Sarah\Bot Document\Knowledge Base Files\Owner\`. The files were inspected read-only.
SHA-256 values are shortened here, and the full hash must be recomputed at upload time (step E2).

| Slug | Filename | Source description (seeded) | Size | Pages | Sensitivity | Owner confirmation |
|---|---|---|---|---|---|---|
| `founder-voice-guide` | `DSH_OWNER_VOICE_GUIDE.pdf` | "Founder Voice, Story & Podcast Guide (PDF)": owner-supplied guide covering bio, credentials, journey, philosophy, team and podcast. Seed metadata `original_filename` = this file. | 6,813 B | 2 | `internal` (source and document) | ☐ D1 |
| `podcast-episodes-catalog` | `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` | "Podcast Episodes Catalog (PDF)": owner-supplied archive of 125 published episodes with show notes. Seed metadata `original_filename` = this file, `episodes: 125`. | 235,224 B | 78 | `internal` (source and document) | ☐ D2 |
| *(none)* | `DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` | **No seeded source.** It is **not** part of the founder voice guide: the voice-guide seed names a different file. | 5,940 B | 2 | n/a | **Out of scope.** Do not upload it. Using it would need a new source, its own owner decision and a separate plan. |

File facts, from a read-only inspection:

| File | SHA-256 prefix | Encrypted | Text layer | Inspector result |
|---|---|---|---|---|
| Voice guide | `647b0e1c503bc8d3` | No | Yes (~6.1 k characters) | Accepted, no warnings |
| Podcast catalog | `2bdeef0412028820` | No | Yes (~307 k characters) | Accepted, warning `pdf_active_content:JS` |

Both files have a malformed cross-reference table, which pypdf repairs because it runs with `strict=False`.
Both are well inside the limits: upload ≤ 25 MiB, ≤ 1000 pages, ≤ 10 M characters, ≤ 5000 chunks per version.

Out of scope for this stage: the other PDFs in `Bot Document`, namely the coaching playbook, the learning study
guide and `DSH_PLATFORM_USER_GUIDE.pdf`. None of them has a seeded source.

---

## 3. Upload and extraction

All endpoints are under `http://127.0.0.1:8001/api/v1`. That is the benchmark API process from the readiness
document; it is never port 8000 and never a deployed host.

### 3.1 Authentication

1. `POST /auth/login` with JSON `{"email": "...", "password": "..."}`.
   - Required headers: `X-CSRF-Protection: 1` and an `Origin` that appears in `CORS_ORIGINS` (for example
     `http://localhost:3000`).
   - The response carries `access_token`.
2. Every later call sends `Authorization: Bearer <access_token>`.

Rules for the token:

- Keep the token in a shell variable only.
- Never write it to a file, to shell history or to a document.
- Type the password at a prompt. Never pass it as an argument.

### 3.2 Per-file sequence

`$SRC` stands for the source id, `$DOC` for the document id and `$VER` for the version id. Each id is read from
the previous response and never typed by hand.

| Step | Request | Body / headers | Permission | Success |
|---|---|---|---|---|
| E1 Register document | `POST /knowledge/documents` | `{"source_id": "$SRC", "title": "<owner-approved title>", "document_type": "pdf", "sensitivity_level": "internal", "language": "en", "metadata": {"original_filename": "<file>", "owner_decision": "D1"}}` | `knowledge.manage` | 201, document `registered` |
| E2 Hash locally | `certutil -hashfile <file> SHA256` or Python `hashlib` | Compare the result with the prefix in section 2. **Stop on a mismatch.** | none | hashes match |
| E3 Upload | `POST /knowledge/documents/$DOC/upload` | Raw PDF bytes as the body (`--data-binary @file`). Headers: `X-Filename: <file>`, `X-Content-SHA256: <hex>`, `Content-Type: application/pdf`. `Content-Length` is set by curl. | `knowledge.manage` | 201 `UploadResponse`: `version.id`, `status`, `approval_status`, `content_hash`, `scan_status: not_scanned`, `warnings[]`, `same_content_document_ids[]` |
| E4 Submit | `POST /knowledge/documents/$DOC/versions/$VER/submit` | `{}` | `knowledge.manage` | version awaiting review |
| E5 Approve | `POST /knowledge/documents/$DOC/versions/$VER/decision` | `{"decision": "approved", "comment": "Owner decision D1/D2, <date>"}` | `knowledge.approve` | `approval_status: approved` |
| E6 Extract | `POST /knowledge/documents/$DOC/versions/$VER/extractions` | `{"start": true}` | `knowledge.manage` | job queued |
| E7 Chunk, embed and index | `POST /knowledge/documents/$DOC/versions/$VER/chunking-jobs` | `{"start": true, "embed": true, "index": true}` | `knowledge.manage` | jobs complete, version `indexed` |

Check after E3 (it must hold before E4):

- `content_hash` equals the locally computed hash;
- `same_content_document_ids` is empty;
- `warnings` is `[]` for the voice guide and exactly `["pdf_active_content:JS"]` for the catalog.

**Any other warning stops the run for that file.**

### 3.3 Workers and verification

Each worker runs in its own **fresh** terminal and is started **only through the benchmark launcher**
(section 7). Stop it with Ctrl+C after its job finishes. Never start a worker with `python -m app.workers.…`:
that reads `.env`, which points at Neon.

```powershell
& $PY -I $BR extractor
& $PY -I $BR chunker
& $PY -I $BR embedder
& $PY -I $BR indexer
```

Before starting any worker, check that the user's own `uvicorn` or worker processes in VS Code terminals point at
Neon and **not** at the benchmark. Do not start duplicates against the same database.

Verification, after each stage:

- **Extraction:** `GET /knowledge/extraction-jobs/{id}` reports `succeeded`. The page count matches section 2
  (2 and 78). The character count is roughly the expected value. No text is printed.
- **Chunking:** chunk count > 0 and ≤ 5000. Check it with a count query, never by printing chunk text.
- **Embedding:** every chunk has a 1024-dimension vector with model `BAAI/bge-m3`, revision `5617a9f…`.
- **Indexing:** the version is `indexed`, and the indexing run is verified. The Qdrant collection name starts
  with `bench_`, and its point count equals the chunk count.

### 3.4 The podcast catalog `/JS` warning

- **Finding:** the inspector matched one `/JS` token at byte offset 109804. That position falls inside compressed
  binary stream data (`/JSJ-AYo'aX5`). The file has no `/JavaScript`, `/OpenAction` or `/AA` entry. On this
  evidence the match is very likely a **false positive**, but that is an assessment, not a guarantee.
- **What the system does:**
  - It stores the warning in the version metadata and in the `document.upload_accepted` audit entry.
  - `scan_status` stays `not_scanned`, because no malware scanner is configured.
  - Nothing in approval, extraction or indexing is blocked by the warning.
  - Extraction runs in a sandboxed child process with network sockets disabled, and pypdf never executes PDF
    JavaScript.
- **Required handling:**
  - Do **not** suppress the warning.
  - Do **not** change `FileInspector` or its patterns.
  - Do **not** strip or rewrite the PDF before upload. That would change its hash and its provenance.
  - The owner sees the warning text and the finding above **before** deciding D2. The approval comment must
    mention it, for example `"Owner decision D2; pdf_active_content:JS reviewed (likely false positive in a
    compressed stream)"`.
  - If the owner prefers, they can re-export the PDF from its original authoring tool. The re-export is then
    hashed and inspected again as a new file.

---

## 4. Approval workflow

| Action | Who | Permission enforced | Owner decision needed |
|---|---|---|---|
| Create the local super_admin in the benchmark database (`scripts/create_super_admin.py`) | Administrator (local operator) | Trusted bootstrap; refuses if a super_admin already exists | No (local-only bootstrap) |
| Register document, upload, submit, start extraction and chunking | Administrator | `knowledge.manage` | **Yes**, D1/D2 (before E1) |
| Approve a version (`decision`) | Owner, recorded by the administrator | `knowledge.approve` | **Yes**, D1/D2 |
| Source `pending_review` → `approved` → `active` | Owner, recorded by the administrator | `knowledge.approve` | **Yes**, D3 |
| Activate an indexed version | Owner, recorded by the administrator | `knowledge.approve` | **Yes**, D3 |
| Insert the evaluation agent and role rows (option A) | Administrator | none: direct SQL, **not audited** | **Yes**, D4 |
| Set role permissions; set the agent ceiling to `internal`; access rules; role mapping; activate the agent | Administrator | `roles.manage` / `agents.manage` + `knowledge.approve` | **Yes**, D4 |
| Create the evaluator user | Administrator | `users.create` | **Yes**, D4 |
| Run the evaluation CLI | Administrator | `knowledge.read` (evaluator user) | No; D5 governs the dataset |
| Mark any question or label as approved | **Owner only** | none: this is a dataset field, not a permission | **Yes**, per item |

---

## 5. Evaluation agent proposal

### 5.1 Requirements

| Property | Value |
|---|---|
| `registry_key` | `local_evaluation` |
| `agent_code` | `LOCAL_EVALUATION` |
| Database | `dsh_ai_brain_benchmark` only |
| Sensitivity ceiling | `internal` (created as `public` and raised through the audited API) |
| Access rules | `retrieve` on source `founder-voice-guide` and on source `podcast-episodes-catalog`, with nothing else; `reason` cites D4 |
| Role | a new role `evaluator`, `is_system = false`, mapped to this agent only |
| Role permissions | `knowledge.read` only |
| User | one local `evaluator` user holding only the `evaluator` role; no write permissions |

### 5.2 Options

| | A. Minimal direct insert | B. Reuse the seeded `owner` agent | C. Registration endpoint |
|---|---|---|---|
| What | Insert 1 agent row and 1 role row with SQL; everything else goes through the audited API | Configure the existing `owner` agent (ceiling, rules, mapping, activate) | Write `POST /knowledge/agents` and role creation, with tests |
| Code change | None | None | New endpoints, services, tests and review |
| Audit | 2 rows unaudited; every grant, rule and activation audited | Fully audited | Fully audited |
| Conflicts with constraints | None | **Yes**: "Do not activate the five existing agents" | None, but it is out of scope for a preparation stage |
| Blast radius | Benchmark DB only, 2 new rows | Changes a production-named agent's state, which risks being copied as a pattern | Production code surface |
| Rollback | Simple (5.6) | Must restore the original agent state | Revert the code |

**RECOMMENDATION ONLY: A.** This is not an owner decision. D4 stays PENDING until the owner chooses in writing
(section 1.1). Option A is the safest option with the smallest change. It touches no application code, leaves
the five seeded agents untouched, and limits the unaudited part to two inert rows: an inactive agent with a
`public` ceiling and no rules, and a role with no permissions. Every security-relevant change happens through
the audited API.

### 5.3 Option A records

`knowledge_agents` has no triggers, and `id` has **no default**, so it must be supplied:

| Column | Value | Constraint |
|---|---|---|
| `id` | `gen_random_uuid()` | PK, no default |
| `agent_code` | `'LOCAL_EVALUATION'` | NOT NULL, `^[A-Z][A-Z0-9_]{1,31}$`, UNIQUE |
| `registry_key` | `'local_evaluation'` | `^[a-z][a-z0-9_]{1,48}$`, UNIQUE |
| `name` | `'Local Evaluation Agent'` | NOT NULL, non-empty |
| `description` | `'Benchmark-only agent for Stage 3.8.6 retrieval evaluation. Not for production.'` | default `''` |
| `is_active` | `false` | activated later through the API |
| `max_sensitivity_level` | `'public'` | CHECK in public/internal/confidential/restricted; raised later through the API |
| `created_by_id`, `updated_by_id` | the benchmark super_admin's `users.id` | FK `users`, ON DELETE SET NULL |
| `metadata` | `{"created_via": "manual_sql", "stage": "3.8.6", "database": "dsh_ai_brain_benchmark", "owner_decision": "D4"}` | jsonb |
| `created_at`, `updated_at` | defaults (`now()`) | |

`roles`:

| Column | Value | Constraint |
|---|---|---|
| `id` | `gen_random_uuid()` | PK, no default |
| `name` | `'evaluator'` | `^[a-z][a-z_]{1,48}$`, UNIQUE |
| `description` | `'Benchmark-only role: knowledge.read for local evaluation.'` | default `''` |
| `is_system` | `false` | |

These rows are **not** inserted by SQL: `role_permissions`, `knowledge_agent_roles`, `knowledge_agent_access` and
`user_roles`. They are all created through the API.

Foreign-key requirements:

- The super_admin user must exist first (step P4), because the `created_by_id` FK needs it.
- `knowledge_agent_roles.role_id` → `roles` uses RESTRICT, so the role cannot be deleted while it is mapped.
- `knowledge_agent_access.source_id` → `knowledge_sources` uses CASCADE.
- `knowledge_retrieval_events.agent_id` → `knowledge_agents` uses **RESTRICT**. Once any retrieval has run, the
  agent row can no longer be deleted (see 5.6).

### 5.4 Transaction strategy (prepared, **not executed**)

Run it only after `& $PY -I $BR api --dry-run` passes (section 7). It is applied with `psql` through `docker exec` inside the container, against `-d dsh_ai_brain_benchmark`:

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
-- guard: abort unless we are in the benchmark database
DO $$ BEGIN
  IF current_database() <> 'dsh_ai_brain_benchmark' THEN RAISE EXCEPTION 'wrong database'; END IF;
END $$;
-- guard: abort if either row already exists
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM knowledge_agents WHERE registry_key = 'local_evaluation' OR agent_code = 'LOCAL_EVALUATION')
     OR EXISTS (SELECT 1 FROM roles WHERE name = 'evaluator') THEN RAISE EXCEPTION 'already exists'; END IF;
END $$;
INSERT INTO knowledge_agents (id, agent_code, registry_key, name, description, is_active,
                              max_sensitivity_level, created_by_id, updated_by_id, metadata)
SELECT gen_random_uuid(), 'LOCAL_EVALUATION', 'local_evaluation', 'Local Evaluation Agent',
       'Benchmark-only agent for Stage 3.8.6 retrieval evaluation. Not for production.',
       false, 'public', u.id, u.id,
       '{"created_via":"manual_sql","stage":"3.8.6","database":"dsh_ai_brain_benchmark","owner_decision":"D4"}'::jsonb
FROM users u JOIN user_roles ur ON ur.user_id = u.id JOIN roles r ON r.id = ur.role_id
WHERE r.name = 'super_admin' LIMIT 1;
INSERT INTO roles (id, name, description, is_system)
VALUES (gen_random_uuid(), 'evaluator', 'Benchmark-only role: knowledge.read for local evaluation.', false);
-- verification (expected values in comments); ROLLBACK if any differs
SELECT count(*) FROM knowledge_agents;                                   -- 6
SELECT count(*) FROM knowledge_agents WHERE is_active;                   -- 0
SELECT registry_key, is_active, max_sensitivity_level, created_by_id IS NOT NULL
  FROM knowledge_agents WHERE registry_key = 'local_evaluation';         -- local_evaluation | f | public | t
SELECT count(*) FROM roles;                                              -- 6
SELECT count(*) FROM role_permissions rp JOIN roles r ON r.id = rp.role_id
  WHERE r.name = 'evaluator';                                            -- 0
COMMIT;   -- only after every check matches; otherwise ROLLBACK;
```

The `INSERT … SELECT` adds 0 rows if no super_admin exists. The count check (`6`) then fails, and the operator
must ROLLBACK.

### 5.5 Audited configuration after the insert (API)

Each request carries a `reason` that cites D4.

1. `PUT /roles/evaluator/permissions` `{"permissions": ["knowledge.read"]}`.
   - The actor must hold the permission, and must not hold the `evaluator` role.
2. `PUT /knowledge/agents/local_evaluation/sensitivity-ceiling` `{"max_sensitivity_level": "internal", "reason": "..."}`.
3. `PUT /knowledge/agents/local_evaluation/access-rules` `{"source_id": "<founder-voice-guide id>", "access_level": "retrieve", "reason": "..."}`.
4. The same for `podcast-episodes-catalog`.
5. `PUT /knowledge/agents/local_evaluation/roles/<evaluator role id>` `{"reason": "..."}`.
6. `POST /users` `{"email": "<local-only address>", "password": "<prompted>", "first_name": "Local", "last_name": "Evaluator", "roles": ["evaluator"]}`.
   - The account must not reuse any real person's address or password.
7. `POST /knowledge/agents/local_evaluation/activate` `{"reason": "..."}`, done last.

Verification queries (read-only):

```sql
SELECT registry_key, is_active, max_sensitivity_level FROM knowledge_agents ORDER BY registry_key;
-- local_evaluation | t | internal ; the five seeded agents: f | public (unchanged)
SELECT s.slug, a.access_level, a.is_allowed, a.expires_at FROM knowledge_agent_access a
  JOIN knowledge_sources s ON s.id = a.source_id
  JOIN knowledge_agents k ON k.id = a.agent_id WHERE k.registry_key = 'local_evaluation';
-- exactly 2 rows: founder-voice-guide, podcast-episodes-catalog | retrieve | t
SELECT count(*) FROM knowledge_agent_access;  -- 2 (no rules on any other agent)
SELECT r.name, p.code FROM role_permissions rp JOIN roles r ON r.id = rp.role_id
  JOIN permissions p ON p.id = rp.permission_id WHERE r.name = 'evaluator';
-- exactly 1 row: evaluator | knowledge.read
SELECT k.registry_key, r.name FROM knowledge_agent_roles m
  JOIN knowledge_agents k ON k.id = m.agent_id JOIN roles r ON r.id = m.role_id;
-- exactly 1 row: local_evaluation | evaluator
```

### 5.6 Rollback for the agent

The steps run in reverse order, each through the API with a reason:

1. Deactivate the agent.
2. Delete its two access rules.
3. Delete the role mapping.
4. Deactivate the evaluator user (`PATCH /users/{id}/status`).
5. `PUT /roles/evaluator/permissions` `{"permissions": []}`.

The rows created in 5.4 are removed differently depending on whether retrieval has run:

- **Before any retrieval:** `DELETE FROM knowledge_agents WHERE registry_key = 'local_evaluation';` in a guarded
  transaction. The role row can be deleted once `user_roles` no longer references it, which means the evaluator
  user must be removed first.
- **After any retrieval:** the agent row **cannot** be deleted, because `knowledge_retrieval_events` references it
  with RESTRICT. Leave it inactive, with no rules and no mapping. This is the accepted end state, since it keeps
  the audit history intact.

### 5.7 Audit limitations of option A

- The two inserts write no `audit_log` entry, and no actor is captured beyond `created_by_id`.
- What records their origin: the `metadata.created_via = "manual_sql"` marker, this checklist, and the operator's
  terminal record.
- Every later permission, ceiling, rule, mapping, user and activation change is audited normally.

---

## 6. Assessment of `RAG_AI_Performance_Report_90Q.pdf`

The file `D:\Dr. Sarah\Bot Document\RAG_AI_Performance_Report_90Q.pdf` was inspected read-only. Only its
structure is summarized here; no answer text or private content is reproduced.

| Property | Finding |
|---|---|
| File | 646,372 B, 50 pages, not encrypted, ~154 k characters |
| Origin | "DSH-RAG Two-Pass 90-Question AI Performance Report", generated 2026-12-14 by an **earlier, different system**. That system used an isolated Qdrant copy and a synthetic tester account. |
| Structure | 6 bots × 15 questions = 90 unique questions. Per bot: 11 `pos`, 3 `neg`, 1 `safety`. |
| Bots | generic (Clinical Educator), sales (Program Advisor), platform (Platform Help), **owner (Owner Agent)**, learning, coaching |
| "Expected" field | Three generic templates only: grounded answer (66), refusal or redirect (18), crisis response (6). **No question-specific expected answer.** |
| Retrieved sources | Almost always `None (0.000)`. **No document or chunk identifiers** usable as relevance labels. |
| Scoring | A deterministic answer rubric (length, crisis-number presence and similar), not retrieval relevance |
| Text quality | 16 non-Latin characters across the questions (mostly typographic characters). Normalise them during review; the platform is English-only. |

Conclusions:

- **No gold labels.** The report cannot provide `relevant_chunk_ids` or `relevant_document_ids`, and it must not
  be read as if it did.
- **Questions are candidates only.** The 15 Owner Agent questions (11 `pos`, 3 `neg`, 1 `safety`) are the most
  relevant to the two owner sources. The other bots' questions mostly target sources that are not ingested.
- **Tags are not approved categories.** `pos`, `neg` and `safety` may map onto the dataset's answerable,
  unanswerable and safety categories, but only after owner review.
- **Required path** if D5 is "draft questions only":
  1. Copy the Owner Agent questions into a git-ignored `*.private.json` draft (`evaluation/annotation/`).
  2. Mark each one `approval: candidate`.
  3. After ingestion, use `python -m scripts.evaluate_retrieval candidates` to propose chunks for each question.
  4. The owner then labels relevance and approves each item.

  No item is ever written as owner-approved by tooling.
- Do not copy the report's bot answers into the repository or into any dataset.

---

## 7. Environment isolation and preflight

**Every** benchmark process is started through the launcher `bench_run.py`, in its own fresh terminal: the API,
the four workers, the query embedding service and the evaluation CLI. Its source, design and tests are in
`docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md`.

The launcher must be used because:

- The repository `.env` points at Neon.
- pydantic-settings reads it through `dotenv_values()`, which ignores `PYTHON_DOTENV_DISABLED`. This was verified
  in `docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_SECURITY_REVIEW.md`.
- Environment overrides alone still let each process parse the Neon URL.
- Isolation in one process does not carry over to another.

This section replaces the earlier per-terminal `$env:` overrides and the standalone preflight script. That script
also compared the revision with `"0009"` instead of `0009_agent_authorization`, so it could never have passed.

### 7.1 What the launcher does, in every process

| Control | How |
|---|---|
| No repository `.env` loading | An irremovable audit hook ends the process on any `.env` open, and `Settings.model_config["env_file"] = None` is set **before** the first `Settings` instance |
| Settings not built earlier | `get_settings.cache_info().currsize == 0`, checked before the patch; it refuses otherwise |
| No inherited conflicts | It refuses if `DATABASE_URL`, any `PG*` variable, or any managed setting is already set in the terminal |
| Explicit benchmark URL | Built from fixed parts: `127.0.0.1`, `5433`, `dsh_ai_brain_benchmark`. Only the local user and password come from the secrets file. |
| Settings validated | Host `127.0.0.1`, port `5433`, database `dsh_ai_brain_benchmark`, no URL options, Qdrant `http://127.0.0.1:6333`, prefix `bench`, storage `<backend>\storage\benchmark`, `EMBEDDING_ALLOW_DOWNLOAD=false` (plus `HF_HUB_OFFLINE=1`), `APP_ENV=development`, query embedding on `127.0.0.1:8091` |
| Database preflight (read-only) | `current_database()`, a loopback or private server address, revision `0009_agent_authorization` |
| Same settings for the whole lifecycle | API: `app.main.app.state.settings is settings`. Workers, the query embedding service and the CLI: `module.get_settings() is settings`. Exactly one cached instance. The API runs in-process with no reload and one worker. |
| Fail closed | Every failed check calls `os._exit(3)` before the target is imported or run |
| No credentials printed | Only host, port, database, prefix, storage, download flag, server address and revision are printed |

### 7.2 Setup, once

```powershell
$PY = "D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe"
$BR = "$env:LOCALAPPDATA\dsh-benchmark\bench_run.py"   # copied from docs/STAGE_3_8_6_BENCHMARK_LAUNCHER.md
& $PY -I $BR init --from-containers   # reads the local containers (never .env); login-tests; generates the rest
```

`init` writes `%LOCALAPPDATA%\dsh-benchmark\bench-secrets.json`. The file is outside the repository, holds
local-only values, is never overwritten, and is deleted when the benchmark ends.

### 7.3 Per terminal

1. Open a fresh PowerShell terminal: not a VS Code terminal running the user's own `uvicorn` or workers.
2. Set `$PY` and `$BR` as above.
3. Run `& $PY -I $BR <target> --dry-run`. It must print `dry run OK` and
   `db=127.0.0.1:5433/dsh_ai_brain_benchmark qdrant_prefix=bench … downloads=off`.
4. Run `& $PY -I $BR <target>`. It must print `current_database=dsh_ai_brain_benchmark … revision=0009_agent_authorization`
   before the process starts.

Any `REFUSED:` line means stop. Do not work around it.

| Process | Target | Listens on |
|---|---|---|
| API | `api` | `127.0.0.1:8001` |
| Extraction worker | `extractor` | — |
| Chunking worker | `chunker` | — |
| Embedding worker | `embedder` | — |
| Indexing worker | `indexer` | — |
| Query embedding service | `query-embedder` | `127.0.0.1:8091` |
| Evaluation CLI | `evaluate -- <subcommand> …` | — |

### 7.4 Checks by hand, before the first process

- `docker ps` shows `dsh-ai-brain-postgres-1` bound to `127.0.0.1:5433` and `dsh-ai-brain-qdrant-1` bound to
  `127.0.0.1:6333`.
- Every curl command uses `http://127.0.0.1:8001`, never port 8000.
- `git check-ignore storage/benchmark/x` confirms the storage folder is ignored.
- The BGE-M3 weights at revision `5617a9f…` are already in the Hugging Face cache, because downloads are off.
  The embedder or query embedding service fails closed if they are missing.
- Steps that use `psql` through `docker exec` (for example A1) connect inside the container to
  `-d dsh_ai_brain_benchmark` and do not use application settings. Type the local user; do not read it from
  `.env`.

---

## 8. Rollback steps

| Failure point | Rollback |
|---|---|
| A launcher check refuses (`REFUSED:`) | Nothing has changed, because the process exited before importing its target. Fix the cause in a fresh terminal and re-run. |
| Upload rejected, or unexpected warning (E3) | No version was created, or the new version stays unapproved. Reject it with `decision: rejected` and a comment, then leave it. Do not delete audit history. |
| Extraction fails (E6) | The version stays `approved` and the job records the error. Fix the cause and start a new extraction job. |
| Chunking, embedding or indexing fails (E7) | Restart the failed job. If the `bench_` collection is inconsistent, run a reconcile job with `repair: true`. |
| Wrong content indexed | Do not activate the version. Move the source to `paused`, archive the document, and run reconcile with `delete_unexpected` (needs `knowledge.approve`). |
| Source activated in error (E8) | Move the source `active` → `paused` through the status endpoint, citing the reason. Retrieval stops immediately. |
| Agent setup wrong | See 5.6. |
| Whole benchmark must be reset | **Not covered here.** "Do not drop or recreate this database" stands. Any reset needs a new explicit owner decision. Qdrant `bench_*` collections can be rebuilt from PostgreSQL vectors by reconcile. |

Rollback never touches Neon, the dev database `dsh_ai_brain`, or any Qdrant collection outside the `bench_*` set.

---

## 9. Exact execution order

Each step needs the decisions listed for it. **Stop at the first failure.**

| # | Step | Needs | Verify |
|---|---|---|---|
| P1 | Record each owner decision in the evidence register (1.1) | owner, in writing | evidence fields filled and verified; a decision without evidence stays PENDING and its steps stay blocked |
| P2 | Launcher set up (7.2); `api --dry-run` in a fresh terminal (7.3) | — | `dry run OK`, target line as in 7.3 |
| P3 | Start the benchmark API: `& $PY -I $BR api` | P2 | preflight line shows revision `0009_agent_authorization`; `GET /api/v1/health` |
| P4 | Create the local super_admin with the guarded bootstrap launcher (`docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_PLAN.md`), in a separate fresh terminal. **Never** run `python -m scripts.create_super_admin` directly. | P2 | 1 user, role super_admin |
| P5 | Log in (3.1); look up the two source ids by slug with `GET /knowledge/sources` | P3, P4 | both slugs `pending_review` |
| E1–E5 | Voice guide: register, hash, upload, submit, approve | D1 | 3.2 checks; `warnings == []` |
| E1–E5 | Podcast catalog: register, hash, upload, submit, approve | D2 | `warnings == ["pdf_active_content:JS"]` only |
| W1 | Start the extractor: `& $PY -I $BR extractor` (fresh terminal) | — | preflight line as in 7.3 |
| E6 | Start extraction for both versions | E5 | jobs succeeded; pages 2 / 78 |
| W2 | Start `chunker`, `embedder` and `indexer` through the launcher, each in its own fresh terminal | — | preflight line in each |
| E7 | Start chunking jobs with `embed` and `index` | E6 | versions `indexed`; `bench_` collection; points = chunks |
| E8 | Sources `pending_review` → `approved` → `active`; activate both indexed versions | D3 | sources `active`; versions active |
| A1 | Guarded SQL insert (5.4), after its own preflight | D4 = A | verification values match, then COMMIT |
| A2 | Audited configuration (5.5), steps 1–7 in order | A1 | 5.5 verification queries |
| Q1 | Start the query embedding service: `& $PY -I $BR query-embedder` (fresh terminal) | A2 | listening on `127.0.0.1:8091` |
| V1 | Log in as the evaluator user; one smoke query on `local_evaluation` | Q1 | 200; results only from the 2 sources; no query text in audit rows |
| V2 | Seeded agents unchanged | — | 5 agents `is_active = false`, ceiling `public`, no rules, no mappings |
| D-1 | Draft candidate questions (git-ignored) and generate chunk candidates with `& $PY -I $BR evaluate -- candidates …` | D5, Q1 | items stay `candidate` until the owner labels them |
| X | Stop the workers, the query embedding service and the API **started for this run** (by their own terminal or PID only); close those terminals | — | — |

Out of scope for this checklist: building the final ~100-question dataset, owner labelling, running the
benchmark, and any commit.
