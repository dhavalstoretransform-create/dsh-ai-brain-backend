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

## 2. Authentication — Implemented (Stage 2)

Details: [AUTHENTICATION_ARCHITECTURE.md](AUTHENTICATION_ARCHITECTURE.md), [SESSION_MANAGEMENT.md](SESSION_MANAGEMENT.md).

* Passwords: Argon2id, NIST-style policy (12–128 chars, blocklist, no email name), rehash on login.
* Access tokens: HS256 JWT, 15 min max, `iss`/`aud`/`exp`/`type` validated, algorithm allow-list.
  No roles in the token; user, permissions and session status are loaded from PostgreSQL per request.
* Refresh tokens: 256-bit random, SHA-256 stored, HttpOnly + Secure + SameSite=Strict cookie scoped
  to `/api/v1/auth`, rotated on every refresh, reuse revokes the whole session, 30-day absolute cap.
* Generic login failures (same message, status and timing for unknown email / wrong password / disabled).
* No public registration; first super admin via an interactive script.
* CSRF on cookie endpoints: SameSite + Origin/Referer allow-list + required `X-CSRF-Protection` header.

## 3. Authorization (RBAC) — Implemented (Stage 2)

Details: [AUTHORIZATION_AND_RBAC.md](AUTHORIZATION_AND_RBAC.md).

* Roles and permissions stored in PostgreSQL; endpoints use `require_permission(...)`.
* Escalation rules: grant only permissions you hold, manage only users whose permissions are a subset
  of yours, never yourself; `super_admin` role fixed; last active super admin protected.
* Owner does not imply access to private member data; resource-level checks come with those records.
* Frontend route guards (`ProtectedRoute`) are UX only. **The backend authorizes every request.**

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

## 7. Rate limiting — Login implemented (Stage 2), rest planned

* **Login (implemented):** failed attempts stored in PostgreSQL (`login_attempts`), counted per email
  (default 5) and per IP (default 30) in a 15-minute sliding window. At the threshold, attempts are
  refused with 429 + `Retry-After` until failures age out: no permanent lockout. A per-email advisory
  lock stops parallel requests from slipping past the limit. Works across API instances.
* **Edge (planned):** per-IP request and body-size limits at the reverse proxy / gateway.
* **Expensive routes (planned):** chat/RAG token budgets and ingestion concurrency per user.
* Behind a proxy, run uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy>` so the client IP
  is real; the app never trusts `X-Forwarded-For` by itself.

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
* Planned: agent-turn audit entries (user, agent, tools, sources) in the `audit_logs` table added in Stage 2.

## 11. Audit log — Implemented (Stage 2)

`audit_logs` records: login succeeded / failed (with reason) / rate-limited, logout, token refresh,
token reuse detected, password change, user created / updated / activated / deactivated, role
assignment, role permission changes. Each entry has actor, target, IP, user agent and request id.
Credentials, tokens and authorization headers are never written (a key blocklist enforces this even
if a caller makes a mistake). Rows are append-only; actor/target references survive user deletion.

## Review findings (initial setup)

| # | Finding | Status |
|---|---|---|
| 1 | Original `requirements.txt` was UTF-16 encoded (unreadable by some tools) | Fixed: UTF-8, direct deps only |
| 2 | Backend had no `.gitignore` (venv/.env would be committed) | Fixed |
| 3 | Frontend `.gitignore` did not exclude `.env` | Fixed |
| 4 | Empty Git repository at drive root `D:\.git` covers every folder on `D:` | Left in place by owner decision; both projects have their own repos, which take precedence |
| 5 | No authentication endpoints yet; RBAC dependencies exist but no route uses them | Resolved in Stage 2 |
| 6 | No rate limiting yet | Login rate limiting done in Stage 2; edge limits planned |
| 7 | Stage 1: PostgreSQL and Qdrant containers | Ports bound to 127.0.0.1 only; compose refuses empty passwords/keys; Qdrant API key always on; SCRAM auth |
| 8 | Stage 1: secrets in logs | Formatter replaces DB password, Qdrant key and secret key with `[REDACTED]`; SQL parameters hidden; readiness exposes only `timeout`/`unavailable` |
| 9 | Stage 1: production Qdrant without key | Rejected by settings validation |
| 10 | Native PostgreSQL 18 service on this dev machine listens on 0.0.0.0:5432 (all interfaces) | Outside this project; recommend restricting `listen_addresses` or the firewall if it is not meant to be reachable from the network |

## Stage 2 security review

| Area | Result |
|---|---|
| Token storage | Access token in JS memory only; refresh token HttpOnly cookie; frontend bundle scanned: no localStorage/sessionStorage use |
| Password hashing | Argon2id, verified in tests (`$argon2id$` prefix); hashing off the event loop |
| CSRF | Three layers (SameSite, Origin allow-list, custom header); tested for missing header, missing/foreign/`null` Origin, foreign Referer |
| CORS | Explicit origins with credentials; preflight tested to deny other origins |
| Cookies | HttpOnly, SameSite=Strict, Path-scoped, Max-Age; `Secure` enforced in staging/production |
| Rotation / reuse | Rotation on every refresh; replay revokes the family and its access tokens (tested, also against a live server) |
| JWT validation | Algorithm allow-list, iss, aud, exp, nbf, type, required claims; `alg=none`, wrong key, tampering tested |
| Brute force | Per-email and per-IP limits in PostgreSQL, temporary only, audited |
| Privilege escalation | Grant/manage subset rules, self-change ban, fixed super_admin role, last-super-admin guard (tested) |
| User enumeration | Identical login failures incl. timing equalisation. Note: `POST /users` returns 409 for an existing email, but only to callers with `users.create` |
| Audit logging | All required events; secrets excluded and checked by a test |
| Secret exposure | No secrets in responses, logs or audit rows (tests scan for the passwords and tokens used) |
| Session revocation | Logout, deactivation, password change and reuse all take effect on the next request |

### Unresolved risks and follow-ups

1. **Access token in memory is readable by injected script.** Any XSS can still act as the user while
   the page is open. Mitigation is XSS prevention: add a strict Content-Security-Policy where the
   frontend is hosted (not set yet).
2. **No password reset or email verification flow.** `is_verified` exists but nothing sets it except
   admins; reset needs an email provider (later stage).
3. **No MFA.** Recommended for super_admin and owner accounts before production.
4. **Token and login-attempt tables grow.** No scheduled cleanup job yet (see SESSION_MANAGEMENT.md).
5. **IP-based limits depend on correct proxy configuration** (`--forwarded-allow-ips`). Misconfigured,
   all users may share one IP (false blocks) or the limit may be bypassable.
6. **Per-request authorization query.** Correct but latency-sensitive: keep the API and Neon in the same region.
7. **`SECRET_KEY` signs all access tokens.** Rotating it signs everyone out; there is no key-id based rotation yet.
8. **Failed-login audit rows store the email typed**, which is personal data: include `audit_logs` in
   the data-retention policy.
