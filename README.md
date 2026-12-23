# DSH AI Brain – Backend

Python FastAPI backend for **DSH AI Brain – Attachment OS**: secure API, PostgreSQL persistence, and
(in later stages) knowledge ingestion, RAG over Qdrant, LLM integration and multi-agent orchestration.

The frontend is a separate repository (`DSH-AI-BRAIN-FRONTEND`) and talks to this service only over HTTP.

## Requirements

* Python 3.12+ (developed on 3.15)
* Docker Desktop (WSL 2 engine) for PostgreSQL 18 and Qdrant via `docker compose`

## Setup (Windows PowerShell)

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt          # runtime + test tooling
# Embedding workers with the local BGE-M3 model also need (torch, ~2.3 GB model on first job):
# pip install -r requirements-embeddings-local.txt
Copy-Item .env.example .env
# Set SECRET_KEY in .env:
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Also set `POSTGRES_PASSWORD` and `QDRANT_API_KEY` (and the same password inside `DATABASE_URL`).
See [docs/LOCAL_DEVELOPMENT.md](docs/LOCAL_DEVELOPMENT.md).

## Run

```powershell
docker compose up -d                      # local PostgreSQL (127.0.0.1:5433) + Qdrant (127.0.0.1:6333)
alembic upgrade head                      # applies migrations to the database in DATABASE_URL
python -m scripts.create_super_admin      # once per database: the first administrator
uvicorn app.main:app --reload --port 8000
docker compose down                       # when finished (data is kept)
```

`DATABASE_URL` may point to local Docker PostgreSQL or to Neon; tests always use the local
`*_test` database. Migrations never run automatically at startup.

* Liveness: <http://localhost:8000/api/v1/health>
* Readiness (PostgreSQL + Qdrant): <http://localhost:8000/api/v1/health/readiness>
* API docs (non-production): <http://localhost:8000/docs>

## Test and lint

```powershell
pytest                                    # container-dependent tests skip if services are down
ruff check .
ruff format --check .
```

## Database migrations

```powershell
alembic current                                       # what the database is at
alembic upgrade head --sql                            # preview the SQL without running it
alembic upgrade head                                  # apply
alembic revision --autogenerate -m "describe change"  # after changing models; review the file
```

Current revisions: `0001_auth_schema` (8 auth tables), `0002_seed_roles_permissions` (5 roles, 10 permissions),
`0003_kms_schema` (13 knowledge-management tables) and `0004_kms_seed` (`knowledge.approve`, 5 inactive
agents, 10 sources pending review). See [docs/stage-3/KMS_MIGRATION_GUIDE.md](docs/stage-3/KMS_MIGRATION_GUIDE.md).

## Configuration

All settings are environment variables. See [.env.example](.env.example); validation rules are in
[app/core/config.py](app/core/config.py). Never commit `.env`.

## Documentation

* [Backend architecture](docs/BACKEND_ARCHITECTURE.md)
* [Database architecture](docs/DATABASE_ARCHITECTURE.md)
* [Infrastructure](docs/INFRASTRUCTURE.md)
* [Local development](docs/LOCAL_DEVELOPMENT.md)
* [API communication](docs/API_COMMUNICATION.md)
* [Authentication architecture](docs/AUTHENTICATION_ARCHITECTURE.md)
* [Authorization and RBAC](docs/AUTHORIZATION_AND_RBAC.md)
* [Session management](docs/SESSION_MANAGEMENT.md)
* [Authentication API](docs/API_AUTHENTICATION.md)
* [Security architecture](docs/SECURITY_ARCHITECTURE.md)
* [Development guidelines](docs/DEVELOPMENT_GUIDELINES.md)
* Stage 3.1 knowledge management: [audit](docs/stage-3/KMS_DATABASE_AUDIT.md), [design](docs/stage-3/KMS_DATABASE_DESIGN.md), [ERD](docs/stage-3/KMS_ERD.md), [security and access control](docs/stage-3/KMS_SECURITY_AND_ACCESS_CONTROL.md), [migration guide](docs/stage-3/KMS_MIGRATION_GUIDE.md)
* Stage 3.2 knowledge sources: [source registration API](docs/stage-3/STAGE_3_2_SOURCE_REGISTRATION_API.md)
* Stage 3.3 knowledge documents: [document registration and upload](docs/stage-3/STAGE_3_3_DOCUMENT_REGISTRATION_UPLOAD.md)
* Stage 3.4 website crawling: [website source crawling foundation](docs/stage-3/STAGE_3_4_WEBSITE_CRAWLING_FOUNDATION.md) (worker: `python -m app.workers.crawler`)
* Stage 3.5 content extraction: [website and document content extraction](docs/stage-3/STAGE_3_5_CONTENT_EXTRACTION_PROCESSING.md) (worker: `python -m app.workers.extractor`)
* Stage 3.6 chunking and embeddings: [intelligent chunking and embedding generation](docs/stage-3/STAGE_3_6_CHUNKING_EMBEDDINGS.md) (workers: `python -m app.workers.chunker`, `python -m app.workers.embedder`)
* Stage 3.7 vector indexing: [Qdrant vector indexing and knowledge synchronisation](docs/stage-3/STAGE_3_7_QDRANT_VECTOR_INDEXING.md) (worker: `python -m app.workers.indexer`)
