# Stage 3.7 – Qdrant Vector Indexing and Knowledge Synchronisation

Stage 3.7 copies the validated embeddings of Stage 3.6 from PostgreSQL into Qdrant, verifies
every point by reading it back, and keeps both stores in step through version changes,
re-chunking, crashes and manual drift. **PostgreSQL stays the source of truth**: Qdrant holds a
derived, rebuildable copy of vectors plus a minimal provenance payload. It holds no document text.

Stage 3.7 does **not** add search APIs, hybrid search, query embeddings, reranking, RAG, LLM
generation or agent integration. Successful indexing never activates a document version or an
agent.

Branch: `stage-3.7-qdrant-indexing`, created from the Stage 3.6 commits (`926c5a3`). Nothing in
this stage is pushed yet. Migration 0008 was applied to the Neon development database on 2026-12-23.

### Decisions taken with the owner before implementation

| Question | Decision |
|---|---|
| Version lifecycle after indexing | The worker moves the version along the existing path `approved → ingestion_pending → processing → indexed`. A version that is already `indexed` or `active` is left unchanged. Nothing is activated automatically. |
| Activation | A separate endpoint, `POST /knowledge/documents/{doc}/versions/{ver}/activate`. It needs `knowledge.approve` and a verified indexing run for the version's current chunking run. |
| Old points | Kept until an explicit cleanup job (`knowledge.approve`). Cleanup is allowed only once the replacement is verified in the same collection. |
| Triggering | A manual indexing endpoint, plus an `index: true` flag on chunking and embedding requests that chains indexing after embedding. |

## 1. Architecture

```
embedding run (3.6, PostgreSQL)
        │  indexing job (manual, or chained by index=true)
        ▼
IndexingWorker ──► register collection (PostgreSQL) ──► create / verify collection (Qdrant)
        │
        ├─ per batch: load + validate from PostgreSQL ─► upsert (wait=true) ─► read back + compare
        │             ─► fenced progress commit
        ▼
fenced finish: supersede previous verified run · mark run verified · record point IDs on chunks
               · version → indexed · complete job · audit

CleanupWorker    (deletion jobs): delete one run's points, allowed by the supersession policy
ReconcileWorker  (reindex jobs):  compare PostgreSQL with one collection; optional repair/delete
```

| Layer | Module |
|---|---|
| Qdrant adapter (the only code importing `qdrant_client` for indexing) | `app/integrations/qdrant/index.py` (`QdrantVectorIndex`, `map_error`) |
| Interface | `app/modules/vector_store/base.py` (`VectorIndex`, `VectorStoreError`, `VectorRecord`, `StoredPoint`, `CollectionSpec`, `CollectionInfo`) |
| Collection naming, registry, compatibility | `app/modules/indexing/collections.py` |
| Point IDs, payload, vector validation | `app/modules/indexing/points.py` |
| Loading and checking points from PostgreSQL | `app/modules/indexing/loader.py` |
| Indexability and cleanup rules | `app/modules/indexing/policy.py` |
| Workers | `app/modules/indexing/worker.py`; entry point `python -m app.workers.indexer` |
| Requests, runs, collections, activation | `app/modules/indexing/service.py`, `app/api/v1/endpoints/knowledge_indexing.py` |
| Tables | `app/modules/indexing/models.py`; migration `0008_qdrant_indexing` |

Business services never call Qdrant directly. They depend on the `VectorIndex` protocol, and the
adapter translates every client error into a `VectorStoreError` with a stable code.

Reused from earlier stages:
- the PostgreSQL job queue and `LeasedJobWorker` (claims, leases, heartbeats, fenced commits, retries);
- the job-control helpers (`ingestion.control`);
- `knowledge.set_pipeline_status` and `knowledge.activate_version`;
- the audit log;
- the existing chunk columns `indexing_status`, `qdrant_collection`, `qdrant_point_id`, `embedding_model` and `indexed_at`.

No Redis and no Celery.

## 2. Collection strategy

**One collection per embedding space.** A space is a Stage 3.6 `space_key`
(`provider:model[:revision12]:dims:in<version>`). Vectors of different models, revisions,
dimensions or input formats are never mixed in one collection.

- Name: `{QDRANT_COLLECTION_PREFIX}_{model-slug}_{dims}_{sha256(space_key)[:12]}`, for example
  `dsh_kms_bge-m3_1024_3f1a…`. The server derives it; clients can never name a collection.
- `QDRANT_COLLECTION_PREFIX` (default `dsh_kms`) separates environments that share one Qdrant
  server. Prefixes starting with `test` are refused in production. Tests use `test_kms_<hex>`.
- Configuration: one unnamed dense vector, `size = dimensions`, distance **Cosine**, HNSW defaults.
- Qdrant collection `metadata` records `managed_by = dsh-ai-brain`, the space key, provider,
  model, revision, dimensions, distance, normalisation, input version and config version.
- Keyword payload indexes: `source_id`, `document_id`, `version_id`, `chunk_id` and
  `embedding_run_id`. They are created idempotently.
- Registry row: `knowledge_vector_collections` (name and space key unique). It is created on first
  use; a race between two workers is resolved by the unique constraint.

**Never silently recreated.** On every job the worker reads the live collection and checks its
dimensions, distance, `managed_by` and identity metadata against the registry row. Any difference
fails the job with `collection_incompatible`, and nothing is written or deleted. A registered
collection that is *missing* in Qdrant is created again empty: the job records a warning event
and the audit action `vector_collection.recreated_missing`. Its points are then rewritten from
PostgreSQL.

## 3. Space mapping

| PostgreSQL | Qdrant |
|---|---|
| `knowledge_embedding_runs.space_key` | one collection (registry row ↔ collection metadata) |
| `knowledge_chunk_embeddings` row (one chunk, one space) | one point |
| `knowledge_indexing_runs` row (embedding run × collection) | the set of that run's points |
| `knowledge_chunks.qdrant_collection / qdrant_point_id / indexing_status / indexed_at` | where the chunk's latest verified point lives |

## 4. Point IDs

`point_id = uuid5(POINT_NAMESPACE, f"{space_key}|{chunk_id}")`, with the fixed namespace
`6f1c7d0e-3b52-4d8e-9a61-2c4b8f0d9e17`.

- Deterministic: a retried, taken-over or repeated job overwrites the same points, so it never
  creates duplicates.
- One point per chunk and space. A new chunking run has new chunk IDs, so its points never
  overwrite the points of the run that is still serving.
- Never chosen by a client.

## 5. Payload (version 1)

```json
{
  "payload_version": 1,
  "source_id": "…", "document_id": "…", "version_id": "…", "extraction_id": "…",
  "chunking_run_id": "…", "embedding_run_id": "…", "chunk_id": "…",
  "chunk_index": 3, "chunk_type": "child",
  "heading_path": ["Guide", "Next Steps"],
  "page_start": 2, "page_end": 2, "language": "en",
  "content_sha256": "…", "input_sha256": "…", "vector_sha256": "…",
  "space_key": "…", "model": "BAAI/bge-m3", "model_revision": "5617a9f6…"
}
```

- **No text**: no chunk content, embedding input, titles, URLs, notes or sensitivity labels.
  Headings are capped at 10 entries of 200 characters each.
- The payload exists for provenance and verification. **Payload filters are not an
  authorisation boundary**: Stage 3.8 must re-check every hit in PostgreSQL with
  `knowledge.access.authorize_chunk_ids`.

## 6. Vector validation

Before anything is sent to Qdrant, every vector is checked against PostgreSQL. Invalid data is
never repaired.

| Check | Failure code |
|---|---|
| Packed length = `dimensions × 4` bytes | `vector_dimension_mismatch` |
| SHA-256 of the packed bytes = `vector_sha256` | `vector_checksum_mismatch` |
| All values finite (no NaN or infinity) | `vector_not_finite` |
| L2 norm within 1e-4 of 1 | `vector_not_normalized` |
| Chunk content matches `content_hash` | `chunk_integrity_failed` |
| Embedding, chunk, chunking run and version belong together | `relationship_mismatch` |

A rejected point fails the job permanently, writes the audit action `indexing.point_rejected` (chunk ID
and code only) and marks the indexing run `failed`. The version stays where it was.

**Read-back verification.** After each upsert (`wait=true`), the worker retrieves the batch with
vectors and payloads:
- the payload must equal the expected payload exactly;
- every vector component must be within 1e-5 of the expected value (Qdrant re-normalises cosine vectors, so the stored floats can differ in the last bits).

Mismatched or missing points get one more upsert. If they still differ, the job fails with
`verification_failed` (retryable). A job never succeeds just because an upsert returned.

## 7. Indexing lifecycle

`knowledge_indexing_runs.status`:

```
indexing ──► verified ──► superseded ──► deleting ──► deleted
    │            └──────────────────────► deleting
    └──► failed ─────────────────────────► deleting

superseded ──► indexing   (Stage 3.8.2: its chunking configuration was chosen again)
```

| Status | Meaning |
|---|---|
| `indexing` | A job is writing points (or the job ended before finishing; reconciliation lists it as stale). |
| `verified` | Every point has been read back and matches. At most one verified run per version and collection (partial unique index). |
| `superseded` | A newer verified run of the same version and collection replaced it. Its points remain until cleanup. Since Stage 3.8.2 it can be indexed again (`superseded → indexing`, re-verifying its existing points) when its chunking configuration is chosen again. A `deleting` run is still refused (`indexing_run_busy`). |
| `failed` | Ended permanently. Partial points may remain until cleanup. |
| `deleting` / `deleted` | A cleanup job is removing, or has removed and verified the removal of, the run's points. |

Rows of `knowledge_indexing_runs` and `knowledge_vector_collections` can never be deleted
(database triggers). History is kept.

When a run becomes verified, in one fenced transaction:
1. the version's previous verified run in that collection becomes `superseded`;
2. this run becomes `verified`;
3. its chunks get `indexing_status = indexed`, the collection name, point ID, model and `indexed_at`;
4. the version moves to `indexed`, if it is `approved`, `failed`, `ingestion_pending` or `processing`;
5. the job completes, and `indexing.completed` is audited.

## 8. Worker

`python -m app.workers.indexer [--once]` runs three `LeasedJobWorker`s concurrently on the
PostgreSQL queue:

| Worker | Job type | Work |
|---|---|---|
| `IndexingWorker` | `indexing` | Index one embedding run (sections 6–7). |
| `CleanupWorker` | `deletion` | Delete one indexing run's points in batches, verify that they are gone, mark the run `deleted` and its chunks `deleted`, audit `indexing.points_deleted`. |
| `ReconcileWorker` | `reindex` | Compare one collection with PostgreSQL (section 10). |

The indexing job runs these steps:
1. Load and re-check the embedding run. It must belong to the job's version and be the current embedding run of the current chunking run of an eligible version.
2. Count the embeddings and check `INDEXING_MAX_POINTS_PER_JOB`.
3. Register and ensure the collection.
4. Create or take over the indexing run, as a fenced commit.
5. Process batches of `INDEXING_BATCH_SIZE` points, each followed by a fenced progress commit. A cancelled job or a lost lease stops here.
6. Finish, as a fenced commit.

Re-indexing an already verified run checks the points first and upserts only those that are
missing or differ (re-verification). The run keeps serving meanwhile.

Only one active job of each kind per version is allowed: indexing, cleanup. Reconciliation allows one active job per collection. Both
are enforced by partial unique indexes.

Logs contain identifiers, codes, counts and timings only. They never contain chunk text, vectors, payload values or
credentials.

## 9. Retry and recovery

| Situation | Behaviour |
|---|---|
| Transient Qdrant error (unreachable, timeout, 5xx) | Retried in the job with exponential backoff, up to `INDEXING_MAX_ATTEMPTS` times. The job is then failed and re-queued by the queue with backoff, up to the job's `max_retries`. The run stays `indexing` with `last_error_code`. |
| Permanent Qdrant error (401/403, 400/422, incompatible collection) | The job fails at once and the run becomes `failed`. |
| Crash after an upsert, before the finish | The lease expires and another worker takes the job over. The deterministic IDs make the repeated upserts overwrite the same points, and verification runs again. Tested by killing a worker mid-job. |
| Cancellation or a lost lease | The next fenced commit raises `LeaseLost`, and nothing more is recorded. The run stays `indexing` and is eligible for cleanup once the job has ended. |
| Partial upsert | Read-back finds the missing points, then one repair upsert follows. If points are still missing, the job fails with `verification_failed` (retryable). |
| Registered collection deleted by hand | The next indexing job, or a reconciliation with `repair`, recreates it empty and rewrites the points. This is audited. |

## 10. Reconciliation

`POST /knowledge/vector-collections/{id}/reconcile-jobs` with `{repair, delete_unexpected}`.
The job scrolls the whole collection (payload fields only, no vectors) and compares it with the
expected points of every indexing run in that collection.

| Finding | Report only | `repair: true` | `delete_unexpected: true` (approve) |
|---|---|---|---|
| Missing point (verified or superseded run) | counted and sampled | rewritten from PostgreSQL | — |
| Checksum or provenance mismatch | counted and sampled | rewritten | — |
| Unexpected point (no run accounts for it) | counted and sampled | never deleted | deleted |
| Point of a `deleted`/`deleting` run | counted | — | deleted |
| Points of a failed or incomplete run | counted | — | — (use cleanup) |
| Points of superseded runs or versions | counted | — | — (use cleanup) |
| Stale `indexing`/`deleting` runs whose job ended | listed | — | — |
| Collection missing | reported | recreated empty and rewritten | — |
| Collection incompatible | reported; nothing is touched | — | — |

The summary, with up to 20 sample IDs per category, is stored in `reconcile_summary` and
`last_reconciled_at` and is audited as `vector_collection.reconciled`. Unexpected points are never
deleted automatically: deletion needs `delete_unexpected`, requested (or started and retried) by
a `knowledge.approve` holder. Points of verified or superseded runs are never deleted by
reconciliation.

## 11. Version replacement and supersession policy

Re-chunking a version (new chunking run → new embedding run → new indexing run):
- the old chunking run becomes `superseded` in PostgreSQL as soon as the new run exists;
- the old indexing run keeps its points and stays `verified` until the new run is verified, then it becomes `superseded`. Since Stage 3.8.2 the old chunks stay retrievable until that moment (see below);
- cleanup of the old run is refused until then.

A new document version (v2 replaces the active v1):
- v2 is indexed into the same collection (same space) while v1 stays active;
- v1's points cannot be cleaned up while v1 is active, or while v2 is indexed but not yet activated;
- once a `knowledge.approve` holder activates v2, v1 becomes `superseded`, and its run may be cleaned up, because the current version has a verified run in the same collection.

`policy.cleanup_refusal` summarises the rule. Cleanup is allowed for:
- `failed` runs;
- `indexing` runs whose job has ended;
- `superseded` runs;
- verified runs of a superseded version, only after the document's current version is verified in the same collection;
- verified runs of archived or rejected versions or documents.

Cleanup is refused for the run serving the current chunks.

**Retrieval rule (revised in Stage 3.8.2).** Stage 3.7 required the chunk's chunking run to be
`current`, which left a version with nothing retrievable between re-chunking and the new run's
verification. Stage 3.8.2 replaces that condition: a chunk is retrievable only if it is embedded
in a **verified indexing run** of its version and chunking run (optionally in a given collection),
in addition to every other access condition. Chunks of a superseded run are excluded as soon as
the replacing run is verified, even while their points still exist in Qdrant. See
`STAGE_3_8_2_RETRIEVAL_FOUNDATIONS.md`.

## 12. API

All routes need `knowledge.manage`. Cleanup, reconciliation with `delete_unexpected`, and
activation also need `knowledge.approve`. Request bodies reject unknown fields (`422`). No response contains vectors or payload values.

| Method | Path | Purpose |
|---|---|---|
| POST | `/knowledge/embedding-runs/{id}/indexing-jobs` | queue indexing (`start`, `priority`) |
| POST | `/knowledge/indexing-runs/{id}/cleanup-jobs` | queue cleanup (approve; policy checked) |
| POST | `/knowledge/vector-collections/{id}/reconcile-jobs` | queue reconciliation (`repair`, `delete_unexpected`) |
| POST | `/knowledge/documents/{doc}/versions/{ver}/activate` | manual activation (approve; verified run required) |
| GET / GET / GET / POST | `/knowledge/{indexing,cleanup,reconcile}-jobs`, `/{id}`, `/{id}/events`, `/{id}/{start\|cancel\|retry}` | job control |
| GET | `/knowledge/indexing-runs`, `/knowledge/indexing-runs/{id}` | runs (filters: version, embedding run, collection, status) |
| GET | `/knowledge/vector-collections`, `/{id}`, `/{id}/stats` | registry; live point counts (read-only Qdrant call with a time limit; `503` if Qdrant is down) |

Chunking (`POST …/chunking-jobs`) and embedding (`POST …/embedding-jobs`) accept `index: true`,
which needs `embed: true` on chunking requests.

## 13. Security

- **Endpoint trust** (settings validation):
  - plain `http` is accepted only for a Qdrant on this machine (`localhost`, `127.0.0.1`, `::1`), or outside production for a single-label Docker service name;
  - every other host needs `https` and `QDRANT_API_KEY`. Public or untrusted endpoints are refused at startup.
- The API key comes from the environment only. It is never logged, returned or stored, and the
  logging filter redacts it. A `qdrant_unauthorized` error message contains no key.
- Clients cannot choose collection names, point IDs or payloads. Every ID in a request names a
  PostgreSQL row that is checked, and an indexing job cannot index another version's embedding run.
- No raw vectors are exposed through any API. No text is copied into Qdrant.
- Qdrant payload filters are not an authorisation boundary. PostgreSQL decides what an agent may
  retrieve.
- Destructive operations are explicit and need approval: cleanup, and `delete_unexpected`.
  Collections are never deleted or recreated over existing data.
- Migrations are never run at startup. The `0008` downgrade refuses while any indexing history exists.

## 14. Deployment

1. Apply migration `0008_qdrant_indexing` with Alembic. It is never run automatically, and on Neon only after approval.
2. Set `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_PREFIX` (one per environment) and, optionally,
   `INDEXING_*` (see `.env.example`).
3. Run `python -m app.workers.indexer` next to the chunker and embedder (one or more processes;
   claims use `SKIP LOCKED`).
4. Index existing embedding runs with `POST /knowledge/embedding-runs/{id}/indexing-jobs`, then
   activate versions manually.

| Setting | Default | Meaning |
|---|---|---|
| `QDRANT_COLLECTION_PREFIX` | `dsh_kms` | collection name prefix (≤ 30 chars) |
| `INDEXING_BATCH_SIZE` | 128 | points per upsert or verify request |
| `INDEXING_QDRANT_TIMEOUT_SECONDS` | 30 | per Qdrant request |
| `INDEXING_MAX_ATTEMPTS` | 3 | in-job attempts for transient errors |
| `INDEXING_MAX_POINTS_PER_JOB` | 200000 | refuse larger runs |
| `INDEXING_LEASE_SECONDS` / `INDEXING_POLL_SECONDS` | 300 / 5 | queue lease and idle poll |

## 15. Backup and restore

Qdrant is a derived store. Losing it loses no knowledge.
- **Rebuild**: for each collection, run a reconciliation with `repair: true`. This recreates a missing
  collection and rewrites every point of verified and superseded runs from PostgreSQL. Indexing
  jobs for current embedding runs re-verify as well.
- **Qdrant snapshots** (optional, faster for large collections): restore the snapshot, then run a
  reconciliation to detect and repair drift since the snapshot.
- **PostgreSQL restore** to an earlier point: reconcile every collection. Points newer than the
  restored state appear as `unexpected` and can be removed with `delete_unexpected`.

## 16. Stage 3.8 handoff

Stage 3.8 (search and retrieval) can rely on these guarantees:
- Every verified point's payload carries `chunk_id`, `version_id`, `document_id`, `source_id` and
  `embedding_run_id`. These are keyword-indexed and can be used as pre-filters for efficiency only.
- Every hit must be re-checked with `knowledge.access.authorize_chunk_ids(session, agent_id,
  chunk_ids, collection_id=...)`. Only active, approved versions, chunks of a verified indexing run
  (Stage 3.8.2) and agent access rules pass.
- Query embeddings must use the same space as the collection: provider, model, revision,
  dimensions and input format. `knowledge_vector_collections` gives that space for each collection.
- Superseded points can still exist until cleanup. The PostgreSQL re-check removes them.

## 17. Tests

All tests run against the local Docker PostgreSQL (`*_test` database) and the local Qdrant, with
per-test `test_kms_…` prefixes that are deleted afterwards. Neon is never used.

- `tests/unit/test_indexing.py` (38): point IDs, vector validation, payload contents and caps,
  read-back comparison, collection names, compatibility checks, run transitions, error mapping,
  Qdrant endpoint and prefix settings.
- `tests/integration/test_qdrant_indexing.py` (25): end to end with real Qdrant; idempotent
  repeat; crash after upsert with lease takeover; cancellation; transient, persistent-timeout,
  unreachable and bad-credential errors; NaN, non-normalised and checksum-mismatched vectors;
  an incompatible existing collection is left untouched; partial upsert then recovery; cross-version
  isolation; permissions; chaining with `embed + index`; superseded chunking runs; re-chunk
  supersession and cleanup; v1 → v2 replacement and activation; retrieval tightening;
  reconciliation report, repair and approved deletion; missing collection recreation; superseded
  points never deleted by reconciliation; history cannot be deleted.
- `tests/integration/test_knowledge_indexing_api.py` (5): routes, 401 and 403, approve-only actions,
  strict bodies, 404 and 409, no vectors in responses, stats, activation, `index` flag chaining.
- `tests/integration/test_knowledge_migrations.py`: the 0008 upgrade, downgrade, and refusal while history exists.

## 18. Limitations

- One dense vector per point. No sparse or hybrid vectors, no named vectors.
- Reconciliation compares payload checksums, not vector values: a vector altered in Qdrant while its
  payload stays intact is caught only by re-indexing, which reads vectors back.
- Collection retirement (`status = retired`) is recorded in the schema, but there is no endpoint
  for it yet.
- Crawled website pages are not indexed: they have no version or approval lifecycle (Stage 3.6 limitation).
- Large runs are bounded by `INDEXING_MAX_POINTS_PER_JOB`. There is no sharding or multi-node
  Qdrant configuration yet.
- `knowledge_chunks` records one collection per chunk, the latest verified run. Indexing the same
  chunks into a second space updates those columns. The run tables hold the full mapping.
