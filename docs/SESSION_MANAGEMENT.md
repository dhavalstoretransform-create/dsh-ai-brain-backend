# Session Management

## Lifetimes

| Item | Default | Setting | Notes |
|---|---|---|---|
| Access token | 15 min | `ACCESS_TOKEN_EXPIRE_MINUTES` (1–15) | In browser memory only |
| Refresh token | 7 days | `REFRESH_TOKEN_EXPIRE_DAYS` | Each refresh issues a new one |
| Session (family) | 30 days | `SESSION_MAX_LIFETIME_DAYS` | Absolute cap, however often refreshed |

A user who is active at least once a week stays signed in for up to 30 days, then must sign in again.

## Refresh cookie

```
Set-Cookie: dsh_refresh=<random>; HttpOnly; Secure; SameSite=Strict; Path=/api/v1/auth; Max-Age=604800
```

* `HttpOnly`: JavaScript (and any injected script) cannot read it.
* `Secure`: HTTPS only. Enforced by settings validation in staging and production.
* `SameSite=Strict`: not sent on requests started by other sites.
* `Path=/api/v1/auth`: sent only to the auth endpoints, never to the rest of the API.
* No `Domain` by default: bound to the API host only.

The frontend and API must be **same-site** (same registrable domain, e.g. `app.example.com` and
`api.example.com`, or `localhost:5173` and `localhost:8001`). If they are ever deployed on unrelated
domains, the cookie would need `SameSite=None`, and the CSRF design must be revisited.

## Rotation and reuse detection

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant A as API
    participant DB as PostgreSQL
    B->>A: POST /auth/refresh  (cookie R1, CSRF header, Origin)
    A->>DB: SELECT R1 by hash FOR UPDATE
    alt R1 active and not expired, user active
        A->>DB: insert R2 (same family); R1.revoked_reason = rotated, replaced_by = R2
        A-->>B: 200 new access token; Set-Cookie R2
    else R1 was already rotated (it was copied)
        A->>DB: revoke every token in the family (reuse_detected); audit
        A-->>B: 401; cookie cleared
    else unknown / expired / logged out / user inactive
        A-->>B: 401; cookie cleared
    end
```

* Only `SHA-256(token)` is stored. The raw value exists only in the cookie.
* The `FOR UPDATE` row lock serialises two refreshes of the same token: the second one sees `rotated`.
* Revoking a family also kills its access tokens, because every request checks that the token's
  `sid` family still has an active refresh token.

### Avoiding false reuse alarms in the browser

Two refreshes with the same cookie would look like theft. The frontend prevents this:

* Within a tab, all callers share one in-flight refresh promise (`services/auth-session.ts`).
* Across tabs, the refresh runs inside a Web Locks API lock (`navigator.locks`). A second tab waits,
  then refreshes with the already-rotated cookie, which the browser has updated.

## Revocation

| Event | What is revoked | `revoked_reason` |
|---|---|---|
| Refresh | The presented token (a new one replaces it) | `rotated` |
| Logout | The whole session (family) | `logout` |
| Reuse detected | The whole session | `reuse_detected` |
| Password change | All of the user's other sessions | `password_changed` |
| User deactivated | All of the user's sessions | `user_deactivated` |
| Refresh token expired | The session | `expired` |

Access tokens are not stored. They become unusable within one request of their session being revoked,
because `get_current_user` checks the session in the database.

## Housekeeping

Revoked and expired `refresh_tokens` rows and `login_attempts` rows older than the window no longer
matter, but they are not deleted automatically yet. `purge_expired_login_attempts()` exists; a
scheduled cleanup job (for both tables) belongs with the background-jobs work in a later stage.
