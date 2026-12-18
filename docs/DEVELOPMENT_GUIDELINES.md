# Backend Development Guidelines

## Workflow

```powershell
.\venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
ruff check . ; ruff format --check . ; pytest
```

All three must pass before a change is merged.

## Code organisation

* New feature → a package under `app/modules/<name>/` with `router.py`, `service.py`,
  `repository.py`, `schemas.py`, `models.py` as needed. Keep routers thin.
* Follow the dependency rules in `BACKEND_ARCHITECTURE.md`. No circular imports; no module reaching
  into another module's repository or models.
* Vendor SDKs (LLM, embeddings, Qdrant, cloud storage) are imported **only** under `app/integrations/`.
* Raise `AppError` subclasses for expected failures; do not build error responses by hand and do not
  raise bare `HTTPException` from services.
* Read configuration via `get_settings()` / `SettingsDep`; never `os.environ` in application code.
* Use `async` for I/O (database, HTTP, providers). CPU-heavy work (parsing PDFs, chunking large docs)
  goes to a worker or `run_in_threadpool`, never directly in an async handler.

## Dependencies

* `requirements.txt`: runtime, direct dependencies only, pinned. `requirements-dev.txt`: tooling.
* Add AI/ML libraries only in the stage that uses them, and keep the file UTF-8
  (do not use PowerShell `pip freeze > requirements.txt`, which writes UTF-16).

## Database

* Every schema change is an Alembic migration, reviewed by a person before merge.
* Register new model modules in `app/database/registry.py`.
* Use UUID primary keys (`UUIDPrimaryKeyMixin`) and timezone-aware timestamps (`TimestampMixin`).

## Testing

* `tests/unit`: no network, no database; fast.
* `tests/integration`: through the HTTP app with `TestClient`; override dependencies for fakes.
* `tests/evaluation`: model-quality and prompt-injection evaluations, marked `evaluation`, run explicitly.
* Every endpoint gets at least: success, validation failure, and (if protected) 401/403 tests.

## Security checklist for every PR

* No secrets, real URLs with credentials, or personal data in code, tests, fixtures or logs.
* New endpoint is authenticated and role-checked unless intentionally public.
* Input is a Pydantic schema with sensible limits (lengths, ranges).
* Any data access through an agent/RAG path passes an explicit access scope.

## Git

* This directory is its own repository (branch `main`). Do not create a repository in a parent folder.
* Commit messages: imperative mood, one logical change per commit.
