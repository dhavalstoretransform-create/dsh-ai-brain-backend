# Security Architecture

Status legend: **Implemented** (in code and tested) · **Prepared** (structure exists, finished in a later stage) · **Planned** (design only).

## 1. Configuration and secrets — Implemented

* All configuration comes from environment variables (`app/core/config.py`), validated at startup.
* Secrets (`SECRET_KEY`, `DATABASE_URL`, `QDRANT_API_KEY`, `LLM_API_KEY`) are `SecretStr`: masked in
  `repr`, logs and tracebacks.
* Startup fails if `SECRET_KEY` is shorter than 32 chars or a known placeholder, if `DATABASE_URL`
  is not `postgresql+asyncpg://`, or if production has `APP_DEBUG=true` or wildcard CORS.
* `.env` and `.env.*` are git-ignored in both repositories; only `.env.example` (placeholders) is committed.
* Production: inject secrets from the hosting platform's secret manager, not from a file on disk.
  Rotate `SECRET_KEY` by deploying a new value (invalidates all tokens).
* The frontend holds no secrets: every `VITE_*` value is public by definition.

## 2. Authentication — Prepared

* Built-in JWT (`app/core/security.py`): HS256, explicit algorithm allow-list (the token's own `alg`
  header is not trusted), required `sub/exp/iat/type` claims, issuer check, `jti` for revocation.
* Access tokens 15 min (max 60); refresh tokens 7 days (max 30). A refresh token is rejected where an
  access token is expected.
* Passwords hashed with Argon2id (`argon2-cffi`).
* Planned: login/refresh/logout endpoints, refresh tokens in httpOnly cookies with rotation and a
  revocation list, login throttling and account lockout.

## 3. Authorization (RBAC) — Prepared

* Roles: `admin`, `editor`, `member` (`app/modules/authentication/schemas.py`).
* `get_current_principal` builds a `Principal` from a verified token, discarding unknown roles.
* `require_roles(...)` dependency enforces roles per endpoint (tested for 401/403/200).
* Frontend route guards (`ProtectedRoute`) are UX only. **The backend authorizes every request.**
* Planned: object-level checks in services (e.g. a user can only read their conversations).

## 4. Transport and browser protections — Implemented

* CORS: explicit origin allow-list, limited methods/headers.
* Headers on every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`.
* Production: TLS terminated at the proxy/load balancer; add HSTS there.
* API docs (`/docs`, `/redoc`, OpenAPI) are disabled when `APP_ENV=production`.

## 5. Input validation and error responses — Implemented

* All request bodies/params are Pydantic models; invalid input returns 422 with field names only,
  never the submitted values.
* Unhandled exceptions return a generic `internal_error`; stack traces and provider/database messages
  go to logs only.
* `X-Request-ID` from clients is accepted only if it matches `[A-Za-z0-9._-]{8,64}` (prevents log injection).

## 6. Logging — Implemented

* JSON logs outside development, each line with `request_id`.
* Keys containing `password`, `secret`, `token`, `api_key`, `authorization`, `cookie` are redacted
  from structured log context.
* SQL echo is disabled (it would log bound parameters).
* Never log request bodies, prompts with personal data, or full LLM responses at INFO level.

## 7. Rate limiting — Planned

Two layers:

1. **Edge** (reverse proxy / API gateway): per-IP request limits and body-size limits for all routes.
2. **Application**: per-user and per-route limits for expensive or sensitive routes: login
   (e.g. 5/min/IP+username), chat/RAG (tokens per user per day), ingestion jobs (per user concurrent jobs).
   Use a Redis-backed limiter when multiple workers run; return 429 with the standard error shape.

LLM cost control (per-user token budgets) is part of the same mechanism.

## 8. Prompt-injection defense — Planned

Untrusted text enters through ingested documents, websites, transcripts and user messages. Controls:

* **Separate instructions from data.** System/agent instructions are fixed server-side; retrieved
  content is placed in clearly delimited context blocks and labelled as untrusted reference material.
* **Least privilege for the model.** The LLM cannot call anything except allow-listed, typed tools
  for the current agent; tool arguments are validated by Pydantic; no raw SQL, shell, or arbitrary URLs.
* **Authorization outside the model.** Access filters are applied in code before retrieval
  (`allowed_collections`), so an injected "ignore previous instructions" cannot widen data access.
* **Output validation.** Responses are checked (schema, citations reference retrieved chunks, no
  secrets/system prompt leakage) before being returned.
* **Ingestion hygiene.** Strip scripts/hidden text during extraction; record source provenance; allow
  admins to quarantine a source.
* **Evaluation.** `tests/evaluation` will include an injection test set run before releases.

## 9. Knowledge-source access filtering — Prepared

* Every knowledge source belongs to a collection with an access scope.
* Effective scope for a query = user's permitted collections ∩ agent's `knowledge_collections`.
* `VectorStore.search` requires `allowed_collections`; vector payloads carry `collection` and ACL
  metadata so Qdrant filters server-side.

## 10. Agent permission boundaries — Prepared

* `AgentConfig` declares `knowledge_collections`, `allowed_tools`, `allowed_roles`; everything else
  is denied (`ensure_tool_allowed`, `ensure_collection_allowed`).
* Agents never receive database sessions or provider clients directly; they act only through tools
  implemented as service calls with their own authorization checks.
* Planned: audit log table recording user, agent, tools, sources, request id for every agent turn.

## Review findings (initial setup)

| # | Finding | Status |
|---|---|---|
| 1 | Original `requirements.txt` was UTF-16 encoded (unreadable by some tools) | Fixed: UTF-8, direct deps only |
| 2 | Backend had no `.gitignore` (venv/.env would be committed) | Fixed |
| 3 | Frontend `.gitignore` did not exclude `.env` | Fixed |
| 4 | Empty Git repository at drive root `D:\.git` covers every folder on `D:` | Left in place by owner decision; both projects have their own repos, which take precedence |
| 5 | No authentication endpoints yet; RBAC dependencies exist but no route uses them | Expected; authentication stage |
| 6 | No rate limiting yet | Planned (section 7) |
