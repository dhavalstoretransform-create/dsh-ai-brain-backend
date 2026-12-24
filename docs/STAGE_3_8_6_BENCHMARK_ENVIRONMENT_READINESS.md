# Stage 3.8.6: Benchmark Environment Readiness

**Status:** inspection and planning only, as of 24 December 2026. Nothing has been ingested,
approved, activated or indexed.

**Decisions taken:**
- keep the separate local database `dsh_ai_brain_benchmark` at `0009`;
- use the owner's two PDF documents as the first knowledge;
- do not use Neon.

The authoritative transfer plan for later Neon data is `STAGE_3_8_6_LOCAL_KNOWLEDGE_TRANSFER_PLAN.md`.

## 1. Documentation cleanup

`STAGE_3_8_6_NEON_TO_LOCAL_COPY_PLAN.md` was compared item by item with
`STAGE_3_8_6_LOCAL_KNOWLEDGE_TRANSFER_PLAN.md`.

| Item in the older plan | In the newer plan |
|---|---|
| Neon inventory results, read-only snapshot method, selection rules, table-by-table copy list, placeholder users, `session_replication_role` writes, integrity checks, `bench_` collection prefix, reconcile-based rebuild, evaluation agent, gates, safety table | Already present (often in more detail) |
| Option "E2": copy a real agent's definition | Deliberately superseded: the newer plan uses a new local agent only |
| Effort estimate | Not a technical or security requirement; dropped |
| **Fallback: served versions without stored vectors** (exclude, or re-embed locally) | **Was missing. Added** to section 5 of the newer plan. |
| **"Content stays local"** (Docker volume only, nothing copied goes to Git) | **Was missing. Added** to the newer plan's safeguards table. |

With those two additions nothing unique remained, so the older document was deleted. The newer
plan had no other changes, apart from its "supersedes" sentence.

## 2. Benchmark database audit (read-only)

| Check | Result |
|---|---|
| Identity | `dsh_ai_brain_benchmark` on the Docker server `dsh-ai-brain-postgres-1` (PostgreSQL 18.7), published only on **127.0.0.1:5433** |
| Migration | `0009_agent_authorization` (head) |
| KMS tables | 34 tables, the same set as the head schema; none missing |
| Seed records | 5 roles, 11 permissions, 31 role-permission grants, 10 sources, 5 agents |
| Sources | All 10 `pending_review`. `founder-voice-guide` and `podcast-episodes-catalog` are `document` / `manual_upload` / `internal`. The other 8 are website, podcast, platform and video sources. |
| Documents, versions, chunks | 0, 0, 0 |
| Users | **0**. There is no administrator yet, so nothing can be done through the API until one is created. |
| Agents | `coaching`, `learning`, `owner`, `platform`, `sales`: all **inactive**, ceiling `public` |
| Access rules / role mappings | 0 / 0 |
| Collections, indexing runs, jobs, retrieval events, crawl configurations | All 0 |
| Permissions | `knowledge.read` is held by every role. `knowledge.approve` is held by `owner` and `super_admin` only. |
| Isolation | No foreign servers, subscriptions or publications. The only extension is `plpgsql`. No link to Neon or any other server. |

## 3. PDF availability

I looked for the files in `D:\Dr. Sarah` without opening their content. Facts were read in place:
structure, size, hash, and an extractable-character count. Nothing was copied.

| Source (seed description) | Candidate file | Size | Pages | Encrypted | Extractable text | SHA-256 (prefix) |
|---|---|---|---|---|---|---|
| `founder-voice-guide`: "Founder Voice, Story & Podcast Guide (PDF): bio, credentials, journey, philosophy, team, podcast" | `D:\Dr. Sarah\Bot Document\Knowledge Base Files\Owner\DSH_OWNER_VOICE_GUIDE.pdf` | 6,813 B | 2 | No | ~6,100 characters | `647b0e1c503bc8d3` |
| `podcast-episodes-catalog`: "archive of 125 published episodes with show notes" | `D:\Dr. Sarah\Bot Document\Knowledge Base Files\Owner\DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` | 235,224 B | 78 | No | ~307,000 characters | `2bdeef0412028820` |

**These matches come from the file names only. The owner must confirm them.** In particular, the
seed describes the voice guide as covering "bio, credentials, journey, philosophy, team, podcast",
which is more than a 2-page file may hold. The same folder also contains
`DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` (2 pages, ~4,700 characters). The owner decides whether it
belongs to `founder-voice-guide` (as a second document) or not at all.

**Upload checks.** The real Stage 3.3 inspector (`FileInspector`) ran on both files in memory, and
both are **accepted as PDF**.
- The catalog gets the warning `pdf_active_content:JS`. The three bytes `/JS` occur inside
  compressed binary stream data, and the file has no `/JavaScript`, `/OpenAction` or `/AA` keys,
  so this is a false positive.
- Upload records the warning on the version, and does not refuse the file. The approver should
  see this note.
- All three files report a malformed cross-reference table, which pypdf repairs. Extraction reads
  PDFs with `strict=False`.

**Limits.**
- `UPLOAD_MAX_BYTES` is 25 MiB, `EXTRACTION_MAX_PDF_PAGES` is 1,000, `EXTRACTION_MAX_TEXT_CHARS`
  is 10 million, and `CHUNK_MAX_CHUNKS_PER_VERSION` is 5,000.
- Both files are far inside these.
- The catalog will be several hundred chunks at the 700-token maximum. The exact number is only
  known after chunking.

**Other files found** (not part of this decision, no seeded source):
- `Coaching_Agent_Interactive_Playbook.pdf`;
- `Learning_Agent_Curriculum_and_Study_Guide.pdf`;
- `DSH_PLATFORM_USER_GUIDE.pdf`.

Each would need a new source registered by the owner. `D:\Dr. Sarah\Bot Document\RAG_AI_Performance_Report_90Q.pdf`
(not opened) may hold questions from an earlier system. The owner could review it as a source of
benchmark questions.

## 4. Ingestion pipeline readiness

Everything needed exists. **No new implementation is required for ingestion.** The pipeline is the
Stage 3.3 to 3.7 flow, which the Stage 3.7 Postman collection already exercises end to end. All
paths are under `/api/v1`.

| Step | Endpoint or command | Who (permission) | Result |
|---|---|---|---|
| Log in | `POST /auth/login` | Any user | Access token |
| Approve source | `POST /knowledge/sources/{source_id}/status` `{"status": "approved", "reason": "…"}` | `knowledge.approve` | `pending_review` → `approved` |
| Activate source | Same endpoint, `{"status": "active", "reason": "…"}` | `knowledge.approve` | `approved` → `active` (required for retrieval) |
| Register document | `POST /knowledge/documents` `{"source_id", "title", "document_type", "sensitivity_level": "internal", "language": "en"}` | `knowledge.manage` | Document (`registered`) |
| Upload file | `POST /knowledge/documents/{id}/upload`, raw body, headers `X-Filename`, `X-Content-SHA256` | `knowledge.manage` | Version 1 (`registered`) with inspection warnings |
| Submit for approval | `POST /knowledge/documents/{id}/versions/{vid}/submit` `{}` | `knowledge.manage` | `pending_approval` |
| Approve version | `POST /knowledge/documents/{id}/versions/{vid}/decision` `{"decision": "approved", "comment": "…"}` | `knowledge.approve` | `approved` |
| Extract | `POST /knowledge/documents/{id}/versions/{vid}/extractions` `{"start": true}` | `knowledge.manage` | Extraction job → **extractor** worker |
| Chunk, embed, index | `POST /knowledge/documents/{id}/versions/{vid}/chunking-jobs` `{"start": true, "embed": true, "index": true}` | `knowledge.manage` | Chunking → embedding → indexing jobs, run by the **chunker**, **embedder** and **indexer** workers. The indexer creates the collection when it is missing, verifies every point, and moves the version to `indexed`. |
| Activate version | `POST /knowledge/documents/{id}/versions/{vid}/activate` | `knowledge.approve` | The version becomes `active` and the document's current version |
| Reconcile (verification) | `POST /knowledge/vector-collections/{cid}/reconcile-jobs` `{"repair": false}` → **indexer** | `knowledge.manage` | Report: 0 missing, mismatched or unexpected |
| Monitor | `GET /knowledge/extraction-jobs/{id}`, `/chunking-jobs/{id}`, `/embedding-jobs/{id}`, `/documents/{id}/versions/{vid}`, `/indexing-runs`, `/vector-collections/{cid}/stats` | `knowledge.read` / `knowledge.manage` | Statuses and counts |

| Worker | Command |
|---|---|
| Extraction | `python -m app.workers.extractor` |
| Chunking | `python -m app.workers.chunker` |
| Embedding (BGE-M3 on CPU, from the local model cache) | `python -m app.workers.embedder` |
| Qdrant indexing, cleanup, reconcile | `python -m app.workers.indexer` |
| Query embedding service (evaluation only) | `python -m app.workers.query_embedder` |

### Gap: no way to create a dedicated evaluation agent

There is **no endpoint or service that registers a new agent**. Agents exist only as the five
seeded by migration `0004`, and the tests insert theirs directly. The agent endpoints can only
activate, deactivate, set the ceiling, and manage rules and role mappings of an existing agent.
Running an evaluation therefore needs one of these owner decisions (section 7, decision D4):

- **D4a.** Insert one `local_evaluation` agent row directly in the benchmark database (as the tests
  do). This is local only, but it bypasses the API and leaves no audit row for the creation itself.
- **D4b.** Use one seeded agent, for example `owner`, **inside the benchmark database only**. The
  agent on Neon is a different row in a different database and stays inactive. Its name matches the
  owner documents.
- **D4c.** Add an agent-registration endpoint first. This is new feature work with its own
  specification.

## 5. Required environment variables

Set these per process (PowerShell `$env:NAME = "…"`) in the terminals used for the benchmark.
**`.env` is not edited.** Values not listed come from `.env`.

| Variable | Value | Why |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://<POSTGRES_USER>:<POSTGRES_PASSWORD>@127.0.0.1:5433/dsh_ai_brain_benchmark` | Overrides the Neon URL from `.env`. This is the key safeguard. |
| `QDRANT_COLLECTION_PREFIX` | `bench` | Collections are named `bench_…`, apart from anything a Neon-backed process creates on the shared local Qdrant |
| `STORAGE_LOCAL_ROOT` | `storage/benchmark` | Uploaded files and extraction outputs stay apart from the Neon setup's `storage/`. This folder is still ignored by Git (`/storage/`). |
| `EMBEDDING_ALLOW_DOWNLOAD` | `false` | Use the cached BGE-M3 revision `5617a9f6…`; never download |
| `APP_ENV` | `development` | As today |
| `RETRIEVAL_AUDIT_HMAC_KEY` | A fresh random value (at least 32 characters), evaluation only | Search refuses without it |
| `QUERY_EMBEDDING_SERVICE_TOKEN` | A fresh random value, evaluation only (the API and the service share it) | Authenticates the query embedding service |

These already come from `.env` and must not change: `EMBEDDING_PROVIDER=huggingface_local`,
`EMBEDDING_MODEL=BAAI/bge-m3`, `EMBEDDING_MODEL_REVISION=5617a9f6…`, `EMBEDDING_DIMENSIONS=1024`,
`QDRANT_URL=http://127.0.0.1:6333`, `QDRANT_API_KEY`.

## 6. Exact commands for future execution

**Preflight**, in every benchmark terminal after setting the variables. It prints the target
host and database only:

```powershell
python -c "from urllib.parse import urlsplit; from app.core.config import get_settings as g; s=g(); u=urlsplit(s.DATABASE_URL.get_secret_value()); print(u.hostname, u.path, s.QDRANT_COLLECTION_PREFIX, s.STORAGE_LOCAL_ROOT)"
# must print: 127.0.0.1 /dsh_ai_brain_benchmark bench storage/benchmark
```

**Accounts:**

```powershell
python -m scripts.create_super_admin      # interactive; the first administrator of the benchmark database
```

The owner's approving account is created afterwards with role `owner`, through
`POST /api/v1/users` by that administrator, or the owner uses the super administrator, if they
prefer.

**Start the API and the workers** (one terminal each, the same variables set):

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8001      # a port other than your usual API
python -m app.workers.extractor
python -m app.workers.chunker
python -m app.workers.embedder
python -m app.workers.indexer
```

**Pipeline calls** (examples with `curl.exe`; `$T` is the access token from login). Repeat per
document:

```powershell
$B = "http://127.0.0.1:8001/api/v1"
curl.exe -s -X POST "$B/knowledge/sources/$SRC/status" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"status\":\"approved\",\"reason\":\"Owner approved for local benchmark\"}'
curl.exe -s -X POST "$B/knowledge/sources/$SRC/status" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"status\":\"active\",\"reason\":\"Owner approved for local benchmark\"}'
curl.exe -s -X POST "$B/knowledge/documents" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"source_id\":\"<SRC>\",\"title\":\"<title>\",\"document_type\":\"guide\",\"sensitivity_level\":\"internal\",\"language\":\"en\"}'
$F = "D:\Dr. Sarah\Bot Document\Knowledge Base Files\Owner\<file>.pdf"; $H = (Get-FileHash $F -Algorithm SHA256).Hash.ToLower()
curl.exe -s -X POST "$B/knowledge/documents/$DOC/upload" -H "Authorization: Bearer $T" -H "X-Filename: <file>.pdf" -H "X-Content-SHA256: $H" -H "Content-Type: application/octet-stream" --data-binary "@$F"
curl.exe -s -X POST "$B/knowledge/documents/$DOC/versions/$VER/submit" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{}'
curl.exe -s -X POST "$B/knowledge/documents/$DOC/versions/$VER/decision" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"decision\":\"approved\",\"comment\":\"Owner approval, local benchmark\"}'
curl.exe -s -X POST "$B/knowledge/documents/$DOC/versions/$VER/extractions" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"start\":true}'
# wait for GET $B/knowledge/extraction-jobs/<id>  status = succeeded
curl.exe -s -X POST "$B/knowledge/documents/$DOC/versions/$VER/chunking-jobs" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"start\":true,\"embed\":true,\"index\":true}'
# wait for GET $B/knowledge/documents/$DOC/versions/$VER  status = indexed
curl.exe -s -X POST "$B/knowledge/documents/$DOC/versions/$VER/activate" -H "Authorization: Bearer $T"
curl.exe -s -X POST "$B/knowledge/vector-collections/$COL/reconcile-jobs" -H "Authorization: Bearer $T" -H "Content-Type: application/json" -d '{\"repair\":false}'
```

**Then the evaluation** (after decision D4 and the agent's configuration):

```powershell
python -m app.workers.query_embedder                                   # with QUERY_EMBEDDING_SERVICE_TOKEN set
python -m scripts.evaluate_retrieval candidates <draft>.json --agent <agent_key> --email <evaluator>
python -m scripts.evaluate_retrieval validate <dataset>.json --check-db --agent <agent_key> --email <evaluator>
python -m scripts.evaluate_retrieval run <dataset>.json --agent <agent_key> --email <evaluator> --run-id baseline
```

**Afterwards:** stop only the processes started for the benchmark.

## 7. Owner approval requirements

| # | Decision | By |
|---|---|---|
| D1 | Confirm the file ↔ source mapping (section 3), and whether `DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` is included | Owner |
| D2 | Approve and activate the two sources in the benchmark database (`internal` sensitivity kept) | Owner (`knowledge.approve`) |
| D3 | Approve each document version, after seeing the inspection warning on the catalog, then activate each indexed version | Owner (`knowledge.approve`), or a named delegate. The comments record "local benchmark". |
| D4 | How the evaluation gets an agent: D4a, D4b or D4c (section 4). Then its ceiling (`internal`), its sources, and the evaluator's role. | Owner |
| D5 | Review and approve the benchmark questions and relevance labels before a dataset is marked `synthetic: false` | Owner |

Generated candidates are never marked owner-approved. Approvals in the benchmark database apply
there only, and nothing on Neon changes.

## 8. Security risks and safeguards

| Risk | Safeguard |
|---|---|
| A process falls back to `.env` and reaches **Neon** | `DATABASE_URL` is overridden in every benchmark terminal, and the preflight confirms the host and database. The evaluation script also refuses non-local databases. The workers do not refuse, so the preflight is mandatory. |
| Collision on the **shared local Qdrant** | `QDRANT_COLLECTION_PREFIX=bench`. The local Qdrant has no other collections today. |
| Benchmark files mixed with Neon-setup files in **`storage/`** | `STORAGE_LOCAL_ROOT=storage/benchmark` (ignored by Git) |
| **Your own servers** (VS Code terminals on Neon) process benchmark jobs | Impossible: they use another database. Port 8001 is used for the benchmark API. No benchmark process is started on ports already in use. |
| Model download or drift | `EMBEDDING_ALLOW_DOWNLOAD=false`; the revision is pinned, and every run records it |
| Document content leaking | It stays in the local database and storage (`internal` sensitivity). Logs and evaluation reports carry ids and counts only. Private evaluation details only on explicit opt-in. |
| Real agents changed | Neon is not touched. D4 decides about the local benchmark database explicitly. |
| Unreviewed labels presented as a benchmark | A non-synthetic dataset needs `validated_by`, and the reports carry a banner for synthetic data |
| Credentials | Passwords are typed interactively. Fresh local values for the HMAC key and service token. Nothing goes into `.env` or Git. |

## 9. Execution checkpoints

| | Checkpoint | Done when | Rollback | Approval |
|---|---|---|---|---|
| R1 | Owner decisions D1, D4 | Recorded | None needed | Owner |
| R2 | Environment preflight | The preflight prints `127.0.0.1 /dsh_ai_brain_benchmark bench storage/benchmark`; ports 8001/8090 free; model cached | None needed | You |
| R3 | Accounts | Super administrator (and the owner account) exist in the benchmark database | Delete the users (local) | You |
| R4 | Sources approved and activated (D2) | Both sources `active` | `POST …/status` `paused` or `archived` (audited) | Owner |
| R5 | Documents registered and uploaded | Versions `registered`, with SHA-256 matching section 3 | Archive the document | You |
| R6 | Versions approved (D3) | `approved` | Reject or archive | Owner |
| R7 | Extraction, chunking, embedding, indexing | Versions `indexed`; indexing runs `verified`; collection `bench_…` exists; reconcile clean | Cleanup jobs, or drop and recreate the database (`alembic` wrapper) and delete the `bench_` collection | You |
| R8 | Versions activated (D3) | Documents `active`; eligible for retrieval | Activate a previous version or archive | Owner |
| R9 | Evaluation agent (D4) | One test search returns benchmark chunks; the other agents unchanged | Deactivate; remove rules and mapping (audited) | Owner |
| R10 | Benchmark questions (D5) | Owner-reviewed dataset passes `validate --check-db` | Discard the draft | Owner |
| R11 | Baseline evaluation | Report written with `index_unchanged: true` and 0 unauthorized results | Delete the run folder | You |
