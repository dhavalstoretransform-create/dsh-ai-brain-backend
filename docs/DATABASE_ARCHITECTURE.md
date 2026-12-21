# Database Architecture

## Responsibilities

| Store | Owns | Does not own |
|---|---|---|
| **PostgreSQL** (system of record) | Users, roles, knowledge-source metadata and access scopes, ingestion jobs, conversations and messages, agent configuration, audit logs. Everything that must be transactional, relational, or authoritative. | Vector similarity search. |
| **Qdrant** (derived index) | Embedding vectors of document chunks, with a payload (source id, collection, access metadata, chunk position, embedding model version) used for filtered similarity search. | Anything that cannot be rebuilt. Qdrant content is always re-creatable from PostgreSQL + source files by re-running ingestion. |

Rule: if PostgreSQL and Qdrant disagree, PostgreSQL wins. Deletes and permission changes are applied
to PostgreSQL first, then propagated to Qdrant.

## Code map

| File | Role |
|---|---|
| `app/core/config.py` | `DATABASE_URL`, pool, timeout and Qdrant settings, validated at startup |
| `app/database/session.py` | `Database` (engine, pool, session factory, `ping`, `dispose`), `get_db_session`, `transaction` |
| `app/database/url.py` | Turns libpq-style `?sslmode=` / `channel_binding=` (Neon and other hosts) into asyncpg's `ssl` argument |
| `app/database/base.py` | `Base` with constraint naming convention, UUID and timestamp mixins |
| `app/database/registry.py` | Imports all models so Alembic sees the full metadata |
| `app/database/errors.py` | Maps database exceptions to safe HTTP responses |
| `app/integrations/qdrant/client.py` | `QdrantConnection` (async client, `ping`, `close`), `get_qdrant` |
| `app/main.py` | Lifespan: creates both on startup, closes both on shutdown |
| `alembic/` | Migrations (independent of app startup) |

## Lifecycle

```
import app.main      -> nothing connects (no engine, no client yet)
lifespan startup     -> Database(settings), QdrantConnection(settings) on app.state
                     -> non-fatal startup check, logged ("postgres is up/down")
requests             -> pool hands out connections on demand
lifespan shutdown    -> qdrant.close(), engine.dispose() (all pooled connections closed)
```

The API starts even when a dependency is down. Liveness stays healthy; readiness reports 503
until the dependency recovers. No restart is needed: the pool reconnects on the next request.

## Connection pool

SQLAlchemy `AsyncAdaptedQueuePool` over asyncpg:

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_POOL_SIZE` | 5 | Connections kept open per process |
| `DATABASE_MAX_OVERFLOW` | 10 | Extra temporary connections under load |
| `DATABASE_POOL_TIMEOUT_SECONDS` | 10 | Wait for a free connection before failing (→ 503) |
| `DATABASE_POOL_RECYCLE_SECONDS` | 1800 | Replace connections older than this |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | 5 | TCP/auth connect timeout |
| `DATABASE_STATEMENT_TIMEOUT_SECONDS` | 30 | Server-side `statement_timeout` and client `command_timeout` |

`pool_pre_ping` replaces connections the server has dropped. Connections identify themselves
with `application_name = "DSH AI Brain (<env>)"`, visible in `pg_stat_activity`.

Sizing: total connections = workers × (pool size + overflow). Keep that below PostgreSQL
`max_connections` (100 by default) minus headroom for migrations and admin sessions.

## Sessions and transactions

* One `AsyncSession` per request through the `DbSession` dependency (`app/api/deps.py`).
* The session is always closed at the end of the request. **Anything not committed is rolled back**;
  nothing is committed implicitly.
* Services own transaction boundaries:

```python
from app.database.session import transaction


async def rename_source(session: AsyncSession, source_id: UUID, name: str) -> None:
    async with transaction(session):  # commit on success, rollback on any exception
        source = await repository.get(session, source_id)
        source.name = name
```

* Read-only work needs no `transaction` block.
* `expire_on_commit=False`: objects stay readable after commit (safe for async response building).
* `autoflush=False`: flushes happen explicitly or at commit; avoids surprise I/O in async code.

## Error handling

| Exception | Response |
|---|---|
| `OperationalError`, `InterfaceError`, pool `TimeoutError`, `ConnectionError`, `TimeoutError` | 503 `service_unavailable` + `Retry-After: 5` |
| `IntegrityError` | 409 `conflict` |
| Any other `SQLAlchemyError` | 500 `internal_error` |

Logs record the exception type (traceback at DEBUG). SQL parameters are hidden
(`hide_parameters=True`), SQL echo is off, and every known secret value (database password,
Qdrant key, secret key) is replaced with `[REDACTED]` by the log formatter.

## Hosted PostgreSQL (Neon)

The same code runs against local Docker PostgreSQL or a hosted database; only `DATABASE_URL` changes.

* Use the `postgresql+asyncpg://` scheme with the provider's host, user and database.
* `sslmode=verify-full` encrypts the connection and verifies the server certificate and host name
  against the operating system's trusted certificates. `sslmode=require` encrypts without verifying.
  `channel_binding` is accepted and ignored (asyncpg still authenticates with SCRAM-SHA-256).
* Neon's `-pooler` endpoint runs PgBouncer, which ignores the `statement_timeout` startup setting.
  The client-side `command_timeout` (`DATABASE_STATEMENT_TIMEOUT_SECONDS`) still cancels slow queries.
  For a server-side limit, set it on the role: `ALTER ROLE <user> SET statement_timeout = '30s'`.
* Neon suspends idle databases. Waking one plus the TLS handshake can take several seconds from a
  distant region, so raise `DATABASE_CONNECT_TIMEOUT_SECONDS` and `READINESS_CHECK_TIMEOUT_SECONDS`
  (about 10) in that environment's `.env`. A region close to the API server keeps queries fast.
* Tests never use the hosted database: `tests/conftest.py` only accepts `127.0.0.1` and a database
  whose name ends in `_test`.

## Migrations (Alembic)

* `alembic/env.py` reads `DATABASE_URL` from app settings; `alembic.ini` holds no URL or credentials.
* Async engine with `NullPool` (one short-lived connection per migration run).
* `target_metadata = Base.metadata` from `app.database.registry`, so `--autogenerate` sees every model.
* Alembic does not import `app.main`: migrations run without starting the API.
* File names are date-prefixed (`2026_12_18_1530-<rev>_<slug>.py`).

Workflow:

```powershell
# 1. Add/modify a model in app/modules/<name>/models.py and register it in app/database/registry.py
alembic revision --autogenerate -m "create knowledge_sources"
# 2. Review the generated file (autogenerate misses renames, some constraint/type changes)
alembic upgrade head          # apply
alembic downgrade -1          # roll back the last migration
alembic current               # show the applied revision
alembic check                 # fail if models and database differ (useful in CI)
alembic upgrade head --sql    # print SQL without connecting (for review / DBA)
```

**Stage 1 status:** no tables exist yet, so there is no initial migration. The first one will be
created with the first real model (users, in the authentication stage).

## Qdrant

* `QdrantConnection` wraps `AsyncQdrantClient` (REST). `check_compatibility=False` keeps construction
  free of network calls; `ping()` performs an authenticated `get_collections` call.
* API key required by the container and, in production, by settings validation.
* No collections exist yet. Collections (one per knowledge scope or one shared collection with
  payload filtering) are designed in the RAG stage; the `VectorStore` protocol in
  `app/modules/vector_store/base.py` is the only interface business code will use.

## Tests

| Test file | Needs services | Covers |
|---|---|---|
| `tests/unit/test_config.py` | no | Pool defaults, Qdrant URL/key validation, production rules, secret list |
| `tests/unit/test_database.py` | no | No connect on construction, pool limits, `transaction` commit/rollback, error mapping, log redaction |
| `tests/integration/test_readiness.py` | partly | Ready/not-ready with fakes, timeouts, unreachable services, real services |
| `tests/integration/test_postgres.py` | PostgreSQL | Connectivity, test-DB guard, commit, rollback, discard on close, pool release |
| `tests/integration/test_qdrant.py` | Qdrant | Authenticated ping, missing key rejected |

Tests run against `<POSTGRES_DB>_test` on 127.0.0.1 only; `tests/conftest.py` refuses any other target.
