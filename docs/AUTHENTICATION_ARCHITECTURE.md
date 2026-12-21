# Authentication Architecture

How users prove who they are. For what they may do, see [AUTHORIZATION_AND_RBAC.md](AUTHORIZATION_AND_RBAC.md);
for refresh tokens and sessions, see [SESSION_MANAGEMENT.md](SESSION_MANAGEMENT.md); for request and response
examples, see [API_AUTHENTICATION.md](API_AUTHENTICATION.md).

## Overview

| Piece | Choice |
|---|---|
| Passwords | Argon2id (`argon2-cffi` defaults, RFC 9106 low-memory profile), rehashed on login if parameters change |
| Access token | JWT, HS256, signed with `SECRET_KEY`, 15 minutes (max 15), held in browser memory only |
| Refresh token | 256-bit random opaque string, 7 days, HttpOnly cookie, SHA-256 hash stored in PostgreSQL, rotated on every use |
| Session | One refresh-token family per login; the family id is the access token's `sid` claim |
| CSRF | SameSite cookie + Origin/Referer allow-list + required `X-CSRF-Protection: 1` header |
| Brute force | Failed logins counted per email and per IP in PostgreSQL; temporary blocks (429) |
| Registration | No public sign-up: accounts are created by users holding `users.create` |
| First admin | `python -m scripts.create_super_admin` (interactive, refuses if one exists) |

## Code map

| File | Responsibility |
|---|---|
| `app/core/security.py` | Password hashing and policy, access-token create/verify, refresh-token generate/hash. No FastAPI or DB imports |
| `app/modules/authentication/service.py` | Login, refresh (rotation, reuse detection), logout, password change |
| `app/modules/authentication/sessions.py` | Issue token pairs, find and revoke refresh-token families |
| `app/modules/authentication/rate_limit.py` | PostgreSQL-backed failed-login limiter |
| `app/modules/authentication/models.py` | `refresh_tokens`, `login_attempts` |
| `app/modules/authentication/principal.py` | `AuthenticatedUser`: the caller for one request |
| `app/api/deps.py` | `get_current_user`, `require_authenticated_user`, `require_permission`, `require_role` |
| `app/api/csrf.py` | `verify_csrf` for cookie-authenticated endpoints |
| `app/api/v1/endpoints/auth.py` | `/auth/*` routes and cookie handling |
| `scripts/create_super_admin.py` | Bootstrap the first super administrator |

## Login

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (React)
    participant A as API (FastAPI)
    participant DB as PostgreSQL
    B->>A: POST /api/v1/auth/login {email, password}<br/>Origin + X-CSRF-Protection: 1
    A->>A: verify_csrf (header present, Origin allowed)
    A->>DB: advisory lock for this email; count recent failures (email, IP)
    alt over the limit
        A->>DB: audit auth.login_rate_limited
        A-->>B: 429 rate_limited + Retry-After
    end
    A->>DB: SELECT user by email
    A->>A: Argon2id verify (dummy hash if no such user)
    alt wrong password / unknown email / inactive
        A->>DB: insert login_attempts row; audit auth.login_failed (reason)
        A-->>B: 401 "Invalid email or password."
    else success
        A->>DB: clear this email's failures; insert refresh_tokens row (hash only)<br/>audit auth.login_succeeded
        A-->>B: 200 {access_token, expires_in, user}<br/>Set-Cookie: dsh_refresh=…; HttpOnly; SameSite=Strict; Path=/api/v1/auth
    end
```

The client sees the same message and status for an unknown email, a wrong password and a disabled
account. A dummy Argon2 check runs for unknown emails, so response time does not reveal which emails
exist. The exact reason is recorded in the audit log only.

## Authenticated request

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant A as API
    participant DB as PostgreSQL
    B->>A: GET /api/v1/users  Authorization: Bearer <access token>
    A->>A: verify signature, alg, exp, iss, aud, type
    A->>DB: one query: user is active AND session (sid) not revoked/expired<br/>+ role names + permission codes
    alt not found
        A-->>B: 401 not_authenticated
    else missing permission
        A-->>B: 403 permission_denied
    else
        A-->>B: 200
    end
```

Roles and permissions are **not** in the token. Loading them on each request costs one query, and in
return deactivation, logout, password change and role changes take effect on the very next request
instead of when the token expires. With Neon, this query's latency depends on the distance between
the API server and the Neon region: deploy them in the same region.

## Access-token claims

| Claim | Meaning |
|---|---|
| `sub` | User id (UUID) |
| `sid` | Session id = refresh-token family id |
| `type` | Always `access` |
| `iss` / `aud` | `JWT_ISSUER` / `JWT_AUDIENCE`, both validated |
| `iat`, `nbf`, `exp` | Issue time, not-before, expiry (15 min); 10 s leeway for clock skew |
| `jti` | Unique token id |

The verifier only accepts the configured HMAC algorithm (the token's own `alg` header is not trusted,
so `alg=none` and algorithm-confusion tokens are rejected).

## Passwords

* Policy (`password_policy_violation`): 12–128 characters, no leading/trailing spaces, not in a small
  blocklist of common passwords, at least 4 distinct characters, must not contain the email name.
  No composition rules (NIST SP 800-63B). Applied when an account is created and when a password changes,
  never at login.
* Hashing runs in a worker thread, so it does not block the event loop.
* Changing a password (`POST /auth/password`) requires the current password and signs out every other
  session of that user.
* Password reset by email is not implemented yet (needs an email provider).

## First super administrator

```powershell
.\venv\Scripts\Activate.ps1
python -m scripts.create_super_admin
```

The script prints which database host it will write to, asks for email, name and password (hidden),
asks for confirmation, and refuses to run if a super administrator already exists. All further
accounts are created through `POST /api/v1/users` or `POST /api/v1/auth/register` by an administrator.
