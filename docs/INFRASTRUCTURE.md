# Infrastructure

## Overview

```
 Browser ──► React dev server :5173 ──► FastAPI :8000 ─┬─► PostgreSQL  127.0.0.1:5433 (container :5432)
                                                       └─► Qdrant      127.0.0.1:6333 REST / :6334 gRPC
```

Stage 1 runs PostgreSQL and Qdrant in Docker Compose for local development. The API itself runs
on the host (uvicorn with reload). The frontend is not containerised.

## docker-compose.yml

| Service | Image | Host port → container | Volume | Health check |
|---|---|---|---|---|
| `postgres` | `postgres:18-alpine` | `127.0.0.1:${POSTGRES_PORT:-5433}` → 5432 | `postgres_data` → `/var/lib/postgresql` | `pg_isready` every 10 s |
| `qdrant` | `qdrant/qdrant:v1.20.4` | `127.0.0.1:${QDRANT_HTTP_PORT:-6333}` → 6333, `127.0.0.1:${QDRANT_GRPC_PORT:-6334}` → 6334 | `qdrant_data` → `/qdrant/storage` | HTTP `GET /readyz` via bash `/dev/tcp` (image has no curl) |

Design decisions:

* **Localhost-only ports.** `127.0.0.1:` prefixes mean neither service is reachable from the LAN.
* **Port 5433 for PostgreSQL** on the host, because a native PostgreSQL (e.g. the Windows
  `postgresql-x64-18` service) commonly owns 5432. Change with `POSTGRES_PORT`.
* **Credentials from `.env` only.** Compose uses `${VAR:?message}`, so it refuses to start when
  `POSTGRES_PASSWORD` or `QDRANT_API_KEY` is empty. No default passwords exist.
* **Qdrant API key always on**, even locally, so code paths match production.
* **SCRAM-SHA-256** password authentication for PostgreSQL.
* **Named volumes** keep data across `docker compose down`/`up`. Only `down -v` deletes them.
* **`restart: unless-stopped`** brings services back after Docker restarts, but not after you stop them.
* **Test database.** `docker/postgres/init/01-create-test-database.sh` creates `<POSTGRES_DB>_test`
  on first initialisation. It runs only when the volume is empty. `.gitattributes` keeps it LF so
  it runs inside the Linux container when cloned on Windows.
* **Pinned images.** Qdrant server and `qdrant-client` are both 1.20.x. Upgrade them together.
* Qdrant telemetry is disabled.

## Configuration sources

One `.env` file is read by both:

* **docker compose**: `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT`,
  `QDRANT_API_KEY`, `QDRANT_HTTP_PORT`, `QDRANT_GRPC_PORT`.
* **the API and Alembic**: `DATABASE_URL`, `DATABASE_*`, `QDRANT_URL`, `QDRANT_API_KEY`, ...

`DATABASE_URL` must match the `POSTGRES_*` values (same user, password, port, database).

## Production (not part of this stage)

The compose file is for local development only. In production:

* Use a managed PostgreSQL (TLS required, automated backups, point-in-time recovery) or a hardened
  self-hosted instance. Add `?ssl=require` to `DATABASE_URL`.
* Use Qdrant Cloud or a private-network Qdrant with TLS (`https://` URL) and an API key from a secret manager.
  Settings validation already rejects a production config without `QDRANT_API_KEY`.
* Never publish database or Qdrant ports to the internet; only the API is public, behind TLS.
* Run `alembic upgrade head` as a separate deploy step before starting new API instances.
* Point the load balancer's health check at `/api/v1/health/readiness` and the container
  restart (liveness) probe at `/api/v1/health`.

## Health endpoints

| Endpoint | Purpose | Touches dependencies | Failure |
|---|---|---|---|
| `GET /api/v1/health` | Liveness: is the process alive? | No | Process is broken → restart |
| `GET /api/v1/health/readiness` | Readiness: can it serve traffic? | PostgreSQL `SELECT 1`, Qdrant `get_collections`, in parallel, each bounded by `READINESS_CHECK_TIMEOUT_SECONDS` | 503 → stop routing traffic, do not restart |

Readiness response:

```json
{
  "status": "not_ready",
  "checks": {
    "postgres": { "status": "down", "latency_ms": null, "error": "unavailable" },
    "qdrant":   { "status": "up",   "latency_ms": 4.2,  "error": null }
  }
}
```

`error` is only ever `timeout` or `unavailable`; the real cause is in the server log.
