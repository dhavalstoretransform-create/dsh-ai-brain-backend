# Stage 3.1 – KMS Security and Access Control

There are two separate questions:

1. **Who (a staff user) may manage knowledge?** This is Stage 2 RBAC: permission codes checked
   inside every KMS service function.
2. **What may an AI agent use?** This is the agent access rules: resolved in the backend for every
   document and every retrieved chunk.

## 1. Staff permissions (reused Stage 2 RBAC)

| Operation | Permission | Seeded for |
|---|---|---|
| Register documents and versions, submit for approval, queue and track ingestion, archive | `knowledge.manage` | super_admin, owner, admin |
| Approve, reject, request changes; **activate** a version | `knowledge.approve` (new) | super_admin, owner |
| Create and change agent access rules; activate and deactivate agents | `agents.manage` | super_admin, owner, admin |
| Use the knowledge base (future chat or search) | `knowledge.read` | all roles |

* Checks happen in the service functions (`app/modules/knowledge/service.py`,
  `app/modules/ingestion/service.py`) against the `AuthenticatedUser` loaded from the database on
  each request. A future router therefore cannot forget them.
* No role names are hardcoded. The owner can move `knowledge.approve` to other roles through the
  existing roles API, which also blocks escalation.
* The ingestion worker calls the pipeline functions with `actor=None` (trusted, in-process). It can
  only set ingestion statuses (`ingestion_pending`, `processing`, `indexed`, `failed`). It can never
  approve or activate.
* **Unauthorised activation is impossible on two levels:**
  * the service requires `knowledge.approve` and an `indexed` version;
  * the database refuses `active` (and every ingestion status) unless `approval_status = 'approved'`.

## 2. Agent access

### Levels

| Level | Agent may |
|---|---|
| `deny` | nothing |
| `metadata` | know that the document exists (title, URL, references), for example to point a user to an episode |
| `retrieve` | receive chunks of the active version |
| `full` | `retrieve`, plus the whole text of the active version (for example, summarising a full transcript) |

### Resolution order (first match wins)

Implemented twice, and tested for agreement:
* `decide()` is a pure function used for single-document decisions;
* `retrievable_chunks()` is the same rule set in SQL, used to authorise retrieved chunks.

1. Agent inactive → **deny**.
2. Source not `active`, document not `active`, or the document's current version not
   `active` + `approved` → **deny**. This covers unapproved, rejected, archived, paused, pending-review
   and superseded content.
3. Effective sensitivity (the stricter of document and source) above `knowledge_agents.max_sensitivity_level`
   → **deny**.
4. A non-expired **document** rule exists → its level (document overrides source, in both directions).
5. A non-expired **source** rule exists → its level. Exception: `restricted` content needs an explicit
   document rule, so a source rule never unlocks it.
6. Otherwise → **deny** (default deny).

Chunks additionally need `indexing_status = 'indexed'` and must belong to the document's
`current_version_id`. A chunk of a superseded or draft version can therefore never be returned, even
when Qdrant still holds its vector.

### Qdrant is not the security boundary

* Qdrant payload filters may narrow a search, but they are an optimisation.
* After every search, `authorize_chunk_ids(session, agent_id, ids)` re-checks the hits in PostgreSQL
  and drops anything not allowed **at that moment**. Revocations, archiving and supersession take effect
  immediately, even before Qdrant is cleaned up.
* Text returned to a model comes from `knowledge_chunks.content` in PostgreSQL, not from the Qdrant payload.
* Qdrant credentials stay in `QDRANT_API_KEY` (environment only, required in production); nothing in
  the KMS stores them.

### Sensitivity classifications

| Level | Intended for |
|---|---|
| `public` | already published content (website, public episodes) |
| `internal` | owner material not meant for verbatim public release (default for documents) |
| `confidential` | business-sensitive (pricing strategy, internal processes) |
| `restricted` | needs a per-document grant to a specific agent (for example private case notes) |

* Sources carry a sensitivity, and a document can only be as open as its source (the stricter one wins).
* Agents start with a `public` ceiling.

## 3. Proposed agent access matrix (REQUIRES OWNER APPROVAL)

Nothing below is in the database. All agents are seeded **inactive with no rules**, so they see
nothing. This proposal is conservative, and each line must be approved before it is applied through
`set_agent_access`.

| Source → / Agent ↓ | Website | Voice Guide PDF | Episodes Catalog PDF | Podcast show (episodes) | YouTube | Platform sources (Podbay, Castbox, Captivate, Audible, Podcast Addict) |
|---|---|---|---|---|---|---|
| OWNER (ceiling: internal) | retrieve | retrieve | retrieve | retrieve | retrieve | metadata |
| LEARNING (ceiling: public) | retrieve | deny | retrieve | retrieve | retrieve | metadata |
| COACHING (ceiling: public) | retrieve | deny | metadata | retrieve | metadata | metadata |
| PLATFORM (ceiling: public) | retrieve | deny | metadata | metadata | metadata | metadata |
| SALES (ceiling: public) | retrieve | deny | metadata | metadata | metadata | metadata |

* The Voice Guide is `internal`. With a `public` ceiling, the non-owner agents could not use it even
  with a rule. It should be opened only if the owner decides to.
* Platform sources are `reference_only`. Their content is the canonical episode, so `metadata` (links)
  is enough.
* `full` is not proposed for anyone yet.

## 4. Audit

* Every version, document, agent and access-rule change made through `knowledge/service.py`
  writes `knowledge_audit_logs`: actor, action, entity, old and new values, IP, user agent and
  request id. Ingestion job changes are recorded in `ingestion_job_events` instead. The row is part of the same transaction
  as the change, so there is no audit row for a rolled-back change, and no change without one.
* Approval decisions are also kept in append-only `knowledge_approvals`.
* Redaction (`app/modules/knowledge/audit.py::redact`):
  * removes the Stage 2 credential keys (`password`, `token`, `authorization`, …);
  * removes content keys (`content`, `text`, `extracted_text`, `chunk_text`, `transcript`, `body`, `raw`);
  * truncates long strings.
* Application logs carry only action, entity id and actor id. Document text is never logged.
* Append-only triggers block UPDATE and DELETE. `TRUNCATE` is not blocked: only the local test reset
  uses it, against `*_test` databases. In production the application role should not hold `TRUNCATE`
  on these tables. This is listed as an operational recommendation.

## 5. Files, storage references and malicious content

* Versions hold a storage **reference** only: provider plus relative key. Rules enforced both in the
  service (`validate_stored_file`) and in database CHECKs:
  * no absolute paths, no `..`, no URL schemes, no backslashes and no control characters;
  * provider format `^[a-z][a-z0-9_]{1,31}$`.
* MIME allowlist: PDF, plain text, Markdown, HTML, VTT, SRT, DOCX, MP3, M4A, MP4. Executables,
  scripts and archives are refused. The file name cannot contain path separators.
* Each version records its SHA-256 `content_hash`, so altered content is a new version, never a
  silent change.
* **Prompt injection and malicious content (for later ingestion stages):**
  * Source text is data. No KMS column is ever executed, evaluated, or treated as an instruction to an
    agent.
  * When chunks are later placed into prompts, they must be delimited as quoted reference material,
    with the system instruction that reference text cannot change the agent's rules.
  * Ingestion must strip active content (scripts, macros) before chunking, and record suspicious
    patterns as job `warning` events. It must not drop them silently or log their text.
  * Approval is a human checkpoint. Nothing reaches agents unless an approver approved the exact
    version (hash) being indexed.

## 6. Credentials

* No credentials anywhere in the KMS code, migrations, seed data or these documents.
* The seed contains public URLs only. The Audible link was stripped of its tracking query.
* Database and Qdrant credentials remain environment-only (`DATABASE_URL`, `QDRANT_API_KEY`), as in
  Stages 1 and 2.
