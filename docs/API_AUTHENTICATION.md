# Authentication and User API

Base path: `/api/v1`. Errors use the standard shape
`{"error": {"code", "message", "request_id", "details"?}}`. All responses from `/auth/*` carry
`Cache-Control: no-store`.

## Headers

| Header | When |
|---|---|
| `Authorization: Bearer <access token>` | Every endpoint except login, refresh, logout and health |
| `X-CSRF-Protection: 1` | login, refresh, logout (cookie endpoints) |
| `Origin` (sent by browsers) | login, refresh, logout: must be in `CORS_ORIGINS` (or `Referer` from one) |
| Cookie `dsh_refresh` | Sent automatically by the browser to `/api/v1/auth/*` (needs `withCredentials`) |

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/login` | CSRF | Sign in; returns access token, sets refresh cookie |
| POST | `/auth/refresh` | CSRF + cookie | New access token; rotates the refresh cookie |
| POST | `/auth/logout` | CSRF + cookie | End the session; clears the cookie (always 204) |
| GET | `/auth/me` | Bearer | Current user, roles, permissions |
| POST | `/auth/password` | Bearer | Change own password; signs out other sessions |
| POST | `/auth/register` | `users.create` | Create an account (admin-only, no public sign-up) |
| GET | `/users` | `users.read` | List users (paginated, searchable) |
| GET | `/users/{id}` | `users.read` | One user |
| POST | `/users` | `users.create` | Create a user (same as `/auth/register`) |
| PATCH | `/users/{id}` | `users.update` | Edit name, email, verified flag, roles |
| PATCH | `/users/{id}/status` | `users.deactivate` | Activate / deactivate |
| GET | `/roles` | `roles.read` | Roles and their permissions |
| PUT | `/roles/{name}/permissions` | `roles.manage` | Replace a role's permissions |

## Examples

### Login

```http
POST /api/v1/auth/login
Origin: http://localhost:5173
X-CSRF-Protection: 1
Content-Type: application/json

{"email": "ada@example.com", "password": "correct horse battery staple"}
```

```http
HTTP/1.1 200 OK
Cache-Control: no-store
Set-Cookie: dsh_refresh=Zk3…; HttpOnly; Max-Age=604800; Path=/api/v1/auth; SameSite=strict; Secure

{
  "access_token": "eyJhbGciOiJIUzI1NiIs…",
  "token_type": "bearer",
  "expires_in": 900,
  "user": {
    "id": "2f6c…", "email": "ada@example.com", "first_name": "Ada", "last_name": "Lovelace",
    "is_verified": true, "last_login_at": "2026-12-21T09:15:00Z",
    "roles": ["admin"],
    "permissions": ["agents.manage", "knowledge.manage", "knowledge.read", "roles.read",
                    "users.create", "users.deactivate", "users.read", "users.update"]
  }
}
```

Failures: `401 not_authenticated` "Invalid email or password." (same for unknown email, wrong password,
disabled account) · `429 rate_limited` with `Retry-After: <seconds>` · `403 csrf_rejected` · `422 validation_error`.

### Refresh

```http
POST /api/v1/auth/refresh
Origin: http://localhost:5173
X-CSRF-Protection: 1
Cookie: dsh_refresh=Zk3…
```

`200` returns the same body as login and a new `Set-Cookie`. `401` "Your session has expired. Please
sign in again." clears the cookie (`Max-Age=0`).

### Logout

```http
POST /api/v1/auth/logout
Origin: http://localhost:5173
X-CSRF-Protection: 1
Cookie: dsh_refresh=Zk3…
```

`204 No Content`, cookie cleared.

### Create a user

```http
POST /api/v1/users
Authorization: Bearer eyJ…
Content-Type: application/json

{"email": "coach@example.com", "password": "a long enough passphrase",
 "first_name": "Grace", "last_name": "Hopper", "roles": ["coach"]}
```

`201` returns the user (never the password or hash). `403` if you may not assign one of the roles,
`409` if the email exists, `422` for a weak password, unknown role or unexpected field.

### List users

```http
GET /api/v1/users?page=1&page_size=20&search=grace&is_active=true
Authorization: Bearer eyJ…
```

```json
{"items": [{"id": "…", "email": "coach@example.com", "first_name": "Grace", "last_name": "Hopper",
            "is_active": true, "is_verified": false, "roles": ["coach"], "last_login_at": null,
            "created_at": "…", "updated_at": "…"}],
 "total": 1, "page": 1, "page_size": 20}
```

`page_size` is 1–100. `search` matches email, first or last name (case-insensitive, literal text).

### Change roles / deactivate

```http
PATCH /api/v1/users/{id}          {"roles": ["admin"]}
PATCH /api/v1/users/{id}/status   {"is_active": false}
```

Deactivation revokes all of the user's sessions immediately. `409` if it would remove the last active
super administrator; `403` for yourself or for a user with permissions you lack.

### Role permissions

```http
PUT /api/v1/roles/coach/permissions
Authorization: Bearer eyJ…

{"permissions": ["knowledge.read", "knowledge.manage"]}
```

## Calling the API from a script (curl)

```bash
curl -c jar -H "Origin: http://localhost:5173" -H "X-CSRF-Protection: 1" \
     -H "Content-Type: application/json" \
     -d '{"email":"ada@example.com","password":"…"}' http://localhost:8001/api/v1/auth/login
```

The cookie is `Secure` by default; over plain `http://` a non-browser client will not send it back
unless `COOKIE_SECURE=false` (local development only).
