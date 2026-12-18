# DSH AI Brain – Backend

Python FastAPI backend for **DSH AI Brain – Attachment OS**: secure API, PostgreSQL persistence, and
(in later stages) knowledge ingestion, RAG over Qdrant, LLM integration and multi-agent orchestration.

The frontend is a separate repository (`DSH-AI-BRAIN-FRONTEND`) and talks to this service only over HTTP.

## Requirements

* Python 3.12+ (developed on 3.15)
* PostgreSQL 16+ and Qdrant: not needed yet; the API starts without them

## Setup (Windows PowerShell)

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt          # runtime + test tooling
Copy-Item .env.example .env
# Set SECRET_KEY in .env:
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Run

```powershell
uvicorn app.main:app --reload --port 8000
```

* Health: <http://localhost:8000/api/v1/health>
* API docs (non-production): <http://localhost:8000/docs>

## Test and lint

```powershell
pytest
ruff check .
ruff format --check .
```

## Database migrations

```powershell
alembic revision --autogenerate -m "describe change"   # after adding/changing models
alembic upgrade head
```

## Configuration

All settings are environment variables. See [.env.example](.env.example); validation rules are in
[app/core/config.py](app/core/config.py). Never commit `.env`.

## Documentation

* [Backend architecture](docs/BACKEND_ARCHITECTURE.md)
* [API communication](docs/API_COMMUNICATION.md)
* [Security architecture](docs/SECURITY_ARCHITECTURE.md)
* [Development guidelines](docs/DEVELOPMENT_GUIDELINES.md)
