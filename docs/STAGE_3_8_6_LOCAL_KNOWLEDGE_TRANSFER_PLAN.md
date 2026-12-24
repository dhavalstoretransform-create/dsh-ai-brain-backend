# Stage 3.8.6: Local Knowledge Transfer Plan

**Purpose:** move approved knowledge from Neon into the local development environment, so that
the Stage 3.8.6 retrieval evaluation runs on genuine knowledge data.

**Status:** plan only. No checkpoint has been executed. Each one needs its own approval.

This document supersedes the earlier Neon-to-local copy plan, whose content it now includes.

> **Blocker:** Neon holds no record that is eligible for retrieval today (section 1.2). The
> transfer path below is ready, but checkpoint D has nothing to export until approved content
> has gone through the pipeline on Neon. Until then, the alternative in section 9 applies.

> **Owner decisions D1–D5 (2026-12-24): all PENDING.** Local ingestion of the owner PDFs is gated by
> five written owner decisions, tracked with evidence in section 1 of
> `docs/STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md`. The owner request is
> `docs/STAGE_3_8_6_OWNER_DECISION_REQUEST.md`. The "recommended" labels in this plan refer only to the
> choice of target database. They are not owner decisions.

## 1. Current environment assessment

Assessed on 24 December 2026, read-only. No credentials, passwords, keys or document content were
printed.

### 1.1 Configuration

| Item | Value |
|---|---|
| `.env` `DATABASE_URL` | Neon (`*.neon.tech`). The local scripts never use it as a write target. |
| Local PostgreSQL | Docker `dsh-ai-brain-postgres-1`, 127.0.0.1:5433; the Docker user is a superuser |
| Local Qdrant | 127.0.0.1:6333, **no collections**. The `.env` that points at Neon also points here. |
| Embedding settings | `huggingface_local`, `BAAI/bge-m3`, revision `5617a9f61b028005a4858fdac845db406aefb181`, 1024 dimensions |
| `QDRANT_COLLECTION_PREFIX` | Not set (default `dsh_kms`) |
| `RETRIEVAL_AUDIT_HMAC_KEY`, `QUERY_EMBEDDING_SERVICE_TOKEN` | Not set |
| Local file storage (`storage/`) | One 761-byte text document plus its extraction outputs (the Neon smoke-test version) |

### 1.2 Neon: knowledge availability (read-only inventory, counts only)

This ran in one `REPEATABLE READ, READ ONLY` transaction (`transaction_read_only = on`), which
was rolled back.

| Item | Neon |
|---|---|
| Migration | `0009_agent_authorization` |
| Sources | 11, all `pending_review`. None is `active`, and only an active source is retrievable. |
| Documents | 1, `registered` (no active version) |
| Document versions | 1, `approved` (not ingested or activated) |
| Chunking runs / embedding runs | 1 `current` / 1 `current` |
| Chunks | 1 |
| Indexing runs | 0 |
| Vector collections | 0 |
| **Records eligible for retrieval evaluation** | **0** |
| Agents | 5, all inactive |

### 1.3 Local databases

| Database | Migration | Content |
|---|---|---|
| `dsh_ai_brain` (dev) | `0004_kms_seed` | 10 sources (`pending_review`), 5 agents (inactive), roles and permissions; **0 users, documents, versions or chunks**; 10 MB |
| `dsh_ai_brain_test` | `0009` | Empty: the test suite resets it on every run. Not a target. |
| `dsh_ai_brain_e2e_test` | `0006` | Empty. Not a target. |
| `dsh_ai_brain_benchmark` | `0009` | **Created and migrated on 24 December 2026** under the earlier instruction to ingest locally, before this planning-only request arrived. It contains the seed rows only (sources, agents, roles). It can be kept as the target recommended in section 3, or dropped (`DROP DATABASE dsh_ai_brain_benchmark`). |

## 2. Neon data availability requirements

A document is **eligible for retrieval evaluation** only when all of these hold. They are the
same rules Stage 3.8.2 retrieval enforces.

1. Its source is `active` (approved first, then activated by a `knowledge.approve` holder).
2. The document has a `current_version_id`, and that version's status is `active`.
3. That version has one `current` chunking run, built from a successful extraction.
4. A `current` embedding run of that chunking run exists in the configured embedding space
   (provider, model, revision and dimensions as in 1.1, with input version `1`). Every
   embeddable chunk has a stored vector.
5. A `verified` indexing run of that embedding run exists in a registered vector collection for
   that space.

### Read-only inspection queries (checkpoint A)

Every query runs in one read-only transaction and selects counts, statuses, ids and
configuration only:

| Question | Query outline |
|---|---|
| Approved and active sources | `knowledge_sources` grouped by `status` |
| Documents and versions | `knowledge_documents` and `knowledge_document_versions` grouped by `status` |
| Current active versions | Documents joined to `current_version_id` where `status = 'active'` |
| Extraction records | `knowledge_extractions` for those versions, by `status` and `storage_provider` |
| Chunking runs | `knowledge_chunking_runs` by `status`, for the active versions |
| Embedding runs and model | `knowledge_embedding_runs`: `provider, model, model_revision, dimensions, space_key, input_version, status` |
| Chunks | `knowledge_chunks` per current chunking run; `chunk_type` counts |
| Stored vectors | `knowledge_chunk_embeddings` per embedding run against the run's `chunk_count`/`embedded_count` |
| Verified indexing runs | `knowledge_indexing_runs` where `status = 'verified'`, with `point_count` and `verified_count` |
| Collection configuration | `knowledge_vector_collections`: `space_key, provider, model, model_revision, dimensions, distance, normalization, input_version, config_version, status` |
| Referenced jobs | The `ingestion_jobs` named by the runs and extractions above, by `status` (none may be pending, queued or running) |
| Referenced users | The count of distinct user ids referenced (`created_by`, `approved_by`, `owner_user`, …) |
| Size | `sum(octet_length(content))` of the chunks; `sum(octet_length(vector))` of the embeddings |

The inspection script from the first inventory can be extended with these queries.

### Required relationships (foreign keys)

| Table | Depends on (must be copied first) |
|---|---|
| `knowledge_documents` | `knowledge_sources`; `knowledge_documents` (parent); `knowledge_document_versions` (current, a circular key); users |
| `knowledge_document_versions` | `knowledge_documents`; users |
| `knowledge_extractions` | `ingestion_jobs` (NOT NULL); versions; documents; sources; `website_crawl_pages` (nullable) |
| `knowledge_chunking_runs` | `ingestion_jobs` (NOT NULL); `knowledge_extractions` (NOT NULL); versions; sources |
| `knowledge_chunks` | `knowledge_chunking_runs`; versions; `knowledge_chunks` (parent) |
| `knowledge_embedding_runs` | `ingestion_jobs` (NOT NULL); `knowledge_chunking_runs` |
| `knowledge_chunk_embeddings` | `knowledge_embedding_runs`; `knowledge_chunks` |
| `knowledge_indexing_runs` | `ingestion_jobs` (NOT NULL); embedding and chunking runs; `knowledge_vector_collections` |
| `ingestion_jobs` | sources, documents, versions, collections; users (nullable); pages (nullable) |

Extracted text is stored **outside PostgreSQL**: `raw_text_key` and `normalized_text_key` point to
file storage. Retrieval needs only the chunks, which are in PostgreSQL. Extraction rows are copied
as metadata. Their files are copied only if re-chunking is wanted later (optional, section 4).

## 3. Local migration assessment

### Target: a dedicated database (recommended) or the dev database

| Option | For | Against |
|---|---|---|
| **`dsh_ai_brain_benchmark` (recommended)** | Isolated: a failure or a refresh never touches the dev database. It already exists at `0009`. Rollback is a single `DROP DATABASE`. | Settings are pointed at it per process (`DATABASE_URL` environment override). |
| `dsh_ai_brain` (as requested) | One local database | Needs a backup and a migration from `0004` to `0009` first. The transfer then mixes with dev data. |

### If `dsh_ai_brain` is chosen: migration from `0004` to `0009`

| Migration | Effect |
|---|---|
| `0005_website_crawling` | Creates 4 crawl tables and an append-only trigger |
| `0006_content_extraction` | Creates `knowledge_extractions` and its trigger; adds 3 columns and 2 check constraints to `ingestion_jobs` |
| `0007_chunking_embeddings` | Creates chunking and embedding run tables and `knowledge_chunk_embeddings`; adds 5 columns to `knowledge_chunks`; replaces one unique constraint; protective triggers |
| `0008_qdrant_indexing` | Creates `knowledge_vector_collections` and `knowledge_indexing_runs`; replaces the `ingestion_jobs` target check; no-delete triggers |
| `0009_agent_authorization` | Creates `knowledge_agent_roles` and `knowledge_retrieval_events`; guard function and trigger |

- **Missing tables today:** `knowledge_agent_roles`, `knowledge_chunk_embeddings`,
  `knowledge_chunking_runs`, `knowledge_embedding_runs`, `knowledge_extractions`,
  `knowledge_indexing_runs`, `knowledge_retrieval_events`, `knowledge_vector_collections`, and the
  4 `website_crawl_*` tables.
- **Risk: low.** Every upgrade step is additive. The only tables they alter (`ingestion_jobs`,
  `knowledge_chunks`) are empty in `dsh_ai_brain`. The same chain already runs on Neon and ran
  cleanly on the empty benchmark database.
- **Residual risks:** a local-only manual schema change would make a migration fail (it would
  roll back, because Alembic runs transactional DDL on PostgreSQL). A wrong target would mean
  Neon, which the guarded wrapper prevents.
- **Backup procedure:** see checkpoint B.

## 4. Data transfer architecture

**Method:** one script, `scripts/copy_approved_knowledge.py`, not yet written.

- **Source:** Neon, read in **one `REPEATABLE READ, READ ONLY` transaction**, so it sees one
  consistent snapshot. Every statement is a `SELECT`, and the Neon URL is never printed.
- **Target:** refused unless the host is 127.0.0.1/localhost, the database is the approved
  target, and its knowledge tables are empty.
- **Writes:** all in one local transaction, committed only after every check in section 5 passes.
- **Logs:** table names and row counts only.

### What is transferred (minimum for retrieval)

| Table | Rows | Treatment |
|---|---|---|
| `knowledge_sources` | Sources of eligible documents (plus their `canonical_source_id` chain) | As is. If seed rows with the same slug exist, ids are matched by slug (see "Identifiers"). |
| `knowledge_documents` | Eligible documents (plus parent ancestors) | As is |
| `knowledge_document_versions` | Their current (active) versions | As is |
| `knowledge_approvals` | The approval history of those versions | `actor_id` → placeholder user |
| `knowledge_extractions` | The extractions used by the copied chunking runs | Metadata only; `page_id` → NULL |
| `knowledge_chunking_runs`, `knowledge_chunks` | The current runs and their chunks | As is (content, `content_hash`, offsets, headings, pages) |
| `knowledge_embedding_runs`, `knowledge_chunk_embeddings` | The runs named by the verified indexing runs, and their vectors | As is (`vector`, `vector_sha256`) |
| `knowledge_indexing_runs` | The verified runs | As is: they record where each version is verified (see section 6) |
| `knowledge_vector_collections` | The collections of those runs | `name` gets a local prefix (section 6) |
| `ingestion_jobs` | Jobs referenced by the runs and extractions (the key is NOT NULL) | As is, with `page_id` → NULL and `requested_by_id` → placeholder. The copy aborts if one is not in a final status. |
| `users` | **One placeholder per referenced user id** | Email `copied-<8 hex of sha256(id)>@benchmark.invalid`, name "Copied User", `is_active = false`, an unusable password hash, no roles |

### Not transferred

- **Accounts and secrets:** real users, password hashes, refresh tokens, login attempts.
- **Agents and access:** agents, `knowledge_agent_roles`, `knowledge_agent_access`.
- **Audit and event history:** `audit_logs`, `knowledge_audit_logs`,
  `knowledge_retrieval_events`, job events.
- **Other data:** crawl tables, taxonomies, source references, unapproved or superseded versions,
  non-current runs, and any configuration.

### Identifiers: kept unchanged

UUIDs are kept, for three reasons:
- Gold labels in an evaluation dataset are chunk and document ids. Keeping them means a dataset
  built locally also applies to Neon.
- Qdrant point ids are derived from `space_key` and the chunk id (`indexing/points.py`), so they
  stay identical.
- The integrity checks can compare row by row with Neon.

**Exception: sources.** The seed migration already created sources with random ids. The copy
looks up each Neon source **by slug**:
- If the target holds the seed row, that row is **replaced** by the Neon row, with the same id
  as on Neon. This is safe because it has no dependents in a fresh target.
- A source missing from the target is inserted.

No other id is remapped.

### Write mechanics

- Run with `SET LOCAL session_replication_role = replica`, which needs the local superuser. The
  protective triggers (for example the insert guard on `knowledge_chunks`, and the "no update"
  guards on versions and runs) and the circular documents ↔ versions keys would otherwise refuse
  a faithful copy of rows that are already in their final state.
- Every foreign key and rule is then verified explicitly (section 5) before commit.

## 5. Data integrity and security checks

The copy runs these checks in the import transaction, before commit. Any failure rolls back
everything.

| Check | How |
|---|---|
| Source approval | Every copied source has status `active` |
| Document approval | Each copied document's `current_version_id` names a copied version with status `active`, `approval_status = 'approved'` and a non-null `approved_at` |
| Version consistency | Each version belongs to its document; exactly one `current` chunking run per version |
| Chunk ownership | Each chunk's `version_id` and `document_id` equal its chunking run's; `chunk_index` is unique per run; every `parent_chunk_id` is in the same run |
| Chunk content | `sha256(content) = content_hash` for every chunk |
| Embedding dimensions | `octet_length(vector) = 4 × dimensions`, and `dimensions` equals the run's and the collection's (1024) |
| Embedding checksums | `sha256(vector) = vector_sha256`. Stage 3.7's loader also checks for finite, unit-length vectors when indexing. |
| Embedding completeness | Embeddings per run = chunks whose type is embeddable; equals the run's `embedded_count` |
| Vector point ids | Recomputed `point_id(space_key, chunk_id)` equals `knowledge_chunks.qdrant_point_id` where it is recorded |
| Indexing run status | Every copied indexing run is `verified`, with `verified_count = point_count` |
| Collection identity | The collection's `space_key, provider, model, model_revision, dimensions, input_version` equal the embedding runs' and the configured settings |
| Referential integrity | One orphan query per foreign key (`LEFT JOIN … WHERE parent IS NULL` must return 0) |
| Completeness | Per-table row counts equal the Neon selection counts from the same snapshot |
| Duplicates | Unique ids per table, plus a check for natural keys repeated across the copy (`(run, chunk_index)`, `(document, version_number)`, source slugs) |
| Staleness | No copied run is `superseded`; no copied version is `superseded` or `archived` |
| Security | No real email, name or password hash in the target `users` table; no agent, access or role mapping rows were copied |

**Served versions without stored vectors.** If checkpoint A finds an eligible-looking version
whose embeddings are incomplete or missing, it cannot be rebuilt from stored vectors. There are two
options, and the choice is yours:
- exclude it from the transfer and record it;
- re-embed it in the local target with the existing embedder worker (same model and revision).
  This creates new embedding and indexing runs there only.

After the import, these detect missing, duplicate, stale or inconsistent records:
- `python -m scripts.evaluate_retrieval validate <dataset> --check-db` (labels that are missing,
  stale or inaccessible);
- reconcile without `repair` (Qdrant against PostgreSQL), see section 6.

## 6. Qdrant rebuilding strategy

1. **Identify the embedding space:** the `space_key` of the copied collection rows. It must equal
   `space_key_for("huggingface_local", "BAAI/bge-m3", "5617a9f6…", 1024, "1")`.
2. **Verify the model:** the embedding runs and the collection must record `BAAI/bge-m3`, revision
   `5617a9f61b028005a4858fdac845db406aefb181`, 1024 dimensions. Any difference stops the run.
3. **Reuse the existing implementation.** The vectors are already stored in PostgreSQL, so
   **nothing is re-embedded**. The Stage 3.7 indexing code reads, checks and writes them.
4. **Create the local collection.** The collection name gets a local prefix (for example
   `bench_…`), because the Neon `.env` shares this Qdrant server. A reconcile job with `repair`
   creates a missing collection (`ensure_in_index`).
5. **Rebuild the vectors:**
   - queue `POST /knowledge/vector-collections/{id}/reconcile-jobs` with `{"repair": true}`, as a
     local administrator of the target database;
   - run `python -m app.workers.indexer --once` with `DATABASE_URL` set to the local target (and
     the local Qdrant).
   - It rewrites every point of the verified runs from the stored vectors and reads them back.
6. **Verify point ids and payloads:** a second reconcile **without** `repair` must report
   0 missing, 0 mismatched and 0 unexpected points. The collection's `points_count` must equal
   the sum of `point_count` over the copied verified runs.
7. **Confirm the PostgreSQL verification:** the indexing runs stay `verified`, and the collection
   row's `qdrant_verified_at` and `last_reconciled_at` are set by the reconcile.
8. **Confirm retrieval eligibility through PostgreSQL:**
   - `serving_collection(...)` returns the copied collection;
   - `python -m scripts.evaluate_retrieval validate … --check-db` reports gold chunks as `ok`;
   - one search through the API (checkpoint G) returns copied chunks.

## 7. Agent authorization (evaluation agent)

No existing agent is activated, mapped or granted. A **dedicated evaluation agent** exists only
in the local target. Its minimum requirements follow the Stage 3.8.2 rules in
`agent_policy.authorize_agent_use`:

| Requirement | Detail |
|---|---|
| Evaluator user | One local user, created in the target by a local super administrator (`scripts/create_super_admin.py`, then the users API). Its password is typed in, never stored in `.env`. |
| Permission | The evaluator holds `knowledge.read` through one of its roles. Search refuses users without it, or without any role. |
| Agent | A new agent, for example `local_evaluation`, registered locally. It is never one of the five real agents, and its key differs from theirs. |
| Activation prerequisites | Activation by a `knowledge.approve` holder in the local target. The sensitivity ceiling must cover the documents in scope: the owner-document sources are `internal`, so the ceiling is `internal`. Activation is audited. |
| Role mapping | Exactly one mapping, agent → the evaluator's role (`knowledge_agent_roles`), with a reason ("local evaluation") |
| Retrieve access rule | One `retrieve` rule per source in scope (`knowledge_agent_access`, source level). No `full` rule and no document-level exceptions unless the benchmark needs them. |
| Source access scope | Only the sources the benchmark targets, chosen by the knowledge owner |
| Audit | Activation, mapping and rule changes write knowledge audit rows. Every evaluated query writes one `knowledge_retrieval_events` row (outcome, counts and HMAC, never the query text), so `RETRIEVAL_AUDIT_HMAC_KEY` must be set (a fresh local value). |

## 8. Execution plan and approval checkpoints

Wherever a command needs the local target, it sets the variables for that one process only:

```powershell
$env:DATABASE_URL = "postgresql+asyncpg://<user>:<password>@127.0.0.1:5433/<target>"
```

`.env` is never edited.

| | Checkpoint | Commands | Expected result | Risks | Rollback | Approval |
|---|---|---|---|---|---|---|
| **A** | Neon read-only inspection | Extended inventory script (section 2) | Counts of eligible records > 0; the model, revision and space as in 1.1; no referenced job in progress | None (read-only transaction; verified `transaction_read_only = on`) | None needed | **Done once (0 eligible). It must run again once Neon has active content.** |
| **B** | Local database backup | `docker exec dsh-ai-brain-postgres-1 pg_dump -U <user> -Fc -f /tmp/dsh_ai_brain.dump dsh_ai_brain`, then `docker cp dsh-ai-brain-postgres-1:/tmp/dsh_ai_brain.dump <backup folder outside the repo>` | A dump file whose `pg_restore -l` lists the tables | None (read-only) | Delete the file | Needed only if `dsh_ai_brain` is the target |
| **C** | Local migration to `0009` | Guarded wrapper: `python <wrapper> upgrade head`, then `current` and `check` (it refuses any host but 127.0.0.1 and any other database name) | `0009_agent_authorization (head)`; "No new upgrade operations detected" | Low (additive steps on empty tables) | `pg_restore --clean --if-exists -d dsh_ai_brain <dump>`, or for the benchmark database `DROP DATABASE` | Required. (For `dsh_ai_brain_benchmark` it is already done; see 1.3.) |
| **D** | Approved knowledge export | `python -m scripts.copy_approved_knowledge --plan` (Neon read-only selection with counts, no writes) | Per-table counts matching checkpoint A | None (read-only) | None needed | Required |
| **E** | Local import and integrity verification | `python -m scripts.copy_approved_knowledge --apply --target <target>` | All checks in section 5 pass, then commit. The summary lists per-table counts. | A failed check (the transaction rolls back, nothing written) | `DROP DATABASE` and re-run C (benchmark), or restore the B dump (dev) | Required |
| **F** | Local Qdrant rebuild | Create the local administrator; queue a reconcile with `repair`; `python -m app.workers.indexer --once`; a second reconcile without repair | Collection `bench_…` created; points = sum of `point_count`; 0 missing, mismatched or unexpected | It writes to the shared local Qdrant (isolated by the prefix) | Delete collection `bench_…` (Qdrant API) | Required |
| **G** | Evaluation agent configuration | Via the API as the local administrator: register `local_evaluation`, set the ceiling, add the retrieve rules, map the role, activate; create the evaluator user | One test search returns copied chunks with 200; the real agents are unchanged (`is_active = false`, no mappings) | Wrong scope (reviewed by the owner before activation) | Deactivate the agent and delete the rules and mapping (audited) | Required, with the owner's choice of sources and ceiling |
| **H** | Real benchmark preparation | `python -m scripts.evaluate_retrieval candidates …`; questions and labels per `STAGE_3_8_6_RETRIEVAL_EVALUATION.md` section 4; `validate --check-db` | A dataset with `synthetic: false` once the owner has reviewed it; every label `ok` | Unreviewed labels presented as real (prevented: `validated_by` is required) | Discard the draft dataset | Required, plus the owner's review |
| **I** | Stage 3.8.6 evaluation | Start the query embedding service with a local token; `python -m scripts.evaluate_retrieval run … --run-id baseline` | Report with `index_unchanged: true`, 0 unauthorized results, 0 failed queries | Results read as production performance (prevented: the report records the environment) | Delete the run folder | Required |

## 9. Blockers and the alternative

1. **No eligible content on Neon** (section 1.2). Checkpoints D to I wait until at least one
   source is active and has documents with active, verified versions. That needs the knowledge
   owner's approvals on Neon.
2. **Website pages cannot be ingested yet.** Only uploaded document versions are chunked
   (Stage 3.6 limitation). Crawled pages have no version or approval lifecycle. The realistic
   first content is the owner's documents, for which the seed provides `founder-voice-guide` and
   `podcast-episodes-catalog` (PDF, `internal`).
3. **Alternative while Neon is empty:** ingest the owner-supplied documents directly into the
   local benchmark database. This uses the existing pipeline (upload → approve → extract → chunk
   → embed → index → activate) and replaces checkpoints A, D and E. Checkpoints C, F (the
   indexing happens as part of ingestion), G, H and I stay the same. It needs the documents
   themselves and the owner's approval decisions.

## 10. Security safeguards (summary)

| Safeguard | How it holds |
|---|---|
| Neon is never written | Read-only session and transaction; `SELECT` statements only |
| No production or Neon migration | Migrations go through a guarded wrapper, local only |
| No credentials moved | Placeholder users; no tokens, hashes or configuration |
| No existing agent touched | Agents and access tables are not copied; one new local evaluation agent only |
| No existing Qdrant collection touched | There are none locally; the new collection has a local prefix |
| No content in logs or reports | Counts only; evaluation reports carry ids only |
| Content stays local | Chunk text and vectors live only in the local Docker volume. Nothing copied goes to Git (only scripts and docs do). |
| PostgreSQL stays the authority | Qdrant is rebuilt from PostgreSQL and retrieval keeps its PostgreSQL checks |

## 11. Rollback strategy (summary)

- **Benchmark database:** `DROP DATABASE dsh_ai_brain_benchmark`, plus deleting collection
  `bench_…`. Nothing else is affected.
- **Dev database:** restore the checkpoint B dump with `pg_restore --clean --if-exists`.
- **Neon:** nothing to roll back; it is never written.

## 12. Execution checklist

- [ ] A: Neon inventory shows eligible records (re-run once content is active)
- [ ] Target chosen: `dsh_ai_brain_benchmark` (recommended) or `dsh_ai_brain`
- [ ] B: backup taken (dev target only)
- [ ] C: target at `0009`, `check` clean
- [ ] D: export plan counts reviewed
- [ ] E: import committed, all integrity checks pass
- [ ] F: `bench_…` collection rebuilt, reconcile clean
- [ ] G: evaluation agent configured locally; real agents unchanged
- [ ] H: owner-reviewed dataset validated with `--check-db`
- [ ] I: baseline evaluation run recorded
