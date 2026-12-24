# Local Development

## Prerequisites

* Python 3.12+ with the project venv (see README)
* Docker Desktop with the WSL 2 engine running (`docker info` must succeed)

## First-time setup

```powershell
Copy-Item .env.example .env
# Generate three secrets and put them in .env:
python -c "import secrets; print(secrets.token_urlsafe(32))"   # POSTGRES_PASSWORD
python -c "import secrets; print(secrets.token_urlsafe(32))"   # QDRANT_API_KEY
python -c "import secrets; print(secrets.token_urlsafe(48))"   # SECRET_KEY
# Put the same POSTGRES_PASSWORD into DATABASE_URL (replace <POSTGRES_PASSWORD>).
```

## Start and stop infrastructure

```powershell
docker compose up -d          # start PostgreSQL + Qdrant in the background
docker compose ps             # both should show "healthy" after ~20 s
docker compose logs -f postgres   # follow logs (Ctrl+C to stop following)
docker compose stop           # stop containers, keep them and their data
docker compose down           # remove containers, keep data volumes
docker compose down -v        # remove containers AND delete all local data (irreversible)
```

## Run the API

```powershell
.\venv\Scripts\Activate.ps1
alembic upgrade head          # apply migrations (none exist yet in Stage 1)
uvicorn app.main:app --reload --port 8000
```

Check:

* <http://localhost:8000/api/v1/health>: always `healthy` while the process runs
* <http://localhost:8000/api/v1/health/readiness>: `ready` (200) when both services are up
* Qdrant dashboard: <http://localhost:6333/dashboard> (enter the `QDRANT_API_KEY`)

Connect with a SQL client: host `127.0.0.1`, port `5433`, database and user from `.env`.
Or from inside the container: `docker compose exec postgres psql -U dsh_app -d dsh_ai_brain`.

## Run the query embedding service (Stage 3.8.3)

Retrieval needs query vectors from the same model as the documents. A separate process loads it
(the API never does). It needs `requirements-embeddings-local.txt`, the `EMBEDDING_*` settings,
and `QUERY_EMBEDDING_SERVICE_TOKEN` in `.env` (the API reads the same token):

```powershell
.\venv\Scripts\python.exe -m app.workers.query_embedder   # loopback 127.0.0.1:8090; Ctrl+C stops it
```

It answers `GET http://127.0.0.1:8090/internal/v1/health` at once and reports ready about
10 seconds later, once the model is loaded (the other routes need the bearer token). Details:
[docs/stage-3/STAGE_3_8_3_QUERY_EMBEDDING_SERVICE.md](stage-3/STAGE_3_8_3_QUERY_EMBEDDING_SERVICE.md).

## Search an agent's knowledge (Stage 3.8.4)

`POST /api/v1/knowledge/agents/{agent_key}/retrieval/search` with `{"query": "...", "limit": 5}`
needs the API, the query embedding service above, Qdrant with an indexed collection,
`RETRIEVAL_AUDIT_HMAC_KEY` in `.env`, and an **active** agent mapped to one of the caller's roles
with a `retrieve` or `full` access rule. All five real agents are inactive with no mappings, so
every search answers 403 until an administrator sets one up (Stage 3.8.2 agent endpoints). Details:
[docs/stage-3/STAGE_3_8_4_RETRIEVAL_API.md](stage-3/STAGE_3_8_4_RETRIEVAL_API.md).

## Context assembly (Stage 3.8.5)

Internal only, with no endpoint and nothing to start: `app.modules.rag.context.assemble_context`
turns a search result into deduplicated, token-budgeted, untrusted context for a future agent.
The defaults work offline (bundled `tiktoken/cl100k_base` counts, a 4,000-token budget); the
`CONTEXT_*` settings are in `.env.example`. Details:
[docs/stage-3/STAGE_3_8_5_CONTEXT_ASSEMBLY.md](stage-3/STAGE_3_8_5_CONTEXT_ASSEMBLY.md).

## Retrieval evaluation (Stage 3.8.6)

`python -m scripts.evaluate_retrieval validate|run|compare|candidates` evaluates retrieval and
context assembly on a versioned dataset through the production search path (local database only;
one retrieval audit row per query). Reports go to `evaluation/runs/` (ignored by Git) and carry
question ids, never query text. The committed dataset is a synthetic fixture, not a benchmark.
Details: [docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md](stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md).

## Run tests

```powershell
pytest                        # service tests are skipped if containers are down
$env:REQUIRE_SERVICES="1"; pytest   # make missing services a failure (CI / before merging)
ruff check . ; ruff format --check .
```

Tests use the `<POSTGRES_DB>_test` database on 127.0.0.1 and never the database in `DATABASE_URL`.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `docker compose up` → `required variable POSTGRES_PASSWORD is missing a value` | `.env` missing or value empty | Fill in `.env` (see First-time setup) |
| `docker info` → `Docker Desktop is unable to start` / `WSL 2 kernel file is not found` | WSL 2 kernel not installed or virtualization disabled | Run `wsl --update` in an administrator terminal, restart Docker Desktop. If it still fails, enable virtualization (Intel VT-x / AMD-V) in BIOS/UEFI. |
| `port is already allocated` for 5433/6333 | Another process uses the port | `netstat -ano \| findstr :5433`, then change `POSTGRES_PORT` (and `DATABASE_URL`) or `QDRANT_HTTP_PORT` (and `QDRANT_URL`) |
| Readiness `postgres: down`, log `ConnectionRefusedError` | Container not running, or wrong port | `docker compose ps`; check `DATABASE_URL` port = `POSTGRES_PORT` |
| Log `InvalidPasswordError` | `DATABASE_URL` password ≠ `POSTGRES_PASSWORD`, **or** the volume was initialised with an older password (PostgreSQL only reads `POSTGRES_PASSWORD` on first start) | Fix `.env`; or reset local data with `docker compose down -v` then `up -d` |
| Log `InvalidCatalogNameError` (database does not exist) | `POSTGRES_DB` changed after the volume was created | Use the original name or `docker compose down -v` |
| Test DB missing (`..._test does not exist`) | Volume created before the init script existed | `docker compose exec postgres createdb -U dsh_app dsh_ai_brain_test` |
| Readiness `qdrant: down`, log `UnexpectedResponse` / 401 | `QDRANT_API_KEY` in `.env` differs from the running container's key | `docker compose up -d --force-recreate qdrant` after editing `.env` |
| Readiness `error: "timeout"` | Service overloaded or starting up | Wait for `healthy` in `docker compose ps`; raise `READINESS_CHECK_TIMEOUT_SECONDS` if needed |
| Connection to `localhost` slow on Windows | `localhost` tries IPv6 first | Use `127.0.0.1` in `DATABASE_URL` and `QDRANT_URL` (the defaults) |
| `alembic` → `ConnectionRefusedError` | Database not running | `docker compose up -d`; `alembic upgrade head --sql` works without a database |

Turn on detail temporarily with `LOG_LEVEL=DEBUG`: readiness failures then log full tracebacks
(secrets are still redacted).
