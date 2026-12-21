# Stage 3.1 – Knowledge Management System: Database Design

Background and the decisions behind this design: [KMS_DATABASE_AUDIT.md](KMS_DATABASE_AUDIT.md).
Diagram: [KMS_ERD.md](KMS_ERD.md). Access rules: [KMS_SECURITY_AND_ACCESS_CONTROL.md](KMS_SECURITY_AND_ACCESS_CONTROL.md).

## Scope

This stage adds the PostgreSQL schema, a service layer and tests for knowledge sources, documents,
versions, chunks, approvals, agents and their access, ingestion jobs, platform references, taxonomy
and a KMS audit trail.

Not in this stage:
* crawling, transcription, text extraction, embeddings and Qdrant writes;
* file storage, workers and HTTP endpoints.

PostgreSQL stays the system of record. Qdrant holds only vectors that can be rebuilt from
`knowledge_chunks`.

## Code map

| File | Contents |
|---|---|
| `app/modules/knowledge/constants.py` | Controlled values (StrEnums → CHECK constraints), version transitions |
| `app/modules/knowledge/models.py` | 11 knowledge tables |
| `app/modules/ingestion/models.py` | `ingestion_jobs`, `ingestion_job_events`, job statuses and transitions |
| `app/modules/knowledge/service.py` | register version, submit, approve/reject/request changes, pipeline status, activate, archive, agent access rules |
| `app/modules/knowledge/access.py` | access decision (pure function) and the SQL used to authorise retrieved chunks |
| `app/modules/knowledge/audit.py` | `record_knowledge_event` with redaction |
| `app/modules/ingestion/service.py` | create, start, progress, complete, fail, retry and cancel jobs, with events |
| `alembic/versions/…0003_kms_schema…` | Tables, indexes, constraints, triggers |
| `alembic/versions/…0004_kms_seed.py` | `knowledge.approve`, 5 agents, 10 sources (idempotent) |

## Conventions

These follow Stage 2:
* UUID primary keys.
* `timestamptz` everywhere. `created_at`/`updated_at` come from `TimestampMixin`. Append-only tables have
  `created_at` only, defaulting to `clock_timestamp()` so rows written in one transaction keep their
  order.
* Controlled values are `varchar` columns with a `CHECK … IN (…)` built from the StrEnums. There are no
  PostgreSQL ENUM types, so adding a value is a plain constraint change.
* JSONB `metadata` columns default to `'{}'`. Their ORM attribute is `metadata_` (because `metadata` is
  reserved by SQLAlchemy).
* Every FK names its `ondelete`:
  * `RESTRICT` for knowledge structure, so nothing disappears silently;
  * `SET NULL` for user (actor) columns;
  * `CASCADE` only for rules and links that have no meaning without their parent.
* Constraint names follow the naming convention. Names over 63 characters are given explicitly.

## Tables

### `knowledge_sources`

Where knowledge comes from: the website, an owner PDF, the podcast show, a distribution platform, or
the YouTube channel.

| Column | Notes |
|---|---|
| `slug` | unique, `^[a-z0-9]+(-[a-z0-9]+)*$` |
| `source_type` | website, document, podcast_show, podcast_platform, video_platform, manual_entry |
| `base_url` | optional, `http(s)://`, unique when present |
| `trust_level` | official, distribution, third_party, untrusted |
| `ingestion_method` | manual_upload, web_crawl, rss_feed, platform_api, transcript_import, reference_only |
| `status` | pending_review (default), approved, rejected, active, paused, archived |
| `sensitivity_level` | public, internal (default), confidential, restricted |
| `canonical_source_id` | self-FK (RESTRICT). A platform points at the canonical show it distributes; CHECK ≠ self |
| `owner_user_id`, `created_by_id`, `updated_by_id` | FK users, SET NULL |

### `knowledge_documents`

One logical item: a page, a PDF, an episode, a video. An episode exists **once**, whatever the
number of platforms that carry it.

| Column | Notes |
|---|---|
| `source_id` | FK sources, RESTRICT |
| `parent_document_id` | self-FK, RESTRICT (for example, a segment of an episode); CHECK ≠ self |
| `current_version_id` | composite FK `(current_version_id, id)` → `versions(id, document_id)`: the current version must belong to this document |
| `document_type` | webpage, pdf, podcast_episode, video, transcript, guide, faq, article, other |
| `external_id` | unique per source when present (for example `s2e52`) |
| `canonical_url` | unique when present |
| `status` | discovered (default), registered, active, archived |
| `sensitivity_level` | default internal |
| CHECKs | `active` ⇒ `current_version_id` set; `archived` ⇒ `archived_at` set |

### `knowledge_document_versions` (immutable content)

| Column | Notes |
|---|---|
| `version_number` | > 0, unique per document |
| `content_hash` | SHA-256 hex, unique per document (the same content cannot be registered twice) |
| `storage_provider`, `storage_key` | both or neither; the key is relative, with no `..`, no leading `/`, no scheme, no backslash or control characters |
| `mime_type`, `file_size_bytes`, `original_filename`, `source_url` | validated formats; size ≥ 0 |
| `status` | registered, pending_approval, approved, ingestion_pending, processing, indexed, active, rejected, failed, superseded, archived |
| `approval_status` | pending, approved, rejected, changes_requested |
| `approved_at` / `approved_by_id`, `activated_at`, `superseded_at`, `archived_at`, `failure_reason` | workflow facts |

Database rules:
* `status ∈ {approved, ingestion_pending, processing, indexed, active, superseded}` ⇒
  `approval_status = 'approved'`.
* `rejected` ⇒ approval rejected.
* Approved ⇒ `approved_at` set.
* `active` ⇒ `activated_at` set.
* `failed` ⇒ `failure_reason` set.
* Partial unique index: **at most one `active` version per document**.
* Trigger `kms_protect_version`: content columns (`id`, `document_id`, `version_number`, `content_hash`,
  storage fields, `mime_type`, size, filename, `source_url`, `change_summary`, `created_at`) cannot be
  updated, and rows cannot be deleted.

### `knowledge_chunks`

Retrievable pieces of one version. The text is stored here and the vector is stored in Qdrant.

| Column | Notes |
|---|---|
| `(version_id, document_id)` | composite FK → versions, RESTRICT |
| `chunk_index` | ≥ 0, unique per version |
| `content`, `content_hash` | non-empty text, SHA-256 |
| `token_count`, `char_start`/`char_end` | ≥ 0, ordered range |
| `indexing_status` | pending, indexed, failed, deleted. `indexed` ⇒ `qdrant_point_id` and `qdrant_collection` are set |
| `qdrant_point_id` | UUID, unique |
| `embedding_model`, `indexed_at` | provenance |

Trigger `kms_protect_chunk`:
* a chunk can only be inserted for an approved version;
* chunk content columns are immutable;
* chunks of an indexed, active, superseded or archived version cannot be deleted. Chunks of a failed or
  in-progress run can be deleted for re-chunking.

### `knowledge_approvals` (append-only)

One row per approval event (submitted = `pending`, `approved`, `rejected`, `changes_requested`) with
`actor_id` and `comment`. `version.approval_status` mirrors the latest row. Trigger `kms_append_only`
rejects UPDATE and DELETE, except the FK's own `SET NULL` of `actor_id`, which is accepted only
once the referenced user no longer exists (a direct UPDATE cannot anonymise an existing user's rows).

### `knowledge_agents`

| Column | Notes |
|---|---|
| `agent_code` | unique, `^[A-Z][A-Z0-9_]{1,31}$` (OWNER, LEARNING, COACHING, PLATFORM, SALES) |
| `registry_key` | unique, links to `AgentConfig.key` in `app/modules/agents/registry.py` (behaviour lives there) |
| `is_active` | default **false** |
| `max_sensitivity_level` | absolute ceiling, default **public** |

### `knowledge_agent_access`

One rule per agent per target.

| Column | Notes |
|---|---|
| `source_id` xor `document_id` | CHECK `num_nonnulls(...) = 1`; FKs CASCADE |
| `access_level` | deny, metadata, retrieve, full |
| `is_allowed` | **generated**: `access_level <> 'deny'` (cannot contradict the level, cannot be written) |
| `expires_at` | an expired rule is ignored |
| Uniques | partial unique `(agent_id, source_id)` and `(agent_id, document_id)` |

Precedence and enforcement are described in the security document.

### `ingestion_jobs` and `ingestion_job_events`

| Column | Notes |
|---|---|
| `job_type` | source_discovery, document_fetch, text_extraction, chunking, embedding, indexing, reindex, deletion |
| `status` | queued → running → succeeded / failed / cancelled. A failed job goes back to queued on retry |
| Target | at least one of `source_id`, `document_id`, `version_id`. A version requires its document (composite FK keeps them consistent) |
| `progress_percent` 0–100, `retry_count ≤ max_retries`, `priority` | |
| CHECKs | running ⇒ `started_at`; terminal ⇒ `finished_at`; failed ⇒ `error_code`; `finished_at ≥ started_at` |
| Events | append-only: created, status_changed, progress, retry_scheduled, warning, error, with from/to status |

The service only accepts a version job once the version is approved.

### `knowledge_source_references`

URLs where a source or a document is published.

| Column | Notes |
|---|---|
| `source_id` | the platform source (RESTRICT) |
| `document_id` | the canonical document (episode), optional |
| `reference_url` | **globally unique**. Uniqueness is exact-match: callers must normalise URLs (strip tracking parameters and fragments) before insert. No normaliser exists yet (planned with the reference-registration service). |
| `platform` | website, youtube, podbay, castbox, captivate, audible, podcast_addict, apple_podcasts, spotify, other |
| `reference_type` | channel, show, episode, page, file |
| `external_id` | unique per platform source |
| `is_canonical` | at most one canonical reference per document; canonical requires a document |
| `verification_status` | unverified, verified, broken |

**Episode de-duplication.** Episode *E* on five platforms means one `knowledge_documents` row (source:
the canonical show) and five reference rows. Registering the same episode again fails on
`(source_id, external_id)` or on `canonical_url`. A platform URL can never point at two episodes.

### `knowledge_taxonomies` and `knowledge_document_taxonomies`

* Taxonomies are typed (topic, category, audience, content_format, tag) and unique on `(taxonomy_type, slug)`.
* `parent_id` uses a composite FK `(parent_id, taxonomy_type)`, so a parent always has the same type.
* The many-to-many table has a composite PK `(document_id, taxonomy_id)` and records `assignment_method`
  (manual or automatic), `confidence` (0–1) and `assigned_by_id`.

### `knowledge_audit_logs` (append-only)

| Column | Notes |
|---|---|
| `actor_id`, `action`, `entity_type`, `entity_id`, `old_values`, `new_values`, `ip_address`, `user_agent`, `request_id`, `created_at` | `action` has the form `entity.verb` (for example `version.approved`) |
| Index | `(entity_type, entity_id, created_at)` for per-entity history |

* Values are redacted: Stage 2 credential keys and the content keys `content`, `text`, `extracted_text`,
  `chunk_text`, `transcript`, `body` and `raw`; long strings are truncated.
* Trade-off: this is a second audit table, next to the Stage 2 `audit_logs`. The spec's column set
  and the per-entity index justify it, and Stage 2 stays untouched. A combined audit view can be added
  later if needed.

## Lifecycles

Document: `discovered` → (first version registered) → `registered` → (a version activated) → `active`.
Any status → `archived`.

Version transitions (`VERSION_TRANSITIONS`; who may trigger each one is in brackets):

| From | To |
|---|---|
| registered | pending_approval [manage], archived |
| pending_approval | approved, rejected, registered (= changes requested) [approve] |
| approved | ingestion_pending [manage or worker], archived |
| ingestion_pending | processing, failed [manage or worker] |
| processing | indexed, failed [manage or worker] |
| indexed | active [approve], archived |
| active | superseded (when another version is activated), archived |
| failed | ingestion_pending (retry), archived |
| rejected, superseded | archived |
| archived | – |

The spec's single lifecycle (DISCOVERED → REGISTERED → PENDING_APPROVAL → APPROVED →
INGESTION_PENDING → PROCESSING → INDEXED → ACTIVE, plus REJECTED, FAILED and ARCHIVED) maps to this
split:
* DISCOVERED exists only for documents;
* every other state exists on the version;
* the document becomes `active` when one of its versions is activated.

Allowed version transitions are in `VERSION_TRANSITIONS`. The service refuses all others, and the
database refuses any approval-only status without approval.

## Invariants and where they are enforced

| Invariant | Database | Service |
|---|---|---|
| Only approved versions are ingested, indexed or activated | CHECK `approved_before_ingest`; chunk insert trigger | transitions; job creation check |
| One active version per document | partial unique index | activation supersedes the previous one |
| Current version belongs to the document | composite FK | – |
| Versions immutable, never deleted | trigger | new content ⇒ new version |
| Approval history preserved | append-only trigger | decisions insert rows |
| Episode stored once | unique `(source_id, external_id)`, `canonical_url`, `reference_url` | – |
| Agent access default deny | – (no rule = no row) | `decide` / `retrievable_chunks` |
| `is_allowed` consistent with level | generated column | – |
| Who may approve or activate | – | `knowledge.approve` |

## Seed data (migration `0004_kms_seed`)

| Seed | Values |
|---|---|
| Permission | `knowledge.approve` → super_admin, owner |
| Agents | OWNER, LEARNING, COACHING, PLATFORM, SALES: all **inactive**, ceiling **public**, no access rules |
| Sources (all `pending_review`) | website; Founder Voice Guide PDF (internal); Podcast Episodes Catalog PDF (internal, 125 episodes); canonical show *The Dr. Sarah Hensley Show (The Love Doc Podcast)*; YouTube channel; Podbay, Castbox, Captivate, Audible and Podcast Addict, each pointing at the canonical show |

* Every insert is `ON CONFLICT DO NOTHING` on a natural key, so re-running never duplicates or
  overwrites rows.
* Flags in the source metadata:
  * `url_needs_verification` on the show URL, spelled `the-lov-doc-podcast` exactly as in the Voice Guide;
  * `url_scope: "episode"` and `needs_show_level_url` on Captivate, Audible and Podcast Addict, whose
    supplied URLs point at single episodes;
  * `tracking_removed` on Audible, whose tracking query was stripped.
* No episode documents are seeded. They are registered from the catalog in a later stage.
* Suggested `external_id` convention: `s<season>e<episode>`. The catalog mixes numbering styles,
  for example "E17" and "Episode 52, Season 2", so the convention must be confirmed before import.

## Retrieval contract for later stages

1. The RAG layer asks Qdrant for the nearest points. A payload filter may pre-narrow the search, for
   example by allowed collection or `document_id`.
2. It maps the hits to `knowledge_chunks.id` (through `qdrant_point_id`).
3. It calls `authorize_chunk_ids(session, agent_id, ids)`, which re-applies every rule in PostgreSQL.
4. Only the chunks returned there may reach the model or the user. Chunk text comes from PostgreSQL,
   not from the Qdrant payload.
