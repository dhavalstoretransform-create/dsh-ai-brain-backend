# Stage 3.8.6 Phase E: Qdrant indexing plan (benchmark environment)

**Status: Phase E COMPLETE.** The run on 2026-12-24 SUCCEEDED; see the execution record in section 8. Nothing was activated.
Activation is out of scope: see [STAGE_3_8_6_ACTIVATION_ASSESSMENT.md](STAGE_3_8_6_ACTIVATION_ASSESSMENT.md).

- Git checkpoint: `966c034`.
- Phase D is complete: 170 verified embeddings (podcast catalog 167, voice guide 3), all of them L2-normalized BGE-M3 vectors with 1024 dimensions.
- Target: the local benchmark database `127.0.0.1:5433/dsh_ai_brain_benchmark` and the local Qdrant at `127.0.0.1:6333` (prefix `bench`).
- Neon, production, the development database and the repository `.env` are never used.

## 1. Files

| File | Location | Purpose |
|---|---|---|
| `phase_e_index.py` (SHA-256 `c9d2e0e3ffcfc353`, 41,287 B) | `%LOCALAPPDATA%\dsh-benchmark\` (outside the repository) | Preflight, indexing through the application API, independent verification, reconciliation, report |
| `phase_e_tests.py` (`4650cf99043abcd8`, 37,801 B) | same folder | 172 offline tests (no database, Docker, network or API) |
| `phase_d_process.py` | same folder, **unchanged** | Reused as a library. It is loaded only if its SHA-256 starts with `27f646966b0740c7` |
| `bench_run.py` | same folder, **unchanged** (`c0840291ec3b6a45`) | The benchmark launcher. It starts the `api` and `indexer` targets |
| `reports/phase_e_<run id>.json/.md` | same folder | Timestamped, sanitized reports, written with exclusive create (never overwritten) |

No repository source file, migration, test or configuration changes in Phase E.

## 2. Existing indexing implementation (Stage 3.7, inspected and reused unchanged)

- **API** (`knowledge.manage`): `POST /knowledge/embedding-runs/{run_id}/indexing-jobs` and `POST /knowledge/vector-collections/{id}/reconcile-jobs`. Job status comes from `GET /knowledge/indexing-jobs/{id}` and `GET /knowledge/reconcile-jobs/{id}`; statistics from `GET /knowledge/vector-collections/{id}/stats` (read-only).
- **Worker:** `python -m app.workers.indexer --once`, which the launcher's `indexer` target runs. Each start claims one indexing, cleanup or reconcile job.
- **Indexing job, step by step:**
  - re-checks indexability (version approved and not superseded; chunking and embedding runs current);
  - registers the collection row and creates or verifies the Qdrant collection and its keyword indexes;
  - upserts in batches of 128 and reads every point back with its vector;
  - marks the indexing run `verified` and records the point on each chunk;
  - moves the version along the pipeline path `approved → ingestion_pending → processing → indexed`. **It never activates anything.**
- **Collection:** the name is derived by the application as `bench_bge-m3_1024_dbb45fbeb309`, from the space key `huggingface_local:baai/bge-m3:5617a9f61b02:1024:in1`. The collection uses cosine distance and carries identity metadata. An existing collection is reused only if its dimensions, distance and metadata match; collections are never recreated or deleted automatically.
- **Point IDs:** `uuid5(6f1c7d0e-3b52-4d8e-9a61-2c4b8f0d9e17, "{space_key}|{chunk_id}")`. They are deterministic, so a rerun overwrites the same points instead of adding duplicates.
- **Payload, version 1:** identifiers, chunk position, headings, pages, language, hashes, model and revision. It contains no text.
- **Database constraints:** one indexing run per (embedding run, collection), and one verified run per (version, collection). A verified run requires `verified_count = point_count`.
- **Reconciliation:** with `repair=false, delete_unexpected=false` it only reads Qdrant. It records `last_reconciled_at` and `reconcile_summary` on the collection row.
- **Existing tests**, part of the 1958 passing tests: `tests/unit/test_indexing.py`, `tests/integration/test_qdrant_indexing.py` and `tests/integration/test_knowledge_indexing_api.py`. They cover end-to-end indexing without activation, reverification without duplicates, crash recovery, cancellation, transient retries, invalid credentials, incompatible collections, cross-version isolation, approval-gated deletion and manual-only activation.

## 3. Workflow (`phase_e_index.py`)

1. **Read-only preflight:**
   - no inherited `DATABASE_URL`, `PG*` or `QDRANT_*` variables;
   - launcher and library hashes match;
   - the containers are bound to `127.0.0.1` only, port 8001 is free, and no launcher process is running;
   - the database is at revision `0009`, with exactly the 2 approved, not activated versions;
   - the six Phase D jobs all succeeded with no retries, and the 2 current chunking and embedding runs are re-validated in full (all 170 vectors);
   - both sources are `pending_review`;
   - nothing is indexed yet: 0 indexing runs, 0 collection rows, 0 indexed chunks, 0 Qdrant collections;
   - a before-snapshot is taken.
2. The API is started through the launcher. The script asks for the administrator email and password at the terminal (hidden input). Document, version and embedding-run IDs are resolved through the API and must match the database.
3. **Indexing, podcast catalog then voice guide:** for each, one `POST .../indexing-jobs {"start": true}`, then one `bench_run.py indexer -- --once`. The job must succeed, and its summary must name the expected collection with 167 or 3 points verified. The indexer log must show the benchmark target line (`qdrant_prefix=bench`), must not contain "neon", and must not contain any stored secret.
4. **Independent verification**, read-only:
   - **PostgreSQL:**
     - 1 active collection row with the expected identity;
     - 2 `verified` indexing runs (167 and 3 points; 0 missing, 0 failed) for the right embedding runs;
     - 170 text chunks `indexed`, each with the recomputed point ID and the collection name;
     - the section chunk still `pending`;
     - both versions `indexed`, with approval `approved`, `activated_at` empty and not superseded.
   - **Qdrant**, through an allow-list of read endpoints for this one collection only:
     - collection: 1024 dimensions, Cosine, the application's metadata, the 5 keyword indexes, `points_count` 170, and an exact count of 170;
     - points: every point scrolled and every vector retrieved;
     - no duplicate point IDs, no chunk with two points, nothing missing, nothing unexpected, and the split 167 / 3;
     - every payload equal to one rebuilt from PostgreSQL;
     - every vector finite, 1024 values, unit norm, and within 1e-5 of the PostgreSQL vector.
5. **Reconciliation through the application:** one reconcile job (`repair=false, delete_unexpected=false`). Its summary must report 170 expected and 170 present, with 0 missing, mismatched, unexpected, deleted-but-present, incomplete or superseded points, no stale run, no repair and no deletion.
6. **API statistics:** the collection exists, with 170 points, 170 expected and 2 verified runs.
7. **Cleanup in `finally`:** logout; stop only the processes this script started (Ctrl+C is ignored during cleanup); take the after-snapshot and diff; write the report.

The script retries nothing. A failed job, a failed check or an unexpected database change stops the run with FAILED. The application's own in-job retry of transient Qdrant errors is unchanged.

Results and exit codes:

| Result | Exit code |
|---|---|
| SUCCESS / PREFLIGHT_OK | 0 |
| FAILED | 1 |
| INTERRUPTED | 2 |
| REFUSED (preflight, nothing changed) | 3 |

An unexpected exception is reported as FAILED with its type, never as a refusal.

## 4. Expected database and Qdrant changes

| Where | Change |
|---|---|
| `knowledge_vector_collections` | +1 row: `bench_bge-m3_1024_dbb45fbeb309`, active, with `qdrant_verified_at`, `last_reconciled_at` and `reconcile_summary` |
| `knowledge_indexing_runs` | +2 rows, both `verified` (167 and 3 points) |
| `ingestion_jobs` / `ingestion_job_events` | +3 jobs (2 `indexing`, 1 `reindex`) with their events |
| `knowledge_chunks` (in place) | 170 text chunks: `indexing_status='indexed'`, `qdrant_collection`, `qdrant_point_id`, `embedding_model`, `indexed_at`. The section chunk is unchanged |
| `knowledge_document_versions` (in place) | **`status` `approved` → `indexed`** for both versions, through the application's pipeline path, with `version.ingestion_pending`, `version.processing` and `version.indexed` audit rows. `approval_status` stays `approved`; `activated_at` stays empty |
| `knowledge_audit_logs` / `audit_logs` | job creation, version pipeline status, `indexing.completed` ×2, `vector_collection.reconciled`, login and logout |
| `refresh_tokens`, `login_attempts`, `users.last_login_at` | the administrator's login |
| Qdrant | 1 collection with 170 points |

**Unchanged, enforced by full-row hashes in the snapshot diff:** agents, agent roles and access rules, roles, permissions, role mappings, users (apart from the login timestamps), sources, documents, `knowledge_approvals`, extractions, chunking runs, embedding runs, embeddings, retrieval events, taxonomies and crawl tables. A version's columns are compared except `status` and `updated_at`; a chunk's columns are compared except the five indexing fields and `updated_at`. Any other difference turns a successful run into FAILED.

**Note for the record:** the version `status` change is part of the application's indexing behaviour (Stage 3.7). It is not an approval change: `approval_status`, the approval rows and the activation fields stay untouched. It does mean that the two version rows change. This is flagged here so that it can be authorized explicitly.

## 5. Security controls

- No Neon, production or development database; `.env` is never loaded. Inherited database and Qdrant variables are refused. The launcher builds the benchmark environment, and its target line is checked in every log.
- The password is read through `getpass`. It never appears in an argument, file, report or log. Tokens are kept in memory only; reports are sanitized (secrets, email addresses, bearer tokens).
- The application API is used with its normal authorization (`knowledge.manage`). There is no direct SQL write anywhere: PostgreSQL is read through `begin read only … rollback`.
- The script only reads Qdrant, through an allow-list (collection info, retrieve, scroll, count) for the one expected collection. The API key is sent only as a header.
- No activation, no source status change, no approval change, no cleanup or deletion job, and no repair or `delete_unexpected` reconciliation. The tests check all of this statically.
- Only the processes the script started are stopped; existing reports are never overwritten.

## 6. Verification before execution (2026-12-24)

- `phase_e_tests.py`: **172/172 passed** (run 3 times in a row). The tests include byte-for-byte equality with the application's own `collection_name`, `point_id` and `build_payload`, the namespace, payload version, keyword indexes and tolerances.
- `phase_d_tests.py`: 244/244 passed (the library is unchanged).
- `ruff`: clean for both new files.
- Real `--preflight-only` run: **PREFLIGHT_OK** (report `reports/phase_e_20261224-182208-e86e25.md`, 25 protected row hashes taken).
- Real `--verify-only` before indexing: FAILED as expected ("expected 1 registered collection, found 0"; report `phase_e_20261224-182238-55f79f.md`).
- An independent snapshot before and after both runs showed **no change** to the database or to Qdrant (Qdrant still has no collections).

## 7. Commands (PowerShell, after authorization)

```powershell
$PY = "D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe"
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_e_index.py" --preflight-only   # read-only
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_e_index.py"                    # indexing (prompts for login)
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_e_index.py" --verify-only      # read-only re-check afterwards
```

Close any API or worker already running from a VS Code terminal on port 8001 before the run.

## 8. Execution record (2026-12-24, run by the project manager in their own terminal)

Authorization was given explicitly for indexing, including the version status change `approved → indexed`. All three commands ran in sequence.

| Step | Run ID | Time | Result |
|---|---|---|---|
| `--preflight-only` | `20261224-182442-983caa` | 18:24:42 | PREFLIGHT_OK |
| Full run | `20261224-182446-3481e8` | 18:24:46–18:25:33 | **SUCCESS** (exit 0) |
| `--verify-only` | `20261224-182533-0a281b` | 18:25:33 | SUCCESS |

### Full run

| Document | Indexing job | Indexing run | Points (upserted / verified) | Batches | Retries | Worker |
|---|---|---|---|---|---|---|
| Podcast catalog | `3df98618-6b0f-4d22-8840-af11ba177cb8` | `0a03418c-d53d-4d3d-b2ac-ae3fecbdab78` | 167 / 167 | 2 | 0 | exit 0, 3.1 s |
| Voice guide | `7d56e5f7-5836-419d-bff1-0e6b73f88a88` | `4e3cffb0-f784-4912-b2a2-dd0a39ecff53` | 3 / 3 | 1 | 0 | exit 0, 2.3 s |

- **Collection:** `bench_bge-m3_1024_dbb45fbeb309`, with collection row `58887189-c852-48af-8490-b2b49eee8d67`.
- **Version status:** each version followed `ingestion_pending → processing → indexed`.
- **Independent verification:**
  - Qdrant collection green: 1024 dimensions, Cosine, metadata and keyword indexes as expected;
  - 170 points (167 + 3): 0 missing, 0 unexpected, 0 duplicates;
  - 170 payloads and 170 vectors compared with PostgreSQL, all equal.
- **Reconciliation** (repair and deletion off): 170 expected, 170 present; 0 missing, mismatched or unexpected.
- **API statistics:** the collection exists, with 170 points, 170 expected and 2 verified runs.
- **Cleanup:** logout returned 204. 4 processes were started and 0 left running; no launcher process remained.
- **Snapshot changes (all allowed):**

  | Item | Before → after |
  |---|---|
  | `audit_logs` | 16 → 18 |
  | `ingestion_job_events` | 18 → 29 |
  | `ingestion_jobs` | 6 → 9 |
  | `knowledge_audit_logs` | 22 → 34 |
  | `knowledge_indexing_runs` | 0 → 2 |
  | `knowledge_vector_collections` | 0 → 1 |
  | `refresh_tokens` | 6 → 7 |
  | Qdrant collections | none → the expected collection |
  | `versions_md5` | changed (version status approved → indexed) |

  The protected row hashes did not change.

### Independent check afterwards (outside the script)

- The read-only SQL, Qdrant and snapshot checks confirmed the figures above.
- **The 12 new knowledge audit rows:**
  - `indexing_job.created` ×2, `reconcile_job.created` ×1;
  - `indexing.completed` ×2, `vector_collection.reconciled` ×1;
  - `version.ingestion_pending`, `version.processing` and `version.indexed`, ×2 each.
- **Final state:**
  - versions `indexed`, approval `approved`, not activated;
  - documents `registered` with no current version;
  - sources `pending_review`;
  - all 5 agents inactive;
  - 4 approval rows, unchanged;
  - 170 text chunks indexed with 170 distinct point IDs; the section chunk still `pending`.
- No benchmark process was left running, and the reports contain no email address.

**Next:** activation is a separate decision ([STAGE_3_8_6_ACTIVATION_ASSESSMENT.md](STAGE_3_8_6_ACTIVATION_ASSESSMENT.md)), followed by phases F–J.
