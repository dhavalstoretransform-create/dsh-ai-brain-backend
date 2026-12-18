# Backend Architecture

DSH AI Brain backend is a **modular monolith**: one FastAPI process and one deployable artifact, with
strict internal module boundaries so features (ingestion, RAG, agents) can be built and tested
independently and, if ever necessary, extracted later.

## Stack

| Concern | Choice |
|---|---|
| Web framework | FastAPI (async) on Uvicorn |
| Validation / settings | Pydantic v2, pydantic-settings |
| Database | PostgreSQL via SQLAlchemy 2 (async, `asyncpg` driver) |
| Migrations | Alembic (async env, settings-driven URL) |
| Auth | Built-in JWT (PyJWT, HS256) + Argon2 password hashes |
| Vector store | Qdrant (adapter added in the RAG stage) |
| Tests / lint | pytest, ruff |

## Directory layout

```
app/
  main.py                 App factory create_app(): middleware, CORS, error handlers, routers
  core/                   Cross-cutting, framework-light building blocks (no business logic)
    config.py             Settings: env-driven, validated at startup, secrets as SecretStr
    logging.py            Structured logging, request-id injection, secret redaction
    exceptions.py         AppError hierarchy + centralised handlers (uniform error shape)
    security.py           Password hashing, JWT create/verify (no FastAPI imports)
    middleware.py         Request id + security headers + last-resort 500 handler
  api/
    deps.py               Shared dependencies: settings, DB session, current principal, require_roles
    v1/router.py          Aggregates v1 routers; mounted at API_V1_PREFIX
    v1/endpoints/         Thin HTTP layer for system endpoints (health). Feature modules
                          contribute their own routers here as they are built.
  database/
    base.py               DeclarativeBase with naming convention, UUID/timestamp mixins
    session.py            Lazy async engine + per-request session dependency
    registry.py           Imports every module's models for Alembic autogenerate
  modules/                Business capabilities (one package per bounded context)
    authentication/       Users, login, token refresh, roles  (schemas.py: Role, Principal)
    knowledge/            Knowledge sources, ownership, access scopes
    ingestion/            Fetch -> extract -> clean -> chunk (websites, PDFs, podcast transcripts)
    embeddings/           Chunk -> vector via an EmbeddingModel; batching, model versioning
    vector_store/         VectorStore protocol (base.py) used by RAG
    rag/                  Retrieval, ranking, context assembly, grounded generation
    conversation/         Multi-turn history and context-window management
    agents/               Agent registry, routing, permission boundaries (registry.py)
  integrations/           Adapters to external systems; the ONLY place vendor SDKs are imported
    llm/                  ChatModel / EmbeddingModel protocols (base.py) + provider adapters
    qdrant/               Qdrant implementation of VectorStore
    storage/              FileStorage protocol + local/object-storage adapters
alembic/                  Migration environment and versions/
tests/
  unit/                   Pure logic, no network/DB
  integration/            HTTP-level tests through the app (TestClient)
  evaluation/             RAG/agent quality evaluations (run explicitly)
scripts/                  Operational scripts (seed, re-index); use app settings, no hard-coded secrets
docs/                     Architecture, API, security, guidelines
```

### Why per-module packages instead of top-level `models/ schemas/ repositories/`

Top-level layer folders scatter one feature across many directories and invite cross-feature
coupling. Inside each module the layers are files:

```
modules/<name>/
  router.py      HTTP endpoints (thin: parse -> call service -> map response)
  service.py     Business logic; transaction boundaries
  repository.py  Database access for this module's tables only
  schemas.py     Pydantic request/response models
  models.py      SQLAlchemy ORM models
```

Files are created only when a module needs them.

## Dependency rules

```
api  ──►  modules  ──►  database, integrations (via protocols), core
                         integrations ──► core
core ──► (nothing in app except core)
```

* `core` never imports from `api`, `modules` or `integrations`.
* Modules never import from `app.api`.
* A module never uses another module's repository or ORM models directly; it calls that module's service.
* Business modules depend on **protocols** (`ChatModel`, `EmbeddingModel`, `VectorStore`, `FileStorage`),
  never on vendor SDKs. A single factory chooses the adapter from settings (`LLM_PROVIDER`, ...).
* Dependency injection uses FastAPI `Depends`; services receive sessions/adapters as arguments, so
  tests can substitute fakes.

## Request lifecycle

1. **CORS middleware** (outermost) handles preflight and adds CORS headers.
2. **Request context middleware** assigns/validates `X-Request-ID`, stores it in a context variable
   used by logging and error bodies, adds security headers, and converts any unhandled exception
   into a generic 500 (so even crashes carry CORS headers and a request id).
3. Router -> dependencies (settings, session, principal, role check) -> endpoint -> service.
4. `AppError` subclasses and validation errors are converted to the uniform error shape
   (see `API_COMMUNICATION.md`).

## AI / RAG preparation (not implemented yet)

Planned flow, with the module that owns each step:

```
source (knowledge) ─► ingestion: fetch, extract, clean, semantic chunk
                    ─► embeddings: embed chunks (EmbeddingModel)
                    ─► vector_store: upsert with payload {source_id, collection, acl, chunk meta}
query ─► rag: rewrite ─► embed ─► VectorStore.search(allowed_collections=...) [+ keyword for hybrid]
     ─► rerank ─► assemble context ─► ChatModel.generate ─► validate/cite ─► conversation: persist
```

* Ingestion runs asynchronously (background worker / task queue chosen in the ingestion stage),
  not in request handlers, because fetching and embedding are slow.
* Every vector carries access metadata; `VectorStore.search` *requires* `allowed_collections`, so
  retrieval cannot skip access filtering.
* Embedding model name/version is stored with each vector so re-indexing is possible.

## Multi-agent preparation

`modules/agents/registry.py` defines `AgentConfig` (key, instructions, `knowledge_collections`,
`allowed_tools`, `allowed_roles`, `enabled`) and `AgentRegistry`. Permissions are **deny-by-default**:
`ensure_tool_allowed` / `ensure_collection_allowed` raise `PermissionDeniedError` for anything not
listed. Planned agents (Owner, Learning, Platform, Coaching, Gamplify, Sales) will be registered as
configuration. A later orchestrator will:

1. Route a request to an agent (explicit choice or classifier) and check `allowed_roles`.
2. Retrieve only from that agent's collections intersected with the user's own permissions.
3. Execute only allow-listed tools, each a typed function with validated arguments (no SQL, no shell).
4. Validate the response (schema, citations, policy) before returning.
5. Write an audit record (user, agent, tools called, sources used, request id).

## Database and migrations

* Async engine is created lazily: the API (and health check) starts without PostgreSQL.
* Models subclass `app.database.base.Base`; add their import to `database/registry.py`.
* `alembic revision --autogenerate -m "..."` then review the migration before `alembic upgrade head`.
* The database URL comes from settings; `alembic.ini` contains no credentials.

## Health endpoint

`GET /api/v1/health` is a liveness check and touches no external service. A readiness endpoint
that checks PostgreSQL and Qdrant should be added when those dependencies are introduced.
