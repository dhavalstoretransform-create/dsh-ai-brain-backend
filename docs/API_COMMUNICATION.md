# API Communication

The backend owns this contract. The frontend (separate repository) is one client of it.

## Principles

* The browser talks **only** to this API. PostgreSQL, Qdrant, LLM and embedding providers are reachable
  only from the backend; their credentials never leave it.
* JSON over HTTPS (HTTP allowed only for local development).
* All endpoints live under a version prefix: `API_V1_PREFIX` (default `/api/v1`). Breaking changes go
  to `/api/v2`; additive changes stay in v1.

## Base URLs

| Environment | Frontend `VITE_API_BASE_URL` | Effective API root |
|---|---|---|
| Local | `http://localhost:8000` | `http://localhost:8000/api/v1` |

The frontend appends `/api/v1` in one place (`src/services/api-client.ts`).

## Endpoints (current)

### `GET /api/v1/health`

Liveness check. No authentication. Does not contact the database or other services.

```json
200 OK
{ "status": "healthy", "application": "DSH AI Brain", "version": "1.0.0" }
```

### `GET /api/v1/health/readiness`

Readiness check. No authentication. Checks PostgreSQL and Qdrant in parallel.
Returns **200** when both are up, **503** when either is down. `Cache-Control: no-store`.
This endpoint returns a status report, not the standard error envelope.

```json
503 Service Unavailable
{
  "status": "not_ready",
  "checks": {
    "postgres": { "status": "down", "latency_ms": null, "error": "unavailable" },
    "qdrant":   { "status": "up",   "latency_ms": 4.2,  "error": null }
  }
}
```

`error` is `timeout` or `unavailable`; causes are logged server-side only.

Interactive docs (non-production only): `/docs`, `/redoc`, schema at `/api/v1/openapi.json`.

## Request conventions

| Header | Direction | Purpose |
|---|---|---|
| `Authorization: Bearer <access token>` | request | Authenticated endpoints |
| `X-CSRF-Protection: 1` | request | Cookie endpoints: `/auth/login`, `/auth/refresh`, `/auth/logout` |
| `X-Request-ID` | both | Optional on request (8–64 chars `[A-Za-z0-9._-]`); always returned. Quote it in bug reports. |
| `Content-Type: application/json` | request | Bodies |

## Error format

Every error, including 404/405/422/500, has this shape:

```json
{
  "error": {
    "code": "validation_error",
    "message": "The request is invalid.",
    "request_id": "5271e341680641bbb6edef2e290085a6",
    "details": [{ "field": "body.email", "message": "Field required" }]
  }
}
```

| Status | `code` | Meaning |
|---|---|---|
| 400 | `bad_request` | Generic client error |
| 401 | `not_authenticated` | Missing/invalid/expired token (`WWW-Authenticate: Bearer`) |
| 403 | `permission_denied` | Authenticated but not allowed |
| 403 | `csrf_rejected` | Cookie endpoint called without the CSRF header or from an origin not in `CORS_ORIGINS` |
| 404 | `not_found` | Unknown route or resource |
| 409 | `conflict` | State conflict |
| 429 | `rate_limited` | Too many failed logins (`Retry-After: <seconds>`) |
| 503 | `service_unavailable` | Database unreachable / pool exhausted (`Retry-After: 5`) |
| 422 | `validation_error` | Request failed validation; `details` lists fields. Submitted values are never echoed. |
| 500 | `internal_error` | Unexpected failure; details are only in server logs (search by `request_id`) |

The frontend converts every failure into one `ApiError` type (`src/services/api-error.ts`) with
`kind` = `http | network | timeout | cancelled | unknown`.

## CORS

* Allowed origins come from `CORS_ORIGINS` (comma-separated, exact origins; wildcards rejected in production).
* Allowed methods: GET, POST, PUT, PATCH, DELETE, OPTIONS. Allowed headers: Authorization, Content-Type, X-Request-ID, X-CSRF-Protection.
* `X-Request-ID` is exposed to browser code. Credentials are allowed (the HttpOnly refresh cookie).
* Local default: `http://localhost:5173`, `http://127.0.0.1:5173` (the Vite dev server, which uses `strictPort`).

## Authentication flow

See [API_AUTHENTICATION.md](API_AUTHENTICATION.md) for every endpoint with examples.

1. `POST /api/v1/auth/login` → access token (15 min) in the body; refresh token (7 days) in an
   `HttpOnly; Secure; SameSite=Strict` cookie scoped to `/api/v1/auth`.
2. Frontend keeps the access token in memory only and sends it as `Authorization: Bearer`.
3. On 401, the frontend calls `POST /api/v1/auth/refresh` once (shared by concurrent requests and
   tabs), then retries the request once; if refresh fails it signs out with "session expired".
4. `POST /api/v1/auth/logout` revokes the session and clears the cookie.

## Adding an endpoint

1. Pydantic request/response schemas in `app/modules/<module>/schemas.py`.
2. Router in the module; include it from `app/api/v1/router.py`.
3. Protect with `CurrentUser` or `Depends(require_permission(Permissions.X))` (see AUTHORIZATION_AND_RBAC.md).
4. Integration test in `tests/integration/`.
5. Frontend: types in `features/<feature>/types.ts`, call in `features/<feature>/api.ts` using `apiClient`.
