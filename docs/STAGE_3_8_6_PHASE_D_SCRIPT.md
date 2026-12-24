# Stage 3.8.6 – Phase D Script: Extraction, Chunking and Embeddings

Current status: **Phase D COMPLETE: run 4 SUCCEEDED on 2026-12-24 (18:03:31–18:04:24).** Both approved PDFs are
extracted, chunked and embedded in the local benchmark database: 2 extractions, 171 chunks (170 embeddable) and
170 vectors, all independently verified. **Nothing is indexed in Qdrant**, and no document is activated
(that is Phase E). Record: [Execution record: run 4](#execution-record-run-4-2026-12-24-success).

Earlier status (kept as history): run 3 INTERRUPTED on 2026-12-24 (probable Ctrl+C, unconfirmed); run 4
(`--continue`) not yet executed; only the voice guide's embedding was missing.

- Run 3 (`--continue`):
  - reused both extractions and the catalog chunking;
  - chunked the voice guide (4 chunks);
  - embedded the catalog (167 vectors).

  The script was then interrupted before the voice guide's embedding. Record:
  [Execution record: run 3](#execution-record-run-3-2026-12-24-interrupted).
- The script now:
  - accepts completed embeddings in `--continue`;
  - reports INTERRUPTED and unexpected errors with their type;
  - writes one timestamped report per invocation.

  See [Fix after run 3](#fix-after-run-3-embedding-continuation-interruption-handling-timestamped-reports).
- Run 4 ran only with explicit permission.

Earlier status (kept as history): run 2 FAILED on 2026-12-24 at a script check (script bug, fixed since); run 3
(`--continue`) not yet executed; no embeddings existed yet.

- Run 2 (`--resume-queued`) extracted both PDFs and chunked the catalog (167 chunks). It then stopped because the
  script expected status `succeeded` for a chunking run, which records `current`. The stored data passes every
  check. Record: [Execution record: run 2](#execution-record-run-2-2026-12-24-failed).
- The script's status checks are fixed, and it gained `--continue` to finish without re-creating completed work
  (see [Fix after run 2](#fix-after-run-2-run-status-checks-and---continue)).
- Run 3 ran only with explicit permission.

Earlier status (kept as history): run 1 FAILED on 2026-12-24 (application bug, fixed since); run 2 not yet
executed.

- Run 1 stopped at the first extraction: the extractor worker crashed before claiming its job. Nothing was
  extracted, chunked or embedded. The full record is in [Execution record: run 1](#execution-record-run-1-2026-12-24-failed).
- The cause, missing ORM model registration in three worker entry points, is fixed in the application code. A
  regression test was added (see [Fix after run 1](#fix-after-run-1-worker-model-registration)).
- The script gained `--resume-queued` to reuse the job run 1 left queued, instead of creating a second one (see
  [Queued-job recovery](#queued-job-recovery---resume-queued)).
- Run 2 ran only with explicit permission.

History: the status at preparation time was "prepared and tested; not executed". The database was not modified
during preparation (read-only snapshots before and after were identical).

Scope: the two approved owner PDFs in `127.0.0.1:5433/dsh_ai_brain_benchmark`. The phase covers extraction,
content validation, chunking, BGE-M3 embeddings and PostgreSQL persistence. **Qdrant indexing is excluded**
(`index=false` on every job). Authorization basis: the project manager's technical authorization (2026-12-24).
This is not owner approval, and D1–D5 remain pending.

## Files (outside the repository, next to the launcher)

| File | Size | SHA-256 prefix | Purpose |
|---|---|---|---|
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_process.py` | 70,613 B | `27f646966b0740c7` | The Phase D script: `--resume-queued`, `--continue` with embeddings, interruption handling, timestamped reports (current) |
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_tests.py` | 54,664 B | `62d1ad8744792544` | Safety and failure-handling tests (no database, Docker, network, model or API; imports the app's status enums) (current) |
| `%LOCALAPPDATA%\dsh-benchmark\reports\phase_d_<run id>.json` / `.md` | | | One report pair per invocation since run 4 preparation; never overwritten |
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_report_2026-12-24_run1_FAILED.json` / `.md` | 4,873 B / 721 B | | Copy of run 1's sanitized report, kept as evidence |
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_report_2026-12-24_run2_FAILED.json` / `.md` | 6,127 B / 1,346 B | | Copy of run 2's sanitized report, kept as evidence |
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_report_2026-12-24_run3_INTERRUPTED.md` | 2,320 B | | Run 3's report, **reconstructed** (see the run 3 record); its JSON was lost |
| `%LOCALAPPDATA%\dsh-benchmark\phase_d_report_2026-12-24_1746_REFUSED.json` / `.md` | 328 B / 454 B | | The launch at 17:46:03, refused at preflight |

Superseded versions:

- used for run 1: `phase_d_process.py` 39,842 B `a18605bd726ecab9`; `phase_d_tests.py` 14,059 B `eefa808b6607538e`;
- used for run 2: `phase_d_process.py` 47,906 B `1f6b2848f55f1890`; `phase_d_tests.py` 23,956 B `b616ca235b5a1c34`;
- used for run 3: `phase_d_process.py` 57,783 B `d5303084c9acfeef`; `phase_d_tests.py` 36,025 B `6559590c96e2e77b`.

Until run 3, `phase_d_report.json` / `.md` held only the latest invocation's report, and each invocation
overwrote it; this is how run 3's report was lost. The current script no longer writes those two files: they
still hold the 17:46:03 refused launch. Every invocation now writes its own pair under `reports\`.

The script keeps private paths and operator-only logic out of the repository, like the launcher and the upload
script. Check the hash before running.

## Command

Run it in a fresh PowerShell, not a terminal running your own development server:

```powershell
$PY = "D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe"
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_d_process.py" --preflight-only   # read-only checks, writes a report
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_d_process.py"                    # full Phase D (prompts for login)
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_d_process.py" --resume-queued    # run 2: reuse run 1's queued job
& $PY -I "$env:LOCALAPPDATA\dsh-benchmark\phase_d_process.py" --continue         # run 3 / run 4: finish completed work
```

Do not press Ctrl+C while a worker runs: on Windows the script only reacts when the worker exits. Do not start
a second copy while one is running: it is refused (port 8001 is busy).

Any other argument, or `--resume-queued` together with `--continue`, is refused before any check runs (exit 3).

Tests (run them from the folder holding both files):

```powershell
cd "$env:LOCALAPPDATA\dsh-benchmark"; & $PY -I phase_d_tests.py
```

## Execution sequence

1. **Read-only preflight.** It refuses with exit 3 and changes nothing if any check fails:
   - no inherited `DATABASE_URL`, `PG*`, `QDRANT_*`, `STORAGE_LOCAL_ROOT` or `EMBEDDING_*` overrides;
   - the launcher hash is `c0840291ec3b6a45`, and the secrets file is present;
   - the pinned BGE-M3 revision `5617a9f6…` is in the local Hugging Face cache, with all 8 required files and
     intact weights (downloads stay disabled; the launcher forces `EMBEDDING_ALLOW_DOWNLOAD=false` and offline
     mode);
   - PostgreSQL and Qdrant containers bound only to `127.0.0.1` (5433; 6333/6334);
   - port 8001 free, and no `bench_run.py` process already running;
   - the database is at `0009_agent_authorization`, with exactly 2 documents and 2 versions: version 1,
     approved, not activated, the expected SHA-256 and source slug, and warnings `[]` /
     `["pdf_active_content:JS"]`;
   - **not already processed:** 0 extractions, chunking runs, chunks, embedding runs, embeddings, ingestion jobs,
     indexing runs and vector collections. The single exception is `--resume-queued`, which accepts exactly
     one never-started extraction job (conditions below);
   - no Qdrant collections.

   A full **before snapshot** is then taken: table counts, plus checksums of agents, sources, roles and
   permissions, versions, documents and users, and the Qdrant collections.
2. **Start the API** through `bench_run.py api` (127.0.0.1:8001). The log must show the benchmark target line,
   no `REFUSED`, no `neon` and no stored secret.
3. **Log in** with a hidden prompt (`getpass`). The access token is held in memory and refreshed through
   `/auth/refresh` after 10 minutes.
4. **Resolve IDs through the API.** No IDs are hard-coded: documents are matched by `original_filename`, then the
   source slug, the single version, `approved`, not activated, the content hash, the warnings and the stored
   file are checked. The result must equal the database preflight's IDs.
5. **Extraction:** one `POST …/versions/{v}/extractions` per version, then `bench_run.py extractor -- --once` per
   job. Validation, from read-only database queries:
   - job `succeeded`; one extraction row with the right document and version;
   - input SHA-256 equals the approved file;
   - pages 2 and 78; no empty pages; no quality errors;
   - storage provider `local`; raw, normalized and metadata output files exist under `storage/benchmark` and
     their SHA-256 matches the recorded hash (paths that leave `storage/benchmark` are refused).
6. **Chunking:** one `POST …/chunking-jobs` per version with `embed=false, index=false`, then
   `chunker -- --once` per job.
   - The recorded configuration must equal the fixed rules **before any embedding is requested**: target 500,
     max 700, min 100, overlap 75, overlap ratio 0.2. The chunker never overlaps across sections.
   - Then: chunk rows equal `chunk_count` (1 to 5,000); every `content_hash` equals the SHA-256 of the content
     (computed inside PostgreSQL, so no text leaves the database); no non-section chunk over 700 tokens; page
     ranges within the document; document and version IDs match; nothing marked indexed.
7. **Embedding:** one `POST /chunking-runs/{run}/embedding-jobs` per run with `index=false`, then
   `embedder -- --once` per job.
   - The run must record: provider `huggingface_local`, model `BAAI/bge-m3`, revision `5617a9f6…`, 1,024
     dimensions, `l2` normalization (cosine similarity equals the dot product).
   - Counts: run `chunk_count` equals the embeddable chunks, embedded plus reused equals the count, and there
     are 0 failed batches.
   - Every stored vector: 4,096 bytes; `vector_sha256` matches the bytes; all values finite; norm within 0.001
     of 1.0; belongs to a chunk of that chunking run and version.
8. **Cleanup and diff:** log out; stop only the processes the script started (Ctrl+Break to its own process
   group, then kill after 45 s); take the **after snapshot**.
   - Only these tables may change: `ingestion_jobs`, `ingestion_job_events`, `knowledge_extractions`,
     `knowledge_chunking_runs`, `knowledge_chunks`, `knowledge_embedding_runs`, `knowledge_chunk_embeddings`,
     `knowledge_audit_logs`, `audit_logs`, `refresh_tokens`, `login_attempts`.
   - Any other change makes the result FAILED: sources, agents, roles or permissions, versions (which includes
     activation), documents, users, agent rules, vector collections, the Alembic revision or Qdrant.
9. **Sanitized report:** `phase_d_report.json` and `phase_d_report.md` next to the script. They contain the result,
   the stage reached, any failure, IDs, counts, statuses, durations, the model identity, norm range and the
   snapshot changes. They contain no document text, e-mail, password, token or secret. Worker and API logs stay
   in a temporary folder whose path the report names.

## Failure handling

Results and exit codes, in the current script:

| Result | Exit | Meaning |
|---|---|---|
| SUCCESS / PREFLIGHT_OK | 0 | Everything passed |
| FAILED | 1 | A check or step failed (`Refused`), or an unexpected error occurred; its exception type and a sanitized message are recorded |
| INTERRUPTED | 2 | Ctrl+C (`KeyboardInterrupt`), during the preflight, at the login prompt or during processing |
| REFUSED | 3 | An argument or preflight check refused; nothing changed |

- An unexpected exception is never reported as a refusal. Before run 4, an unexpected exception left the
  default REFUSED with no message, which is what run 3's report showed.
- API communication failures (connection refused or reset, timeouts, broken or non-JSON responses) are FAILED,
  with the exception type and the endpoint (IDs removed).
- A worker exiting with a non-zero code, or the API process dying, is FAILED.
- **No automatic retries.** Each job is requested once, and each worker runs `--once` exactly once per job. A job
  ending `failed` or `cancelled`, or not finishing within 60 s after its worker exits, stops the run.
- **Worker timeouts:** extractor and chunker 15 min, embedder 60 min. A worker that exceeds its limit is stopped,
  and the run fails.
- **A queued job left by a crashed worker** is not reused silently. The preflight refuses and points at
  `--resume-queued`, which reuses it only if every condition holds.
- **Partial state is kept, not undone.** For example, extraction rows from a first document stay if the second
  fails. Because the preflight refuses when processed rows exist, a re-run needs an explicit decision (no silent
  repeat).
- Logout, stopping processes and the after-snapshot run in `finally`, so they also happen after a failure.
  - Ctrl+C is ignored while cleanup runs, and the previous handler is restored afterwards.
  - Each cleanup step records its own error instead of skipping the rest.
  - Only processes this script started are stopped. Any other `bench_run.py` process still running afterwards
    is counted in the report, never killed.

## Security controls

- Every process goes through the guarded launcher, which enforces the `.env` block, no inherited variables, fixed
  settings, the read-only database preflight and settings identity. The script never opens `.env`.
- Credentials: the password is read only through `getpass` and never placed in arguments, files or logs. Tokens
  are held in memory only. The secrets file is read only to scan logs for leaks, and values are never printed.
- Database checks use `docker exec psql` with the container's own user, inside `BEGIN READ ONLY … ROLLBACK`.
- The Qdrant check is a read-only `GET /collections` on 127.0.0.1. The API key is sent only as a header and
  never printed.
- No document text is printed. Chunk hashes are computed inside PostgreSQL, and vectors are checked as numbers
  only.
- No source, agent, role, permission or version state is changed by Phase D, and the snapshot diff enforces this.

## Required local dependencies

- The project venv (`venv\Scripts\python.exe`), the standard library only for the script, and PowerShell (to
  list processes).
- Docker, with `dsh-ai-brain-postgres-1` and `dsh-ai-brain-qdrant-1` running.
- `%LOCALAPPDATA%\dsh-benchmark\bench_run.py` (`c0840291…`) and `bench-secrets.json`.
- BGE-M3 revision `5617a9f61b028005a4858fdac845db406aefb181` in `~\.cache\huggingface\hub`. Present: the weights
  are 2,271,145,830 B and all 8 files were checked.

## Verification during preparation (actually executed)

- `phase_d_tests.py`: **69/69 passed**. The tests cover:
  - environment refusals;
  - the launcher hash;
  - model cache checks;
  - chunk configuration refusals;
  - vector checks (unit length, NaN, hash, length, byte order);
  - snapshot diff refusals (agents, sources, roles, versions, documents, users, Qdrant, collections, rules,
    Alembic);
  - log scanning;
  - commands free of credentials;
  - storage path traversal;
  - the stop-on-failure and no-retry sequence (extraction failure, chunk configuration mismatch, cancelled
    embedding);
  - ID resolution refusals;
  - login handling.
- The script's read-only preflight functions were called against the real environment, and all passed:
  - clean environment; launcher `c0840291…`; model cache complete; containers on loopback only;
  - port 8001 free; no `bench_run.py` process;
  - database ready, with both versions resolved; Qdrant has no collections; snapshot built (42 keys).
- The database and Qdrant snapshots before and after preparation were identical.

## Execution record: run 1 (2026-12-24, FAILED)

Recorded as it happened; this record is not rewritten by later runs.

- **Run by:** the project manager, in their own terminal, with `phase_d_process.py` `a18605bd…` (no flags).
  Started 17:14:13, finished 17:15:41. Exit 1.
- **Preflight:** passed. API started on 127.0.0.1:8001, login succeeded, IDs resolved through the API and equal
  to the database's.
- **Result:** `FAILED (stage reached: extraction:DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf)`.
  Failure: `extraction: job ended 'queued' (None); not retried`.
- **What happened:**
  - The script created extraction job **`c856ca7a-19b8-4ef3-8a93-87e54bc8e5cb`** (text_extraction, catalog version
    `77399894-9c77-4bad-82fb-9f5ac22a0faa`) and ran `bench_run.py extractor -- --once`.
  - The worker log showed the correct benchmark target line, then a crash while claiming the job
    (`app/modules/ingestion/worker.py` `claim` → `service.start_job` → `session.flush`):
    `sqlalchemy.exc.NoReferencedTableError: Foreign key associated with column 'ingestion_jobs.collection_id'
    could not find table 'knowledge_vector_collections'`.
  - The claim transaction rolled back, so the job stayed `queued` with `retry_count` 0.
  - The script stopped as designed: no retry, no further jobs. It logged out and stopped its processes (none left
    running).
- **Database changes** (after-snapshot against the before-snapshot; all in allowed tables, so the diff passed):

  | Table | Before → after | What |
  |---|---|---|
  | `ingestion_jobs` | 0 → 1 | job `c856ca7a…`, `queued`, never started |
  | `ingestion_job_events` | 0 → 1 | its `created` event (→ `queued`) |
  | `knowledge_audit_logs` | 10 → 11 | `extraction_job.created` |
  | `audit_logs` | 8 → 10 | login and logout |
  | `refresh_tokens` | 2 → 3 | the run's session, revoked at logout |

  Unchanged: agents, sources, roles and permissions, documents, versions (no activation), users, extractions,
  chunking runs, chunks, embedding runs, embeddings, indexing runs, vector collections, the Alembic revision.
  Qdrant has no collections.
- **Root cause:** a pre-existing application bug from Stage 3.7 (commit `094b451`). The worker entry points
  `app/workers/extractor.py`, `chunker.py` and `crawler.py` did not import `app.database.registry`. A worker
  process does not load the API routers, so not every ORM model was registered, and SQLAlchemy could not resolve
  cross-module foreign keys at the first flush. The existing tests did not catch it because the test process
  imports the whole application.
- **Reproduction:** each worker module was imported in a fresh process and `Base.metadata.sorted_tables` was
  resolved:
  - `extractor` failed (`ingestion_jobs.collection_id`);
  - `chunker` failed (same);
  - `crawler` failed (`knowledge_chunks.chunking_run_id` → `knowledge_chunking_runs`);
  - `embedder` (30 tables), `indexer` (30) and `query_embedder` (no models) resolved;
  - `extractor` plus `import app.database.registry` resolved (33 tables).

## Fix after run 1: worker model registration

- `app/workers/extractor.py`, `app/workers/chunker.py`, `app/workers/crawler.py`: added
  `import app.database.registry  # noqa: F401`. The embedder, indexer and query embedder already resolve and
  were not changed.
- `app/database/registry.py`: docstring only. It now says the worker entry points import it, and why.
- Regression test `tests/unit/test_worker_model_registry.py` (10 tests):
  - every worker entry point (extractor, chunker, crawler, embedder, indexer, query embedder) is imported in a
    fresh interpreter (`-I`, empty working directory, no database, PostgreSQL or Qdrant variables, no settings
    built, no connection). The test checks that every registered foreign key resolves to its target table, and
    that `configure_mappers()` and `sorted_tables` succeed;
  - extractor, chunker and crawler must register exactly the same tables as `app.database.registry`;
  - negative control: importing `app.modules.ingestion.models` alone must report the unresolved
    `knowledge_vector_collections` foreign key (the run 1 failure).
- Verified (actually executed):
  - with the fix, 10/10 pass;
  - with the three worker changes temporarily reverted, 6 fail (both checks for each of the three workers) and
    4 pass. The fix was then reapplied;
  - full suite through the isolated runner, which never opens `.env`: **1958 passed, 3 skipped** in 465 s (Phase B baseline: 1948 passed, 3 skipped; the difference is the 10 new tests). The skips are the POSIX-only sandbox limit test and the two opt-in model tests.

## Queued-job recovery (`--resume-queued`)

Run 1 left job `c856ca7a…` queued. Without the flag, the preflight refuses (`jobs: 1`) and points at the flag.
With it, the job is reused only if **every** condition holds. The conditions are checked twice: in the
database, read-only, at preflight; then through the application API after login (`GET /knowledge/extraction-jobs`,
`…/{id}`, `…/{id}/events`, `GET /knowledge/extractions`). Both checks must name the same job and version.

- it is the only ingestion job of any type (no conflicting job);
- type `text_extraction`; status `queued`; `retry_count` 0;
- never started: no `started_at`, `finished_at`, `heartbeat_at`, `worker_id`, `lease_expires_at`,
  `next_retry_at`, `error_code` or `error_message`; progress 0; its history is exactly one `created` event
  (→ `queued`), and there are no events for other jobs;
- it belongs to one of the two approved benchmark versions, and to that version's document;
- no extraction records exist, and no chunking, embedding, indexing or collection rows.

If any condition fails, the script refuses (exit 3 at preflight, or a stop at stage `resume` after login,
before anything is requested) and lists every failed condition. When accepted:

- no second job is created for that version;
- its extraction runs first, because the worker claims the oldest queued job;
- the voice guide gets its own new job afterwards, as in the original sequence;
- the report records the reused job ID.

A failed, cancelled, running or partly processed job is never resumed, and nothing is retried automatically.

Verified (actually executed; no login, no workers, no processing):

- `phase_d_tests.py`: **115/115 passed**, the original 69 plus 46 for resume. They cover:
  - acceptance of the never-started job, in database and API form;
  - a refusal for each condition (running, failed, cancelled, pending, wrong type, retried, started, finished,
    worker set, lease, heartbeat, retry scheduled, error, progress, other version, document mismatch, second
    job, extraction rows, extra history, no history, events of other jobs, chunks present, no job at all);
  - every failed condition named in the refusal;
  - the sequence creating no job for the resumed version and processing it first;
  - a failed resumed job stopping everything with no job created;
  - the API verification making GET requests only;
  - API/database disagreement;
  - unknown arguments refused.
- Against the real benchmark database, read-only:
  - `--preflight-only --resume-queued` passed and identified job `c856ca7a-19b8-4ef3-8a93-87e54bc8e5cb` (catalog)
    as meeting every resume condition (database side);
  - `--preflight-only` without the flag was refused with `jobs: 1`, pointing at `--resume-queued`;
  - a read-only snapshot afterwards was identical to the snapshot taken after run 1 (no change at all).
- The API side of the check is covered by the tests, but runs live only during run 2, because it needs the
  administrator login.

Run 2 readiness (2026-12-24, read-only, before handing the command to the project manager):

- script `1f6b2848…`, tests `b616ca23…` (115/115 passed again), launcher `c0840291…`;
- the registry import is present in all three workers;
- `--preflight-only --resume-queued` passed and found job `c856ca7a…`.

## Execution record: run 2 (2026-12-24, FAILED)

Recorded as it happened; this record is not rewritten by later runs.

- **Run by:** the project manager, in their own terminal, with `phase_d_process.py` `1f6b2848…` and
  `--resume-queued`. Started 17:33:44, finished 17:34:40. Exit 1.
- **Preflight and resume:** passed. Job `c856ca7a…` was verified in the database and through the API, and reused
  (no duplicate job).
- **Result:** `FAILED (stage reached: chunking:DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf)`.
  Failure: `chunking: DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf: status or ids wrong`.
- **What succeeded** (re-checked independently, read-only):
  - catalog extraction `213abb74-1fc3-46c9-a933-638fb447af76` (job `c856ca7a…`, retry 0): 78 pages, 307,142
    characters, 47,958 words, no empty pages, no quality warnings, output hashes verified;
  - voice guide extraction `efac9712-cde2-4fe0-94e1-afd341380aa9` (new job `edf2020c-2bcc-48f3-96d4-cd2b047874c3`):
    2 pages, 6,100 characters, 864 words, no empty pages, no quality warnings, output hashes verified;
  - catalog chunking run `4b447eb3-e8f8-43a3-b44e-ab790784769a` (job `0eabc9c5-f0bd-442d-b08b-40ca9b025843`):
    - 167 chunks (all `text`, all embeddable, no parents), 78,148 tokens, chunk sizes 109–695 tokens, no warnings;
    - recorded configuration equal to the fixed rules (500/700/100, overlap 75, ratio 0.2, BGE-M3 tokenizer at
      the pinned revision);
    - every chunk passed the hash, ID and page-range checks, and none is marked indexed.
- **What did not happen:** voice guide chunking, any embedding, any indexing.
- **Cause:** a bug in the Phase D script, not in the application or the data. `validate_chunking` required
  `status = 'succeeded'`, but chunking and embedding runs record `RunStatus` `current` / `superseded`
  (`succeeded` is a job and extraction status). `validate_embedding` had the same mistake. The unit tests used
  stand-in values and did not catch it.
- **Database changes** (after-snapshot against the before-snapshot; all in allowed tables, so the diff passed):

  | Table | Before → after |
  |---|---|
  | `ingestion_jobs` | 1 → 3 (all `succeeded`) |
  | `ingestion_job_events` | 1 → 9 |
  | `knowledge_extractions` | 0 → 2 |
  | `knowledge_chunking_runs` | 0 → 1 |
  | `knowledge_chunks` | 0 → 167 |
  | `knowledge_audit_logs` | 11 → 16 |
  | `audit_logs` | 10 → 12 (login, logout) |
  | `refresh_tokens` | 3 → 4 (revoked at logout) |

  Unchanged:
  - agents, sources (both still `pending_review`), roles and permissions, documents, users;
  - versions: both still `approved`, not activated;
  - 0 embedding runs, 0 embeddings, 0 indexing runs, no vector collections, no Qdrant collections.

  The API log is clean, and no processes were left running.

## Fix after run 2: run status checks and `--continue`

- **Status checks:**
  - chunking and embedding runs must be `current` (`RUN_CURRENT`, equal to the app's `RunStatus.CURRENT`), and
    `superseded` or anything else is refused;
  - extraction rows and jobs still require `succeeded`;
  - each refusal now names the actual status, or which IDs do not match.
- **`--continue`** finishes a run that stopped after some steps fully succeeded.
  - Conditions, checked in the database (read-only, preflight) and again through the API after login (GET
    only), which must agree:
    - every ingestion job is `succeeded`, never retried, of type text_extraction or chunking, for one of the
      two approved versions;
    - at most one extraction job, extraction, chunking job and chunking run per version, and each record
      matches its job;
    - every extraction is `succeeded` and comes from a succeeded extraction job;
    - every chunking run is `current`, not superseded, built from that version's extraction by a succeeded
      chunking job;
    - no queued, running, failed or cancelled job;
    - no embedding job, embedding run, embedding, indexing run or vector collection.
  - Otherwise it refuses and lists every reason.
  - Completed steps are never requested again: they are re-validated with the full checks, and a failure stops
    the run before any request. Only the missing steps run.
  - For the current state, run 3 will:
    - re-validate both extractions and the catalog chunking run;
    - chunk the voice guide (one new job);
    - embed both chunking runs (two new jobs, `index=false`).
- **Tests:** `phase_d_tests.py` **174/174 passed** (the earlier 115, plus 59 new). They cover:
  - the status values, taken from the application's own `RunStatus`, `ExtractionStatus` and `JobStatus` enums;
  - chunking and embedding validation accepting `current` and refusing `superseded` and `succeeded`, a foreign
    extraction and a foreign document;
  - 25 `--continue` refusal cases (unfinished, failed, cancelled or retried jobs; embedding or indexing jobs;
    foreign versions; duplicates; failed or empty extractions; superseded runs; mismatched jobs and records;
    nothing completed);
  - the sequence requesting only the missing steps and re-validating the rest;
  - a failed re-validation stopping everything before any request;
  - API verification (GET only, embedding jobs or runs present, disagreement with the database, lists longer
    than one page);
  - the preflight with and without the flag, including refusal when embeddings, embedding runs, indexing runs
    or collections exist;
  - the two flags refused together.
- **Proof the tests catch the bug:** the pre-fix script refuses a correct `current` chunking run with run 2's
  exact error, and the fixed script accepts it.
- **Against the real benchmark database** (read-only; no login, no workers):
  - `--preflight-only --continue` passed and accepted the completed work: catalog extraction and chunking,
    voice guide extraction;
  - `--preflight-only` alone was refused and pointed at `--continue`;
  - `--preflight-only --resume-queued` was refused (no queued job remains);
  - the full re-validation of both extractions and the catalog chunking run passed;
  - a snapshot afterwards was identical to the snapshot taken after run 2.

## Execution record: run 3 (2026-12-24, INTERRUPTED)

Recorded as verified; this record is not rewritten by later runs.

- **Run by:** the project manager, with `phase_d_process.py` `d5303084…` and `--continue`. Started 17:41:09,
  ended 17:45:33.
- **Preflight and continue checks:** passed, in the database and through the API.
- **Reused successfully** (re-validated, not re-created):
  - catalog extraction `213abb74…`;
  - voice guide extraction `efac9712…`;
  - catalog chunking run `4b447eb3…` (167 chunks).
- **New work completed:**
  - voice guide chunking run `fd807369-aa15-41a9-8a3a-9c9ab7b33e5a`: **4 chunks** (1 `section` parent, 3
    embeddable `text`), 1,468 tokens, chunk sizes 298–685, the fixed configuration, no warnings;
  - catalog embedding run `ec01be57-aecb-4bc8-8cb8-d3b48234c2c6`: **167 vectors**. Independently re-checked:
    - status `current`, retry 0, 0 failed batches, 167 newly embedded and 0 reused;
    - BGE-M3 at the pinned revision, 1024 dimensions, `l2`;
    - every checksum valid, all values finite, every norm 1.0;
    - model time 228.5 s on CPU.
- **Not completed:** the voice guide embedding (3 vectors). No Qdrant indexing, no document activation.
- **How it ended:**
  - the catalog embedder exited normally at 17:45:31;
  - the API log shows no job-status request after that, only the logout at 17:45:32;
  - the report showed `REFUSED` with no failure message, which means an exception outside the script's own
    checks.
- **Causes ruled out:** re-running the post-worker log scan and the full embedding validation on the same data
  passes.
- **Probable cause (UNCONFIRMED):** a Ctrl+C (`KeyboardInterrupt`) in the run 3 window while the script waited
  on the embedder; on Windows, Python acts on it only when the waited-for process exits, which matches the
  timing. No terminal output has confirmed it. Treat this as a probable explanation, not a fact.
- **Cleanup:** logout 204, 0 processes left running, and the before/after diff passed (allowed tables only).
- **Two later launches, both refused safely before any change:**
  - 17:45:03: `something is already listening on 127.0.0.1:8001` (run 3's own API);
  - 17:46:03: `already processed or jobs exist: {'embedding_runs': 1, 'embeddings': 167}`.

  The 17:46:03 launch overwrote run 3's `phase_d_report.md` / `.json`. Run 3's Markdown report was saved from
  the verification output taken before the overwrite, as `phase_d_report_2026-12-24_run3_INTERRUPTED.md`,
  marked as reconstructed. **Run 3's JSON report was lost.** From the verification, its failure was null,
  logout 204, processes left running 0.
- **Database changes** (run 3 after-snapshot against its before-snapshot):

  | Table | Before → after |
  |---|---|
  | `ingestion_jobs` | 3 → 5 (all `succeeded`, retry 0) |
  | `ingestion_job_events` | 9 → 15 |
  | `knowledge_chunking_runs` | 1 → 2 |
  | `knowledge_chunks` | 167 → 171 |
  | `knowledge_embedding_runs` | 0 → 1 |
  | `knowledge_chunk_embeddings` | 0 → 167 |
  | `knowledge_audit_logs` | 16 → 20 |
  | `audit_logs` | 12 → 14 (login, logout) |
  | `refresh_tokens` | 4 → 5 (revoked at logout) |

  Unchanged:
  - agents, sources (both still `pending_review`), roles and permissions, documents, users;
  - versions: both still `approved`, not activated;
  - 0 indexed chunks, no vector collections, no Qdrant collections.

## Fix after run 3: embedding continuation, interruption handling, timestamped reports

- **`--continue` accepts completed embedding runs.** An embedding run is accepted only if:
  - it is `current` and not superseded;
  - it belongs to that version's accepted chunking run;
  - it comes from a succeeded embedding job, never retried;
  - provider `huggingface_local`, model `BAAI/bge-m3`, the pinned revision, 1024 dimensions, `l2`.

  Every vector is then re-validated:
  - the vector count equals the run's count, and there are no failed batches;
  - checksums are valid, all values are finite, and every vector has exactly 1024 values and unit norm;
  - each vector points at an existing, non-`section` chunk of that chunking run and version, and no chunk has
    two vectors.

  Superseded, failed, incomplete or inconsistent runs are refused. So is "everything already complete".
- **Order of checks:**
  - at preflight (read-only, before login), every completed step is re-validated with the full checks,
    including all vectors;
  - after login, the API must agree;
  - the run then re-validates everything again **before its first request**;
  - only the missing steps are requested, and existing embeddings are never re-created.
- **Interruption handling:**
  - the SUCCESS / FAILED / INTERRUPTED / REFUSED results are listed under Failure handling;
  - API communication failures, non-zero worker exits and API process death are handled;
  - cleanup is robust (Ctrl+C ignored during cleanup, per-step errors recorded, only the script's own processes
    stopped);
  - error messages are sanitized (stored secrets, e-mail addresses, bearer tokens and URL credentials removed;
    300 characters at most).
- **Reports:**
  - each invocation writes `reports\phase_d_<YYYYMMDD-HHMMSS>-<random>.json` and `.md`;
  - files are opened in exclusive mode, so a report is never overwritten (a clash gets a `-2` suffix);
  - contents: run ID, mode, start and finish times, result and exit code, environment verification, existing
    work reused, new jobs created, per-document results, cleanup, job statuses afterwards, database changes,
    error type, stage and message;
  - no document text, e-mail, password, token or secret;
  - existing reports were left untouched.
- **Tests:** `phase_d_tests.py` **244/244 passed** (the earlier tests plus 71 new; 173 before, after
  adapting the four "embeddings exist" refusals to the new rule). They cover:
  - embedding validation: current accepted; refusals for superseded (the app's `RunStatus.SUPERSEDED`),
    superseded_at, model, revision, missing revision, dimensions, provider, normalization, failed batches,
    incomplete run, inconsistent counts, foreign chunking run or version, checksum, non-finite value, norm,
    vector length, recorded dimensions, foreign/missing/section chunk, duplicate chunk;
  - continue with embeddings: the run 3 state accepted (database and API forms), 15 refusal cases;
  - existing embeddings reused, only the missing embedding scheduled, everything re-validated before the first
    request, a failing existing embedding stopping before any request;
  - API failures (`URLError`, `ConnectionResetError`, `TimeoutError`), non-zero worker exit, dead API process,
    `stop_all` continuing after a failure;
  - `main()` endings: SUCCESS, FAILED (`Refused`), INTERRUPTED (`KeyboardInterrupt`), FAILED with
    `RuntimeError` and `KeyError` (never REFUSED), REFUSED, Ctrl+C during the preflight and at the login prompt,
    after-snapshot failure;
  - cleanup after failure and interruption, SIGINT handler restored, no password or e-mail in reports;
  - one report pair per invocation, no overwrite with the same run ID, unique run IDs, sanitization.

  Job and run statuses in the tests come from the application's `JobStatus` and `RunStatus` enums.
- **Against the real benchmark database** (read-only; no login, no workers):
  - `--preflight-only --continue` passed. It accepted catalog extraction, chunking and embedding, and voice guide
    extraction and chunking, with all 167 vectors re-validated;
  - `--preflight-only` alone was refused and pointed at `--continue`;
  - both wrote their own timestamped reports;
  - a snapshot afterwards was identical to the snapshot taken after run 3.
- No application code changed in this fix. The backend suite was run again through the isolated runner:
  **1958 passed, 3 skipped**, the same as after the run 1 fix.

## Execution record: run 4 (2026-12-24, SUCCESS)

- **Run by:** the project manager, with `phase_d_process.py` `27f64696…` and `--continue`. Started 18:03:31,
  finished 18:04:24. Exit 0.
- **Report:** `reports\phase_d_20261224-180331-cb7faa.json` / `.md` (sanitized; no e-mail or secret in it).
  Logs: `%TEMP%\bench_phase_d_fvez439m` (API and embedder logs clean: no traceback, no `neon`, no `REFUSED`).
- **Checks:**
  - environment verification passed (isolation, launcher `c0840291…`, 8 model files, loopback containers, port
    free, database at 0009, no Qdrant collections);
  - the continue state was verified in the database and through the API;
  - every existing step was re-validated, including all 167 catalog vectors, before the first request.
- **Existing work reused:** both extractions, both chunking runs, and catalog embedding run `ec01be57…` (167
  vectors).
- **New work:**
  - one embedding job `ad27a4fd-19bb-4d85-a4da-fbba81d09faa` for the voice guide;
  - embedding run `69b3e859-5920-449d-8e01-29336dba978d`: 3 vectors, 3 embedded, 0 reused, 0 failed batches,
    1,474 input tokens, 17.0 s;
  - BGE-M3 at the pinned revision, 1024 dimensions, `l2`, norms 1.0.
- **Cleanup:** logout 204, 2 processes started and 0 left running, no other launcher process running.
- **Database changes** (allowed tables only; the diff passed):

  | Table | Before → after |
  |---|---|
  | `ingestion_jobs` | 5 → 6 |
  | `ingestion_job_events` | 15 → 18 |
  | `knowledge_embedding_runs` | 1 → 2 |
  | `knowledge_chunk_embeddings` | 167 → 170 |
  | `knowledge_audit_logs` | 20 → 22 |
  | `audit_logs` | 14 → 16 (login, logout) |
  | `refresh_tokens` | 5 → 6 (revoked at logout) |

- **Independent verification afterwards** (read-only; full validators on the final state):

  | Document | Pages | Chunks | Embeddable | Vectors | Norms |
  |---|---|---|---|---|---|
  | Catalog | 78 | 167 | 167 | 167 | 1.0 |
  | Voice guide | 2 | 4 (1 section parent) | 3 | 3 | 1.0 |

  - jobs: 2 text_extraction, 2 chunking, 2 embedding, all `succeeded` with retry 0;
  - both embedding runs are `current`, with 0 failed batches;
  - 0 embeddable chunks without a vector, and 0 section chunks embedded;
  - `--continue` now refuses with "every step is already complete";
  - 0 indexed chunks, 0 indexing runs, 0 vector collections, no Qdrant collections;
  - versions `9019c37e…` and `77399894…` both `approved` and not activated, and both sources still
    `pending_review`;
  - OWNER, LEARNING, COACHING, PLATFORM and SALES all inactive, with checksums of agents, sources, roles,
    versions, documents and users unchanged since the start of Phase D;
  - Alembic revision `0009_agent_authorization`.

## Limitations

- **End to end across four runs.** Runs 1–3 stopped early; each was recorded, and run 4 completed the work. Worker start-up through the launcher, token refresh during long embedding, and
  actual chunk and vector counts are only proven by the real run.
- **Embedding speed:** `EMBEDDING_DEVICE=auto` uses the GPU if one is available, otherwise the CPU. On CPU, about
  48,000 words take several minutes, and the model loads once per embedder run (two runs).
- **Windows sandbox:** extraction has a timeout and an output-size limit, but no memory or CPU limit
  (documented in the application).
- The snapshot diff compares table counts and checksums of security-relevant rows. In-place updates inside the
  allowed processing tables are expected, and are not diffed row by row.
- The token-refresh path (`/auth/refresh` with the forwarded refresh cookie) mirrors the verified logout path,
  but was not exercised live during preparation.
