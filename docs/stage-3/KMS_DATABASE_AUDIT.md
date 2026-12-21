# Stage 3.1 – Knowledge Management System: Repository and Database Audit

Status: written before any Stage 3.1 code was changed, as the spec requires.
Audited commit: `c02714e` (branch `stage-2-authentication`), working tree clean.
Baseline test run before any change: **127 passed** (`REQUIRE_SERVICES=1 pytest`, local Docker
PostgreSQL `*_test` database and local Qdrant).

---

## Phase A – Repository inspection

### Architecture

* FastAPI modular monolith. Modules live under `app/modules/<name>/`. The app factory is in `app/main.py`.
* Settings come from pydantic-settings in `app/core/config.py` (`APP_ENV`, `DATABASE_URL`, `QDRANT_URL`,
  `QDRANT_API_KEY`, `STORAGE_PROVIDER="local"`, `EMBEDDING_*`). Secrets are `SecretStr`.
* SQLAlchemy 2.1 async with asyncpg (`app/database/session.py`). There is one `AsyncSession` per request, and
  services own the transaction boundaries (`transaction()`).
* `app/database/base.py`:
  * `Base` has a constraint naming convention (`pk_`, `fk_`, `uq_`, `ck_`, `ix_`) and
    `eager_defaults`.
  * It also provides `UUIDPrimaryKeyMixin` (uuid4 `id`) and `TimestampMixin` (`created_at`/`updated_at`,
    `timestamptz`, `server_default now()`).
* `app/database/registry.py` imports every model module so Alembic sees the full metadata.
* Alembic uses an async env. The URL comes from settings, never from `alembic.ini`, and `compare_type=True`.
  Migrations never run at application startup.

### Existing tables (from migrations `0001_auth_schema` and `0002_seed_roles_permissions`)

| Table | Purpose | FKs |
|---|---|---|
| `users` | accounts; lowercase-email CHECK; deactivated, never deleted | – |
| `roles` | `super_admin`, `owner`, `admin`, `coach`, `member` (`is_system`) | – |
| `permissions` | 10 codes (format CHECK `a.b`) | – |
| `user_roles` | user ↔ role | user CASCADE, role RESTRICT, granted_by SET NULL |
| `role_permissions` | role ↔ permission | both CASCADE |
| `refresh_tokens` | hashed rotating refresh tokens | user CASCADE, replaced_by SET NULL |
| `login_attempts` | failed-login rate limiting | – |
| `audit_logs` | auth/user audit trail (`event_type`, actor, target, ip, details JSONB) | actor/target SET NULL |

Migration head: **`0002_seed_roles_permissions`**. Neon (development) is at the same head, as verified
earlier in this session. Local Docker main and test databases are also at that head.

### Conventions to follow

* Status-like columns are `String(n)` with a `CHECK ... IN (...)` built from a Python `StrEnum`
  (`RevocationReason` in `authentication/models.py`). PostgreSQL ENUM types are not used anywhere.
* JSONB columns use `server_default '{}'`. Timestamps are always `DateTime(timezone=True)`.
* FK `ondelete` is always explicit. History rows use `SET NULL` for actors.
* Seed migrations copy data literally and do not import app code (`0002` docstring).
* Every error response goes through `AppError` subclasses (`app/core/exceptions.py`).

### Placeholders already present (docstring-only packages)

| Package | Docstring intent | Stage 3.1 use |
|---|---|---|
| `app/modules/knowledge/` | "Knowledge sources …: metadata, ownership and access scopes" | KMS models and services go here |
| `app/modules/ingestion/` | ingestion pipeline | `ingestion_jobs` and `ingestion_job_events` models and service go here |
| `app/modules/rag`, `embeddings`, `conversation` | later stages | untouched |
| `app/modules/agents/registry.py` | in-memory `AgentConfig`/`AgentRegistry` (instructions, tools, collections, roles) | linked, not replaced |
| `app/modules/vector_store/base.py` | `VectorStore` protocol; search requires `allowed_collections` | untouched; referenced by design |
| `app/integrations/storage/base.py` | `FileStorage` protocol (save/read/delete), **no implementation** | versions store a provider plus a key only |
| `app/integrations/qdrant/client.py` | `QdrantConnection` (ping/close) | untouched |

## Phase B – Stage 2 audit (authentication, RBAC, migrations)

### Authentication (reused as is)

* `get_current_user` validates the JWT. It then loads the user, their roles and their permissions from the
  database on every request, and checks that the session family is still active. The result is an
  `AuthenticatedUser` with `has_permission()` and `has_role()`.
* `require_permission(*codes)` is the standard guard. Roles are data, and code checks permission codes.
* Stage 3.1 adds **no endpoints**. The KMS service functions take the `AuthenticatedUser` and check
  permissions themselves, so a future router cannot skip the check by forgetting a dependency.

### RBAC (reused, extended by one permission)

| Permission | super_admin | owner | admin | coach | member |
|---|---|---|---|---|---|
| `knowledge.read` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `knowledge.manage` | ✓ | ✓ | ✓ | – | – |
| `agents.manage` | ✓ | ✓ | ✓ | – | – |

Gap: the spec requires approval before content can be activated. With the current permissions,
anyone who can register content (`knowledge.manage`, which includes admin) could also approve it.
**Resolution:** add `knowledge.approve`, seeded for `super_admin` and `owner` only, in a new data
migration. Roles stay data; nothing is hardcoded by role name. The owner can grant it to admin later
through the existing roles API. Assigning it to admin is listed as an owner decision.

### Migrations

* `0001` is hand-reviewed and additive. `0002` is a literal data seed.
* Both stay untouched. New work is `0003` (schema) and `0004` (seed), both additive.
* `alembic check` was clean against Neon before this stage.

### Test infrastructure findings

* `tests/helpers.py::reset_database` runs `TRUNCATE users, … CASCADE`. **Any new table with an FK to
  `users` is truncated along with it.** All KMS tables reference `users` (actor columns), directly or
  through a parent, so every API test wipes the KMS tables, seeded rows included, in the local `*_test`
  database only.
  * Consequence: KMS tests must create their own fixtures.
  * The seed tests re-run the seed migration (downgrade to `0003`, then upgrade to head) instead of
    assuming seeded rows exist.
* Tests refuse any database that is not on localhost or whose name does not end in `_test`. That guard
  is kept. Migration and downgrade tests therefore only ever touch the local test database.

## Phase C – Existing architecture vs. proposed KMS design

| Spec item | Existing piece | Decision |
|---|---|---|
| Authentication / RBAC | Stage 2 | Reuse. Add the `knowledge.approve` permission only. |
| `knowledge_audit_logs` | `audit_logs` (auth-shaped: `event_type`, `target_user_id`, `details`) | **New table as specified.** Reasons: the spec names its columns (`entity_type`, `entity_id`, `old_values`, `new_values`); entity-scoped history lookups need an `(entity_type, entity_id)` index; and changing `audit_logs` would mean altering a Stage 2 table. The redaction rule (`_FORBIDDEN_DETAIL_KEYS`) is reused and extended to text-content keys. Trade-off: two audit tables. Documented in the design doc. |
| `knowledge_agents` | in-memory `AgentRegistry` (behaviour: instructions, tools) | **Complementary, not a duplicate.** The table holds what must be data: knowledge access rules, the sensitivity ceiling, and the active flag. The registry keeps behaviour. Link: `knowledge_agents.registry_key` matches `AgentConfig.key`. |
| Files for versions | `FileStorage` protocol, no implementation | Versions store `storage_provider` and `storage_key`, plus a format CHECK (relative key, no `..`, no leading `/`, no scheme), mime type, size and SHA-256. No file handling in this stage. |
| Chunks vs. Qdrant | `VectorStore` protocol and Qdrant client | Chunks keep their text and `qdrant_point_id`. Vectors stay in Qdrant. The backend re-checks access in PostgreSQL before returning content (Qdrant filters are not the security boundary). |
| Ingestion | placeholder module | Job and event tables plus a status-transition service. No crawling, transcription, embedding or Qdrant writes. |

## Phase D – Design decisions that the spec left open (finalised in `KMS_DATABASE_DESIGN.md`)

1. **Lifecycle placement.** The spec's lifecycle (DISCOVERED → … → ACTIVE, plus REJECTED, FAILED and
   ARCHIVED) is mostly about content, and content is versioned.
   * A *document* carries a coarse status: `discovered`, `registered`, `active`, `archived`.
   * Each *version* carries the full pipeline status (`registered` … `active`, `rejected`, `failed`,
     `superseded`, `archived`) plus a separate `approval_status`.
   * A CHECK ties the two together: no ingestion, indexed or active status without approval. This is
     what makes "only approved versions can become active" a database rule and not only a service rule.
   * `DISCOVERED` lives only on documents: something known to exist (for example, an episode in the catalog)
     with no content captured yet.
   * `superseded` is added to the version lifecycle so the spec rule "chunks of superseded versions must not
     be retrieved" has a status to test against.
2. **`is_allowed` ambiguity.** The spec asks both for `access_level` (deny/metadata/retrieve/full) and an
   `is_allowed` field. Two independent columns could contradict each other (`deny` + `true`).
   **Resolution:** `is_allowed` is a *generated* column, `access_level <> 'deny'`, so it can never disagree.
3. **Precedence.** For a given agent and document:
   * Steps that only cut access down, applied in this order: the agent is inactive → deny; content not
     retrievable (source, document or version not active) → deny; document sensitivity above the agent's
     ceiling → deny.
   * Then the rule lookup: a document-level rule wins over a source-level rule, and no rule at all means
     deny (default deny).
   * Finally, `restricted` documents additionally need an explicit document-level grant, which a source
     rule never supplies.
   * Expired rules are ignored.
4. **Sensitivity levels.** `public`, `internal`, `confidential`, `restricted`. Documents default to
   `internal`. Agents get a `max_sensitivity_level` ceiling, seeded as `public`.
5. **Episode de-duplication.**
   * One canonical *document* per episode.
   * Each platform URL is a `knowledge_source_references` row pointing at that document, with a globally
     unique `reference_url` (exact match; normalisation is a later-stage service), unique `(source_id, external_id)`, and at most one `is_canonical`
     reference per document.
   * Distribution-platform *sources* point at the canonical podcast source through `canonical_source_id`.
6. **Immutability.**
   * Database triggers reject UPDATEs of content-defining version columns and any DELETE of versions.
   * Approvals, ingestion events and knowledge audit rows are append-only (UPDATE/DELETE are rejected).
   * Chunk content columns are immutable.
   * TRUNCATE (used only by the local test reset) is not blocked. See the security doc.

## Phase E – Conflicts and how they are resolved

| # | Conflict | Resolution |
|---|---|---|
| E1 | Spec lists `knowledge_audit_logs`, while `audit_logs` already exists | New table; `audit_logs` not changed (Phase C). |
| E2 | `knowledge_agents` vs. the in-memory agent registry | Linked by `registry_key`, with distinct responsibilities. No duplicate model of behaviour. |
| E3 | Spec agent codes are upper case (`OWNER`); registry keys are lower case | `agent_code` upper case (format CHECK); `registry_key` lower case (registry's own pattern). |
| E4 | `is_allowed` vs. `access_level` | Generated column (Phase D2). |
| E5 | One lifecycle list vs. versioned content | Split between document and version (Phase D1). |
| E6 | Approval needs a separate authority from registration | New `knowledge.approve` permission (Phase B). |
| E7 | `reset_database` TRUNCATE CASCADE empties KMS tables | Tests build their own data; seed tests re-run the seed migration. Test helpers unchanged. |
| E8 | No object storage implementation | Storage *references* only, validated by CHECKs; no file I/O. |
| E9 | Spec seed URLs for Captivate, Podcast Addict and Audible are **episode-level**, not show-level | Seeded as given, with `metadata.url_scope = "episode"`. Audible tracking parameters stripped. The owner must supply show-level URLs. |
| E10 | The canonical podcast page in the Voice Guide PDF is spelled `the-lov-doc-podcast` (possible typo) | Seeded exactly as written, with `metadata.url_needs_verification = true`. Not corrected by guesswork. |
| E11 | `DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` was supplied but is not in spec §4's source list | Not seeded. Listed for owner decision. |
| E12 | Episode numbering in the catalog is inconsistent ("E17" vs. "Episode 52, Season 2") | `external_id` convention documented for later ingestion; nothing derived from it now. |

## Missing functionality (intentionally out of scope for 3.1)

* Admin REST endpoints for the KMS. Service functions exist and enforce permissions; routers come in a later stage.
* A file storage implementation, crawling, transcription, extraction, chunking, embeddings, Qdrant writes,
  workers and queues.
* A retrieval API. The access-resolution query exists and is tested; the RAG endpoint does not.

## Security considerations carried into the design

* No credentials in code, docs, logs or seed data. Seed data contains only public URLs.
* Default deny for agents. Agents are seeded **inactive** with a `public` ceiling and no access rules.
* Approval is a database-checked precondition for activation. Approval history is append-only.
* Knowledge audit rows never store document or chunk text. Redaction covers `content`, `text`,
  `extracted_text`, `chunk_text`, `transcript` and all Stage 2 forbidden keys.
* Source content is data, never instructions. No column is ever interpreted as executable or as a
  prompt directive; this is recorded as a rule for future ingestion.
* Storage keys are validated against path traversal, absolute paths and URL schemes.
