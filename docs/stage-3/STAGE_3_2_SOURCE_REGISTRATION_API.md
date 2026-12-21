# Stage 3.2 – Knowledge Source Registration API

Status: implemented and tested locally. Not yet deployed. No database migration is required.

This API registers and manages **knowledge sources**: websites, podcast shows and platforms, video
channels, documents and manual entries that may later supply content to the knowledge base. It
records **metadata only**. It never downloads, crawls or transcribes anything. A source is never
approved or activated on registration, and only an `active` source can ever reach an agent (Stage 3.1 rule).

## 1. Architecture

The API follows the modular monolith layout from Stages 2 and 3.1:

| Layer | File | Responsibility |
|---|---|---|
| Router | `app/api/v1/endpoints/knowledge_sources.py` | HTTP, explicit permission dependency per route, ETag/Location headers |
| Schemas | `app/modules/knowledge/schemas.py` | Request/response models (`extra="forbid"`), size limits |
| Service | `app/modules/knowledge/sources.py` | Business rules, permission re-check, deduplication, audit, transactions |
| URL validator | `app/modules/knowledge/url_validation.py` | Reusable normalisation and SSRF checks (no HTTP client) |
| Lifecycle | `app/modules/knowledge/constants.py` | `SOURCE_TRANSITIONS`, `REVIEWED_SOURCE_STATUSES` |

Existing Stage 3.1 tables are reused unchanged: `knowledge_sources`, `knowledge_source_references`,
`knowledge_documents` (read only, for reference checks) and `knowledge_audit_logs`.
`alembic check` reports no differences between the models and the migrations.

## 2. Endpoints

All paths are under `/api/v1/knowledge/sources`. All endpoints need a Bearer access token.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| POST | `` | `knowledge.manage` | Register a source (always `pending_review`) |
| GET | `` | `knowledge.manage` | List, with search, filters, sorting and pagination |
| GET | `/{source_id}` | `knowledge.manage` | Source detail |
| PATCH | `/{source_id}` | `knowledge.manage` | Update permitted metadata |
| POST | `/{source_id}/status` | `knowledge.approve` | Lifecycle change (approve, reject, activate, pause, archive) |
| POST | `/{source_id}/validate` | `knowledge.manage` | Structural and DNS check of the source URL (no fetch) |
| POST | `/{source_id}/references` | `knowledge.manage` | Record where the source or one of its documents is published |
| GET | `/{source_id}/references` | `knowledge.manage` | List references (paginated) |

### 2.1 Register: `POST /api/v1/knowledge/sources`

```json
{
  "name": "Dr. Sarah Hensley YouTube channel",
  "source_type": "video_platform",
  "base_url": "https://www.youtube.com/@Dr.SarahHensley?utm_source=share",
  "trust_level": "distribution",
  "ingestion_method": "reference_only",
  "sensitivity_level": "public",
  "canonical_source_id": "6c1f…",
  "description": "Official channel",
  "metadata": {"language": "en"}
}
```

| Field | Rules |
|---|---|
| `name` | required, 1–200 characters after trimming |
| `slug` | optional, `^[a-z0-9]+(-[a-z0-9]+)*$`, 2–100 characters, unique. If omitted it is derived from the name (`-2`, `-3` … on collision) |
| `source_type` | `website`, `document`, `podcast_show`, `podcast_platform`, `video_platform`, `manual_entry` |
| `base_url` | optional, ≤ 2048 characters. **Required** for `website`, `podcast_platform` and `video_platform`. Normalised and SSRF-checked (§5) |
| `trust_level` | `official`, `distribution`, `third_party`, `untrusted` |
| `ingestion_method` | `manual_upload`, `web_crawl`, `rss_feed`, `platform_api`, `transcript_import`, `reference_only` |
| `sensitivity_level` | `public`, `internal` (default), `confidential`, `restricted` |
| `canonical_source_id` | optional. Must exist, must not itself point to a canonical source (no chains), and must not be rejected or archived |
| `owner_user_id` | optional. Must be an existing, active user |
| `description` | ≤ 5000 characters |
| `metadata` | JSON object, ≤ 8 KiB serialised, keys 1–64 characters |

These fields are **rejected** (422) if sent: `status`, `id`, `created_by_id`, `updated_by_id`, `created_at`, `updated_at`, or any unknown field.

The response is `201 Created`, with a `Location` header and an `ETag`:

```json
{
  "id": "0b57c4dd-…",
  "name": "Dr. Sarah Hensley YouTube channel",
  "slug": "dr-sarah-hensley-youtube-channel",
  "source_type": "video_platform",
  "base_url": "https://www.youtube.com/@Dr.SarahHensley",
  "status": "pending_review",
  "trust_level": "distribution",
  "sensitivity_level": "public",
  "canonical_source_id": "6c1f…",
  "updated_at": "2026-12-21T10:53:22.43+00:00",
  "description": "Official channel",
  "ingestion_method": "reference_only",
  "owner_user_id": null,
  "created_by_id": "6f24…",
  "updated_by_id": "6f24…",
  "metadata": {"language": "en"},
  "created_at": "2026-12-21T10:53:22.43+00:00"
}
```

A URL that matches an existing source after normalisation returns `409 conflict`.

### 2.2 List: `GET /api/v1/knowledge/sources`

| Query | Values |
|---|---|
| `page` | 1–10 000, default 1 |
| `page_size` | 1–100, default 20 |
| `search` | 1–100 characters; case-insensitive substring of `name`. `%` and `_` are literal |
| `source_type`, `status`, `sensitivity_level`, `trust_level` | exact-match filters (the spec's "access level" filter is `sensitivity_level`) |
| `sort` | `created_at` (default), `updated_at`, `name` |
| `order` | `desc` (default), `asc` |

Ties are broken by `id`, so pagination is stable. The response is
`{"items": [...], "total": 4, "page": 1, "page_size": 20}`. Items are summaries (id, name, slug,
type, URL, status, trust, sensitivity, canonical id, updated_at). Metadata, creator ids and the
description appear only in the detail view.

### 2.3 Detail: `GET /api/v1/knowledge/sources/{source_id}`

Returns the detail shape with an `ETag` header. A malformed id returns `422`. An unknown id returns `404 not_found`.

### 2.4 Update: `PATCH /api/v1/knowledge/sources/{source_id}`

Permitted fields: `name`, `description`, `base_url`, `trust_level`, `ingestion_method`,
`sensitivity_level`, `canonical_source_id`, `owner_user_id`, `metadata`. Only fields that are
sent are changed.

* `status`, `slug`, ids, timestamps and unknown fields → `422`. Status changes go through §2.5 only.
* `null` for a required field (`name`, `trust_level` …) → `422`. `null` clears an optional field
  (`base_url` only where the type does not require a URL, `canonical_source_id`, `owner_user_id`).
* The URL is normalised, SSRF-checked and deduplicated, exactly as on registration.
* Archived sources cannot be edited (`409`).
* **Review reset:** if the source is `approved`, `active` or `paused` and any review-relevant field
  changes (`base_url`, `trust_level`, `ingestion_method`, `sensitivity_level`,
  `canonical_source_id`), the status goes back to `pending_review`. Someone holding
  `knowledge.approve` must re-approve it. This stops a manager from swapping the URL of an
  approved source without review.
* A request that changes nothing writes no audit row and keeps the ETag.
* **Optimistic concurrency:** send the `ETag` from a previous response in `If-Match`. If the
  source changed since then, the response is `412 precondition_failed`. On PATCH, `If-Match` is
  optional (omitting it means last write wins) and `*` always matches. Status changes are
  stricter (§2.5).

### 2.5 Lifecycle: `POST /api/v1/knowledge/sources/{source_id}/status`

```json
{"status": "rejected", "reason": "Not an official channel"}
```

Requires `knowledge.approve` (seeded for `owner` and `super_admin` only; **not** `admin`).
Allowed transitions:

| From | To |
|---|---|
| `pending_review` | `approved`, `rejected`, `archived` |
| `approved` | `active`, `archived` |
| `rejected` | `pending_review`, `archived` |
| `active` | `paused`, `archived` |
| `paused` | `active`, `archived` |
| `archived` | — (final) |

Any other transition returns `409`. Rejecting requires a `reason` (`422` otherwise). Reasons
are at most 500 characters after trimming (`422` beyond that), so the audit trail always holds
the whole reason.

**`If-Match` is mandatory here.** Send the `ETag` of the version you reviewed:

| `If-Match` | Result |
|---|---|
| missing, empty or `*` | `428 precondition_required`, nothing changes |
| does not match the current version | `412 precondition_failed`, nothing changes |
| matches (strong or `W/`-prefixed, or one entry of a list) | the decision is applied; the response carries the new `ETag` |

The row is locked (`SELECT … FOR UPDATE`), the ETag compared and the status written in a single
transaction. An approval therefore cannot land on a version edited after it was reviewed (for
example a URL an admin changed in the meantime), and two approvers racing on the same version
cannot both succeed. Permission (403) is checked before the precondition.

### 2.6 Validate URL: `POST /api/v1/knowledge/sources/{source_id}/validate`

No body. The endpoint runs the structural and DNS checks against the stored URL and returns:

```json
{
  "source_id": "0b57…",
  "url": "https://doctorsarahhensley.com/",
  "normalized_url": "https://doctorsarahhensley.com/",
  "valid": true,
  "checks": [
    {"check": "structure", "passed": true, "message": "Scheme, host, port and format are acceptable."},
    {"check": "dns", "passed": true, "message": "Every resolved address is publicly routable."}
  ],
  "resolved_addresses": ["93.184.216.34"],
  "fetch_performed": false,
  "checked_at": "2026-12-21T10:55:00Z"
}
```

A failed check returns `200` with `valid: false` and the failing check. This is a report, not a
request error. Internal addresses are never echoed back in `resolved_addresses`. A source with no
URL fails a `presence` check. Each run is audited (`source.url_validated`). The result does not
change the source's status.

### 2.7 References: `POST/GET /api/v1/knowledge/sources/{source_id}/references`

```json
{
  "reference_url": "https://www.youtube.com/watch?v=abc123&utm_source=share",
  "platform": "youtube",
  "reference_type": "episode",
  "external_id": "abc123",
  "document_id": "9e0a…",
  "is_canonical": true,
  "metadata": {}
}
```

* `reference_url` is normalised and SSRF-checked. It must be globally unique (`409`).
* `external_id` must be unique within the source (`409`).
* `document_id` must be an existing document that belongs to this source **or to its canonical
  source**. A YouTube copy of a podcast episode therefore points to the show's existing document,
  and **no duplicate episode is ever created**. The endpoint never creates documents.
* `is_canonical` requires a `document_id` (`422`). Each document has at most one canonical reference (`409`).
* `verification_status` is always `unverified` on creation and cannot be set by the client.
* Archived sources accept no new references (`409`).

### 2.8 Taxonomy association: not implemented

Stage 3.1 links taxonomies to **documents** only (`knowledge_document_taxonomies`). There is no
source–taxonomy table, so this stage adds no taxonomy endpoint and creates no taxonomy terms.
Adding one would need a reviewed migration and an owner decision (see §10).

## 3. Authentication

Standard Stage 2 Bearer access tokens (`Authorization: Bearer …`). The user, their roles and
permissions are re-loaded from the database on every request, so a deactivated user or a removed
permission takes effect immediately. These endpoints don't use cookies, so no CSRF header is
needed. Stage 2 authentication was not changed.

## 4. Authorization (RBAC)

* Every route declares `require_permission(...)` explicitly: default deny. The service functions
  check the same permission again, so a future internal caller cannot bypass it.
* Reuses Stage 2 permission codes only. **No new permission was created and no role was granted
  anything new.**

| Role | knowledge.manage | knowledge.approve | Effect |
|---|---|---|---|
| super_admin | ✔ | ✔ | everything |
| owner | ✔ | ✔ | everything |
| admin | ✔ | ✘ | register, list, read, edit, validate, references; **cannot change status** |
| coach | ✘ | ✘ | 403 on every endpoint |
| member | ✘ | ✘ | 403 on every endpoint |

Reads also require `knowledge.manage`, not `knowledge.read`. `knowledge.read` is held by every
role, including members and coaches, and source administration data (URLs, trust levels,
review state, internal metadata) is not for them.

## 5. URL validation and SSRF protection

`url_validation.py` is reusable by later ingestion stages. It makes **no HTTP requests**.

**Structural checks** (`check_url`, also applied on register, patch and references):

* Scheme `http` or `https` only. Port 80/443 only (default ports are removed).
* Rejects credentials (`user:pass@`), control characters, spaces, backslashes, malformed URLs and
  URLs over 2048 characters.
* Rejects **secret-style query parameters**, so a credential is never stored, audited or
  returned. Before checking, each parameter name is percent-decoded (repeatedly, to catch
  double encoding), NFKC-normalised and casefolded, and everything except letters and digits is
  removed. Parameters are split on `&` and `;`. A name is rejected when it:
  * equals `token`, `key`, `auth`, `authorization`, `sig`, `hmac`, `jwt`, `bearer`, `pwd`,
    `pass`, `otp`, or a session id (`sessionid`, `jsessionid`, `phpsessid`, `aspsessionid`);
  * ends with `token`, `secret`, `password`, `passwd`, `apikey`, `accesskey`, `accesskeyid`,
    `secretkey`, `privatekey`, `signature`, `credential` or `credentials` (covering
    `access_token`, `refresh_token`, `api_key`, `client_secret`, `AWSAccessKeyId` …); or
  * starts with `x-amz` or `x-goog` (signed-URL families).

  Pagination cursors (`pageToken`, `nextPageToken`, `prevPageToken`, `continuationToken`) and
  ordinary names (`author`, `authuser`, `keyword`, `sid`, `code` …) stay allowed. Secret words
  in a parameter *value* are fine. The error is one fixed message that never echoes the
  parameter name or value. The check runs before anything is stored or audited, on
  registration, PATCH, references and `/validate`. Fragments (`#access_token=…`) are always
  removed by normalisation and never stored.
* Rejects IP literals that are not globally routable: loopback, RFC 1918, CGNAT `100.64/10`,
  link-local (incl. `169.254.169.254` cloud metadata), `0.0.0.0`, multicast, reserved, IPv6
  `::1`, `fc00::/7`, `fe80::/10`. Also covers IPv4-mapped, 6to4 and Teredo IPv6 forms.
* Rejects numeric host forms that resolvers may treat as IPs (`2130706433`, `0x7f.1`, `127.1`,
  octal `0177.0.0.1`, leading zeros) and host names whose last label is numeric. Also rejects
  NAT64 (`64:ff9b::/96`), 6to4 and IPv4-mapped forms that embed a non-public IPv4 address,
  and deprecated IPv6 site-local `fec0::/10`.
* Only one unambiguous host form is accepted. Rejected: port `0`, percent-encoded hosts
  (`%31%32%37.0.0.1`), IPv6 zone identifiers (`%25eth0`), bracketed non-IPv6 hosts, names that
  break RFC 1123 (underscores, leading/trailing hyphens, labels over 63 or names over 253
  characters), invalid punycode, and Unicode that IDNA cannot map without loss (`ß`, zero-width,
  fullwidth or ideographic-dot characters).
* Rejects `localhost` and its variants, single-label hosts and internal suffixes (`.local`,
  `.localhost`, `.internal`, `.intranet`, `.lan`, `.home.arpa`, `.corp`).

**Normalisation** (used for deduplication): lowercase scheme and host, IDNA (punycode) host,
canonical IPv6 notation, default port removed, fragment removed, empty path → `/`, dot segments
removed (`/a/../b` → `/b`), percent-escapes upper-cased and unreserved escapes decoded
(`%7e` → `~`), tracking parameters removed (`utm_*`, `fbclid`, `gclid`, …), remaining query
parameters sorted. The path's case is preserved.

**DNS checks** (`UrlValidator.validate`, used by `/validate`): the host is resolved with a 3-second
timeout. A timeout, resolver error or empty answer fails the check, and so does any answer
that is not a valid IP address. **Every** address must be public. A mixed answer (one public, one private) is rejected,
because an attacker could pick which address is used. Each validation resolves again, so a name
that later rebinds to an internal address is detected on the next check.

**Redirects:** none are followed, because nothing is fetched. `validate_redirect()` applies the full
validation to each redirect hop (maximum 3), ready for a future fetcher.

**Rules for any future fetcher** (Stage 3.3+), set out in full in the module docstring:

1. Re-validate immediately before every fetch. Never reuse an old `/validate` result.
2. Pin the address: connect to an address `resolve_public()` returned, and never resolve the
   name again. Keep the host name for the `Host` header and TLS SNI/certificate checks.
3. Disable automatic redirects. Validate and pin each `Location` with `validate_redirect()`
   (at most 3 hops).
4. Ignore proxy environment variables (`trust_env=False`) unless a deliberate egress proxy
   enforces the same rules.
5. Enforce timeouts and size limits. Fetch only from `active` sources whose ingestion method
   allows it.
6. As defence in depth, also block private ranges in the egress firewall.

## 6. Error handling

Errors use the Stage 2 shape `{"error": {"code", "message", "request_id", "details"}}`.

| Status | Code | When |
|---|---|---|
| 401 | `not_authenticated` | missing/invalid token |
| 403 | `permission_denied` | missing permission |
| 404 | `not_found` | unknown source |
| 409 | `conflict` | duplicate URL/slug/reference, disallowed transition, archived source |
| 412 | `precondition_failed` | stale `If-Match` |
| 428 | `precondition_required` | status change without a specific `If-Match` |
| 422 | `validation_error` | bad payload, unknown/protected field, unsafe URL, malformed UUID |

Validation errors name the field but never echo the submitted value. A database unique-constraint
race is caught, the transaction is rolled back, and a `409` is returned.

## 7. Database interactions

* Each write runs as one transaction: the change and its `knowledge_audit_logs` row commit
  together or not at all.
* Updates and status changes take a row lock (`SELECT … FOR UPDATE`) before checking `If-Match`.
* Duplicates are checked in the service and also enforced by the Stage 3.1 unique indexes:
  `base_url` (partial), `slug`, `reference_url`, `(source_id, external_id)`, and one canonical
  reference per document.
* Audit actions: `source.registered`, `source.updated` (old/new values of changed fields only),
  `source.status_changed` (with reason), `source.url_validated`, `reference.registered`. The
  Stage 3.1 redaction of credential and content keys applies.
* No migration. No existing record is modified by this stage. The 10 seeded sources stay
  `pending_review`.

## 8. Security summary

* No auto-approval: registration forces `pending_review`; PATCH cannot set status; review-relevant
  edits reset approved/active sources; `admin` cannot change status.
* No content retrieval of any kind (no HTTP client was added; `fetch_performed` is always `false`).
* SSRF defences at registration, update, reference creation and validation time.
* Request size limits on every string and on `metadata`.
* No secrets, tokens or passwords are logged or returned. Audit rows record only the actor id,
  IP address and user agent.

## 9. Test coverage

All tests ran locally against the Docker `dsh_ai_brain_test` database with `REQUIRE_SERVICES=1`.

| File | Tests | Covers |
|---|---|---|
| `tests/unit/test_url_validation.py` | 240 | normalisation (dot segments, escapes, IDNA, IPv6), schemes, ports (incl. 0), credentials, IPv4/IPv6 private/loopback/link-local/site-local, IPv4-mapped, NAT64, 6to4, Teredo, numeric/octal/hex forms, percent-encoded hosts, zone IDs, ambiguous Unicode, internal names, DNS timeouts/errors/empty/garbage answers, mixed answers, rebinding, redirect hops, secret-style query parameters (case, encoding, double encoding, fullwidth, `;` separator, no-echo) and ordinary parameters that stay allowed |
| `tests/unit/test_knowledge_source_rules.py` | 25 | schema validation, protected fields, metadata limits, transition table, reason length 500/501 |
| `tests/integration/test_knowledge_sources_api.py` | 86 | register/list/get/patch/status/validate/references; 401/403/404/409/412/422/428; `If-Match` missing/`*`/stale/matching/weak/listed on status changes; approval after an edit rejected; concurrent approvals apply exactly once; secret URLs rejected and absent from tables and audit; reason 500 stored whole; per-role RBAC; admin cannot approve; review reset; pagination bounds; literal search; duplicate after normalisation; SSRF payloads; DNS rebinding; canonical references with no duplicate documents |

Full suite: **560 passed**. That is the 209 existing Stage 2 and Stage 3.1 tests, unchanged, plus
351 Stage 3.2 tests. Ruff lint and format checks pass, and `alembic check` reports no new operations.

## 10. Limitations and open decisions

* **Taxonomy on sources** is not supported by the schema (§2.8). This needs an owner decision and a migration.
* **Unique URL index** is exact-match on the normalised URL. URLs stored before Stage 3.2 (the
  seed) were already in normalised form, but rows written outside this API are not re-normalised.
* **DNS results can change** between `/validate` and any future fetch. The fetcher must pin the
  IP address (§5).
* **`If-Match` is optional on PATCH** (mandatory on status changes). Revisit if concurrent
  editing becomes common.
* **Secret detection is name-based.** A credential under an innocuous name (`?x=SECRET`) or in
  the path (`/feeds/SECRET/rss.xml`, `;jsessionid=` path parameters) cannot be recognised.
  Owners must not register private or tokenised feed URLs.
* **ETag** is derived from `updated_at`. Two writes within the same microsecond would share an
  ETag. That is acceptable for an admin UI.
* **IDNA 2008-only domains** written in punycode (e.g. `xn--zca.com`, which is `ß.com`) are
  rejected, because the standard-library IDNA 2003 codec cannot round-trip them. Common
  internationalised names (`bücher.example`) work. Supporting them fully would need the
  third-party `idna` package.
* **Underscores in host names** are rejected (RFC 1123). This is rare for public websites.
* **No delete endpoint.** Use the `archived` status instead (the history is preserved).
* **References** cannot be edited or verified yet (`verification_status` stays `unverified`).
  Verification belongs to a later ingestion stage.
* The frontend has not been updated for these endpoints.
