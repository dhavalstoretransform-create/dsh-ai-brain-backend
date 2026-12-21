# Testing the API with Postman

This folder has two files to import into Postman:

| File | What it is |
|---|---|
| `DSH-AI-Brain-API.postman_collection.json` | All 35 requests, with example bodies and automatic checks |
| `DSH-AI-Brain-Local.postman_environment.json` | The server address, plus empty slots for your admin email and password |

The collection was checked with Newman, Postman's command-line runner, against a local server (with secure cookies on and off): 35 requests and 55 checks passed.

## 1. Before you start

1. Start the backend:

   ```powershell
   .\venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8001
   ```

2. Create the first admin account, once per database. The script asks for an email, a name and a password (at least 12 characters):

   ```powershell
   .\venv\Scripts\python.exe -m scripts.create_super_admin
   ```

No `.env` change is needed. The collection reads the refresh cookie from the response header and sends it back itself, so it works with the default `COOKIE_SECURE=true`.

## 2. Import and set up

1. In Postman, click **Import** (top left) and drag in both JSON files.
2. In the environment dropdown at the top right, select **DSH AI Brain - Local**.
3. Click the eye icon (or **Environments**), open **DSH AI Brain - Local**, and fill in:
   - `admin_email`: the email you used in `create_super_admin`.
   - `admin_password`: its password. Fill in the **Current value** column only; Postman does not sync that column to its cloud.
4. Click **Save**.

Leave `base_url` (`http://localhost:8001/api/v1`) and `origin` (`http://localhost:5173`) as they are. `origin` has to be one of the `CORS_ORIGINS` in `.env`, because the server rejects login and refresh requests from unknown origins.

## 3. Run the requests

**One at a time:** open **2. Auth → Login** and click **Send**. The access token is saved automatically, so every other request now works. Open any request and click **Send**; the **Test Results** tab at the bottom shows whether it passed.

**All at once:** right-click the collection, choose **Run collection**, then click **Run**. Every folder runs in order, and each request shows green (pass) or red (fail).

### How the tokens work

- **Login** returns an `access_token`, valid for 15 minutes. Postman saves it into the collection variable `access_token` and sends it as `Authorization: Bearer …` on every request.
- The **refresh token** comes back as an HttpOnly cookie named `dsh_refresh`. The Login and Refresh scripts copy it into the variable `refresh_token`. Requests to `/auth/refresh` and `/auth/logout` send it back as a `Cookie` header.
- When the access token expires (401 after 15 minutes), run **2. Auth → Refresh access token**, or Login again.
- Login, Refresh and Logout must carry `Origin` and `X-CSRF-Protection: 1` headers. These are already set on those requests; they protect browser users against CSRF.
- Postman's automatic cookie jar is turned off for these requests (request **Settings → Disable cookie jar**). It would otherwise send an old cookie alongside the one in the header.

## 4. Example for each endpoint

Paths below are relative to `{{base_url}}` = `http://localhost:8001/api/v1`. "Bearer" means the request needs `Authorization: Bearer {{access_token}}`; the collection adds it for you.

### Health (no login)

| Request | Expected |
|---|---|
| `GET /health` | `200 {"status": "healthy", ...}` |
| `GET /health/readiness` | `200` when PostgreSQL and Qdrant both answer, otherwise `503`, with a `checks` entry for each |

### Authentication

**Login**: `POST /auth/login`. Headers: `Origin: http://localhost:5173`, `X-CSRF-Protection: 1`.

```json
{ "email": "admin@example.com", "password": "your-admin-password" }
```

Response `200`, plus a `Set-Cookie: dsh_refresh=…; HttpOnly; Path=/api/v1/auth; SameSite=strict` header:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 900,
  "user": {
    "id": "7c203c2d-...", "email": "admin@example.com",
    "first_name": "Admin", "last_name": "User", "is_verified": true,
    "last_login_at": "2026-12-21T10:00:00Z",
    "roles": ["super_admin"],
    "permissions": ["users.read", "users.create", "..."]
  }
}
```

**Current user**: `GET /auth/me` (Bearer). Returns `200` with the same object as `user` above.

**Refresh**: `POST /auth/refresh`. No body. Headers: `Origin`, `X-CSRF-Protection: 1`, `Cookie: dsh_refresh={{refresh_token}}`.
Returns `200` with the same shape as Login and a **new** refresh cookie. The old refresh token stops working.

**Logout**: `POST /auth/logout`. Same headers as Refresh. Returns `204` and clears the cookie; the session is revoked.

**Change password**: `POST /auth/password` (Bearer). Returns `204`, and your other sessions are signed out.

```json
{ "current_password": "old-password-here", "new_password": "new-password-at-least-12" }
```

**Register**: `POST /auth/register` (Bearer, needs `users.create`). There is no public sign-up: only an admin can add users. Returns `201` with a user (default role `member`).

```json
{ "email": "new.person@example.com", "password": "Strong-password-123",
  "first_name": "New", "last_name": "Person" }
```

### Users (Bearer)

| Request | Body / query | Permission | Expected |
|---|---|---|---|
| `POST /users` | `{"email": "coach1@example.com", "password": "Strong-password-123", "first_name": "Ana", "last_name": "Lopez", "roles": ["coach"]}` | `users.create` | `201` user |
| `GET /users?page=1&page_size=20` | optional `search=ana`, `is_active=true` | `users.read` | `200 {"items": [...], "total": 3, "page": 1, "page_size": 20}` |
| `GET /users/{id}` | none | `users.read` | `200` user, or `404` |
| `PATCH /users/{id}` | any of `{"email", "first_name", "last_name", "roles", "is_verified"}`, e.g. `{"first_name": "Anna"}` | `users.update`. You can only assign roles whose permissions you hold, and you cannot change your own roles | `200` user |
| `PATCH /users/{id}/status` | `{"is_active": false}` | `users.deactivate` | `200` user; a deactivated user is signed out everywhere |

A user object looks like:

```json
{ "id": "…", "email": "coach1@example.com", "first_name": "Ana", "last_name": "Lopez",
  "is_active": true, "is_verified": false, "roles": ["coach"],
  "last_login_at": null, "created_at": "…", "updated_at": "…" }
```

It never contains a password or password hash.

### Roles (Bearer)

| Request | Body | Permission | Expected |
|---|---|---|---|
| `GET /roles` | none | `roles.read` | `200` list of `{"name", "description", "is_system", "permissions": [...]}` |
| `PUT /roles/{name}/permissions` | `{"permissions": ["knowledge.read"]}` | `roles.manage` | `200` updated role. This replaces the whole list. `super_admin` cannot be changed, and you can only grant permissions you hold yourself. |

Built-in roles: `super_admin` (all 10 permissions), `owner` (9), `admin` (8), `coach` (1), `member` (1).

### Error format

Every error has the same shape:

```json
{ "error": { "code": "validation_error", "message": "…", "details": [{ "field": "password", "message": "…" }] } }
```

| Status | When |
|---|---|
| 401 | Wrong email or password (always the same message), missing or expired token, revoked session |
| 403 | Missing permission, or a login/refresh/logout without a valid `Origin` and `X-CSRF-Protection` header (`csrf_rejected`) |
| 404 | User or role not found |
| 409 | Email already in use |
| 422 | Invalid body: weak password, unknown role, unknown field |
| 429 | Too many failed logins; wait for the `Retry-After` seconds |

## 5. What each folder shows

| Folder | What happens |
|---|---|
| 1. Health | Server and database checks |
| 2. Auth | Login, current user, refresh |
| 3. Users | Creates a test user (`postman-<number>@example.com`), lists, searches, edits, changes roles, deactivates and reactivates it, then registers one more |
| 4. Roles | Lists roles; re-saves the coach role with its original permission |
| 5. Expected errors | Each request is **meant** to fail with the status in its name; the checks pass when the server refuses correctly |
| 6. Reuse detection | Simulates a stolen refresh token: replaying an old token makes the server revoke the whole session, so `/auth/me` returns 401 afterwards |
| 7. Logout | Logs in, logs out, and shows that the tokens no longer work |
| 8. Change password | Changes your password and immediately changes it back |

## 6. Things to know

- **Use a test database if you can.** Each run of folder 3 creates two users. Users cannot be deleted through the API, only deactivated, so on your real Neon database they stay.
- **Failed logins are limited** to 5 per email per 15 minutes. "Login - wrong password" in folder 5 uses one of those. If you hit the limit you get `429`; wait for the time in the `Retry-After` header.
- **Folder 6 and 7 end your session on purpose.** Run **2. Auth → Login** again afterwards.
- **Folder 8 changes your real password.** If the run stops between the two requests, your password is the value of the collection variable `new_password` (`Postman-temporary-pass-2026`). Run "Change password back" or log in with that value.
- **If refresh returns 401 unexpectedly**, log in again: a refresh token works only once, and reusing an old one revokes the session (folder 6).
- **The access token lives only in Postman's collection variables.** Don't export the collection with current values and share it.

## Run it from the command line (optional)

Use a local test server and test account, not the real database:

```powershell
npx newman run docs/postman/DSH-AI-Brain-API.postman_collection.json `
  -e docs/postman/DSH-AI-Brain-Local.postman_environment.json `
  --env-var admin_email=you@example.com --env-var admin_password=your-password
```
