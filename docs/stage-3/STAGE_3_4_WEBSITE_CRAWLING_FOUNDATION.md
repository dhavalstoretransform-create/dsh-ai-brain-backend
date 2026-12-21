# Stage 3.4 – Website Source Registration and Crawling Foundation

Stage 3.4 discovers the page URLs of approved website sources and records them in a registry. It
stays inside configured, bounded limits. It does **not** extract, store or index page content.
Stage 3.5 (content extraction) will build on the registry this stage produces.

Branch: `stage-3.4-website-crawling-foundation`, created from `stage-3.3-document-upload`
because the Stage 3.2 and 3.3 pull requests are not yet merged into `main`.

## 1. Architecture

```
API (FastAPI, knowledge.manage)          Worker process (python -m app.workers.crawler)
  PUT  crawl-config ─┐                     claim job (FOR UPDATE SKIP LOCKED, lease)
  POST crawl-jobs    │  PostgreSQL         │
  POST start/pause/  ├─► website_crawl_*  ◄┤ checkpoint (lease fencing) before every write
       resume/cancel │  tables             │ SafeFetcher ─► DNS check ─► pinned IP + SNI
  GET  jobs/events/  ┘                     │   robots.txt · sitemaps · HTML links
       pages                               └ CrawlScope (allowlist, patterns, trap guards)
```

The new module is `app/modules/crawling/`:

| File | Responsibility |
|---|---|
| `constants.py` | Job statuses, transitions, page statuses, robots policies, all hard limits |
| `models.py` | `WebsiteCrawlConfig`, `WebsiteCrawlJob`, `WebsiteCrawlJobEvent`, `WebsiteCrawlPage` |
| `scope.py` | Domain allowlist (exact hosts), URL acceptance, glob patterns, trap heuristics |
| `fetcher.py` | SSRF-safe HTTP fetcher: per-request DNS validation, IP pinning, manual redirects, size limits |
| `robots.py` | RFC 9309 parser and matcher, response policy table, per-origin cache |
| `sitemaps.py` | Hardened sitemap XML parser (stdlib expat, DTDs refused) |
| `links.py` | HTML link and basic metadata extraction (stdlib `html.parser`) |
| `service.py` | Admin operations: crawl config, job create/start/pause/resume/cancel, listings, audit |
| `worker.py` | Job claiming, lease fencing, discovery loop, structured logs and counters |
| `schemas.py` | Request and response models |

Also added:
- `app/api/v1/endpoints/knowledge_crawling.py`: the routes.
- `app/workers/crawler.py`: the worker entry point.

No content is stored. No `knowledge_documents` or `knowledge_document_versions` rows are created.
Qdrant, embeddings and agents are not touched.

### Reused, not duplicated

- `KnowledgeSource` stays the only source registry.
- The Stage 3.2 lifecycle is unchanged: `SOURCE_TRANSITIONS`, `REVIEWED_SOURCE_STATUSES`, and
  `sources._get` (`FOR UPDATE` + `populate_existing`).
- `url_validation.check_url` and `UrlValidator.resolve_public` are the only URL and DNS
  validators. The crawler calls them on every request.
- `require_permission`, `knowledge.manage` and `knowledge.approve`. No new permission system.
- `record_knowledge_event` and `redact`, for the audit trail.
- `kms_append_only()` from migration 0003 protects the new events table.
- `app.core.logging`: JSON logs, key redaction and secret scrubbing.
- `ingestion_jobs` is left unchanged. Its status set (no `pending` or `paused`), its transitions
  and its lack of lease columns do not fit crawling. Changing them would alter Stage 3.1 behaviour.

## 2. Source configuration

A website source is still registered through `POST /api/v1/knowledge/sources` with:
- `source_type: website`
- `ingestion_method: web_crawl`
- a `base_url`, validated by the Stage 3.2 rules.

It always starts as `pending_review`.

Crawl settings are a 1:1 child row (`website_crawl_configs`, primary key = `source_id`). They are
set with `PUT /knowledge/sources/{id}/crawl-config`.

- Only `website` sources can be configured. Configuring an archived or rejected source returns 409.
- **Review reset.** Changing the crawl scope of an `approved`, `active` or `paused` source sends it
  back to `pending_review`. Creating the configuration counts as a scope change. Scope fields are:
  - `allowed_domains`, `allowed_subdomains`
  - `include_patterns`, `exclude_patterns`
  - `max_depth`, `max_pages`
  - `robots_policy`, `sitemap_discovery`

  Operational settings (rate, timeouts, size, user agent, `enabled`) do not reset review.
- A crawl can start only when all of these hold:
  - the source is `active`;
  - the source is a `website` with ingestion method `web_crawl`;
  - the configuration exists and is `enabled`.

  Nothing in Stage 3.4 approves or activates a source. That stays with
  `POST /knowledge/sources/{id}/status`, which requires `knowledge.approve` and a mandatory
  `If-Match`.

## 3. Domain restrictions

- `allowed_domains` lists explicit host names. It defaults to the host of `base_url`, which must be
  allowed.
- `allowed_subdomains` lists explicit subdomain hosts. Each must be a label-boundary subdomain of an
  allowed domain (`is_subdomain_of` compares whole labels).
- If `base_url` is a subdomain (for example `www.example.com`), it must be listed explicitly.
- At run time, matching is **exact equality** on parsed, lowercased, IDNA (punycode) host names.
  There is no suffix matching, so `evil-example.com`, `example.com.attacker.com`,
  `attacker-example.com` and `www.example.com` (when not listed) never match `example.com`.
- Hosts are normalised with the Stage 3.2 rules: IDNA lossless round trip, RFC 1123 labels, no
  numeric forms. IP addresses, wildcards, ports, paths and `localhost`/internal suffixes are refused.
- The allowlist is checked again before **every** network request, every redirect hop included.

## 4. SSRF protections

`SafeFetcher` applies these steps to every request: page, robots.txt, sitemap and each redirect
hop.

1. `check_url`. Only http/https; only ports 80/443; no credentials; no secret-style query
   parameters; normalisation. Then the exact-host allowlist.
2. **DNS is resolved at request time** by `UrlValidator.resolve_public`. *Every* answer must be
   publicly routable. A single private answer rejects the request, because a DNS-rebinding
   attacker controls which answer gets used.
3. **IP pinning.** The request URL contains the validated IP literal, so neither httpx nor the OS
   resolves the name again. The `Host` header carries the original name. For https the
   `sni_hostname` extension carries it too, and httpcore passes that as `server_hostname`. TLS
   therefore verifies the certificate against the real name (`CERT_REQUIRED`, `check_hostname`).
4. **No automatic redirects** (`follow_redirects=False`). Each `Location` is resolved and passes
   steps 1–3 again: revalidated, re-resolved and re-pinned. There are at most 3 hops.
5. **Proxies are ignored.** `trust_env=False` on both client and transport, so `HTTP(S)_PROXY`,
   `NO_PROXY`, `SSL_CERT_FILE` and `.netrc` have no effect.
6. **No connection reuse.** Each request gets a fresh client and transport with
   `max_keepalive_connections=0` and `retries=0`. A pooled connection opened for one
   host/IP/SNI can never serve another, and httpx never reconnects outside these checks.
7. **Timeouts.** Connect, read, write and pool timeouts, plus a total deadline for each hop.
8. **Size limits while streaming.** The body is read raw (`aiter_raw`) and decompressed here
   (gzip and deflate only). Both the bytes received and the bytes decompressed are capped, so
   gzip bombs stop at the limit. Brotli, zstd and stacked encodings are refused. A declared
   `Content-Length` above the limit is refused before reading.
9. **Clean errors.** Errors are short codes (`dns_rejected`, `domain_not_allowed`, `too_large`
   and so on). Resolved addresses never appear in errors, job events or API responses. The
   `httpx` logger is raised to WARNING so request lines (full URL, pinned IP) are not logged.
10. **Firewall guidance.** Run workers behind an egress firewall that blocks RFC 1918, loopback,
    link-local (including 169.254.169.254), CGNAT and IPv6 ULA/link-local ranges. This is defence
    in depth: the worker enforces the same rules itself.

Registration-time validation is not relied on. The URL and DNS checks run at fetch time.

## 5. robots.txt

robots.txt is fetched only through `SafeFetcher`, from `scheme://host/robots.txt` of an allowed
host. Its redirects therefore stay on the allowlist. A redirect off-domain or to a private address
counts as a fetch failure.

- **User-agent matching.**
  - The product token is the configured User-Agent up to the first `/`, compared
    case-insensitively with each group's token. There is no substring matching.
  - All groups that name the token are merged. Otherwise all `*` groups are merged. Otherwise
    everything is allowed.
  - Rules before any `User-agent` line are ignored.
- **Rule matching.**
  - The longest matching pattern wins; on a tie, `Allow` wins.
  - `*` matches any sequence. A trailing `$` anchors the end of the path.
  - An empty `Disallow` matches nothing. `/robots.txt` itself is always allowed.
- **Percent-encoding.** Paths and patterns are compared in one canonical form: UTF-8
  percent-encoding, uppercase hex, unreserved escapes decoded, reserved escapes (`%2F`) kept. So
  `/café`, `/caf%c3%a9` and `/caf%C3%A9` are equal, and `/a%2Fb` is not `/a/b`.
- **No regex.** Matching is a linear wildcard scan, so a hostile robots.txt cannot cause
  catastrophic backtracking.
- **Crawl-delay.**
  - It is respected, capped at 60 s.
  - The effective delay between requests is `max(1/requests_per_second, crawl-delay)`.
  - `Sitemap:` lines are collected (at most 50).
- **Cache.** Per origin, user agent and policy, inside each worker process. A received file is
  kept 24 h; failures, 429 and 5xx are kept 10 min. Every run records one `robots` job event per
  origin (outcome and reason).

| Response | `respect` (default) | `strict` |
|---|---|---|
| 200, parsable | rules apply | rules apply |
| 200, binary (NUL bytes) | disallow all | disallow all |
| 404, 410 | allow all | allow all |
| 401, 403 | disallow all † | disallow all |
| other 4xx | allow all (RFC 9309) | disallow all |
| 429, 5xx | disallow all | disallow all |
| any other status (204, 304 …) | disallow all | disallow all |
| timeout, DNS failure, connect error | disallow all | disallow all |
| redirect off-domain / to private address / too many hops | disallow all | disallow all |
| larger than 500 KiB | disallow all † | disallow all |

† Stricter than RFC 9309, which allows crawling after 401/403 and asks crawlers to parse the
first 500 KiB of an oversized file.

There is deliberately no "ignore robots" option, and applicable disallows are never silently
skipped. robots.txt is a courtesy protocol, **not** a security boundary. The SSRF checks and the
allowlist are the boundary.

## 6. Sitemap discovery

Enabled per source with `sitemap_discovery` (default on). It runs once per job; a `sitemap`
event marked `done` makes it idempotent across pauses and crashes.

- **Candidates.** The `Sitemap:` URLs from robots.txt, plus `/sitemap.xml` of the seed origin.
  Each one is fetched through `SafeFetcher`, so a sitemap on a non-allowed host is never contacted.
- **Index nesting.** Sitemap indexes are followed up to 2 levels (index → sitemap → stop). At most
  50 sitemap files are fetched per job.
- **Size limits.** At most 10 MiB on the wire *and* 10 MiB decompressed. That applies both to
  `Content-Encoding: gzip` and to `.xml.gz` files (detected by the gzip magic bytes and
  decompressed with `gunzip_bounded`). There are at most 50,000 `<loc>` entries per file (protocol
  limit), each at most 2048 characters.
- **XML hardening.**
  - Any `<!DOCTYPE>` aborts parsing. That blocks external entities (XXE), parameter entities and
    entity expansion ("billion laughs").
  - Parameter entity parsing is set to NEVER, and the entity, notation and external-entity
    handlers all raise.
  - Only `<urlset>` and `<sitemapindex>` roots are accepted, and only `<loc>` elements in the
    sitemap namespace (or none).
- **URL checks.** Every page URL passes `CrawlScope.check`: allowlist, SSRF structure rules,
  patterns and trap heuristics. Sitemaps cannot widen the allowlist. Entries are recorded with
  discovery method `sitemap`. Only URLs are extracted; no content.

## 7. Internal link discovery

For an HTML 200 response (`text/html` or `application/xhtml+xml`) at depth below `max_depth`:

- **Extracted.** `<a href>` and `<area href>` (at most 1000 per page) and `<title>` (truncated to
  300 characters). Script contents are never executed or parsed as markup.
- **Skipped.** Links with `rel="nofollow"`. Every link on pages marked `<meta name="robots"
  content="nofollow|none">` or `X-Robots-Tag: nofollow`.
- **`<base href>`.** Used for resolution only when it is itself in scope.
- **`<link rel="canonical">`.** Stored as `canonical_url` only when in scope. It is never followed
  in place of the page URL.
- **Normalisation.** Relative URLs resolve against the final URL (or base). Then `check_url`
  normalises them: drops fragments and tracking parameters, sorts the query, removes dot segments.
- **Rejected.** `javascript:`, `data:`, `mailto:`, `file:`, `tel:`, `ftp:`, `vbscript:` and
  `blob:` (including whitespace-obfuscated forms); external hosts; private IPs; non-standard ports;
  secret query parameters.
- **Deduplication.** Within a page by set; across the job by the unique `(source_id, url_hash)`
  upsert.
- **Trap guards.**
  - More than 20 path segments is rejected.
  - A path segment repeated more than 3 times is rejected.
  - More than 10 query parameters is rejected.
  - At most 50 query-string variants of one path are followed per run (pagination and
    calendars).
  - `max_depth` and `max_pages` always apply.

## 8. Crawl configuration

| Field | Default | Bounds (schema = CHECK constraint) |
|---|---|---|
| `enabled` | `false` | must be `true` to create or start jobs |
| `allowed_domains` | host of `base_url` | 1–20 host names |
| `allowed_subdomains` | `[]` | ≤ 20, each under an allowed domain |
| `max_depth` | 3 | 0–10 |
| `max_pages` | 500 | 1–10,000 per job |
| `requests_per_second` | 1.0 | 0.05–5 |
| `concurrency` | 1 | 1–4 (upper bound; the worker currently fetches sequentially) |
| `connect_timeout_seconds` | 5 | 1–30 |
| `read_timeout_seconds` | 15 | 1–60 |
| `max_response_bytes` | 2 MiB | 64 KiB–10 MiB |
| `user_agent` | `DSH-AI-Brain-Crawler/0.1` | 3–200 printable characters, product-token format |
| `sitemap_discovery` | `true` | — |
| `robots_policy` | `respect` | `respect` or `strict` (no "ignore") |
| `include_patterns` / `exclude_patterns` | `[]` | ≤ 50 globs, each ≤ 200 characters, starting with `/` |

Patterns are shell-style globs on the path (`fnmatchcase`), not regular expressions, so an
operator cannot introduce ReDoS. A configuration whose patterns would exclude `base_url` itself
is refused with 422.

## 9. Crawl job lifecycle

```
            start              claim               complete
 pending ─────────► queued ─────────► running ─────────────► completed
    │                 │  ▲               │  │
    │cancel     pause │  │resume         │  └─► failed (error_code)
    ▼                 ▼  │      pause    ▼
 cancelled ◄────── paused ◄──────────────┘      (cancel from any active state)
```

- **Transitions.** `JOB_TRANSITIONS` is enforced in `service.move`; anything else returns 409.
  `completed`, `failed` and `cancelled` are final: retrying means creating a new job.
- **One active job per source.** Enforced twice:
  - The API checks it with the source row locked.
  - The partial unique index `uq_website_crawl_jobs_active_source` on
    `status IN (pending, queued, running, paused)` backs it up.
- **Starting and resuming.** `start` (pending → queued) and `resume` (paused → queued) check again
  that the source is crawlable. `pause` and `cancel` clear the lease, which fences out a running
  worker at its next checkpoint. Cancel is always allowed, even for an archived source.
- **Frozen configuration.** At creation, the job stores `config_snapshot` (all settings plus
  `seed_url`). The worker reads **only** the snapshot. Later configuration edits, including direct
  database edits, cannot widen a running job. Live state is read only to *stop*: source no longer
  `active` gives `failed/source_not_crawlable`; configuration disabled gives `failed/crawl_disabled`.
- **Progress.** Counters on the job: `pages_discovered`, `pages_fetched`, `pages_failed`,
  `urls_rejected`, `robots_blocked`, `bytes_downloaded`.
- **Events.** Append-only `website_crawl_job_events`: `created`, `status_changed`,
  `lease_recovered`, `robots`, `sitemap`, `progress` (final summary with rejection counts),
  `warning`, `error`.

## 10. Discovered page registry

`website_crawl_pages` has one row per normalised URL per source, unique on
`(source_id, url_hash)` with `url_hash = sha256(url)`. Fields:
- `url` (normalised), `original_url` (as found, already validated), `parent_url`
- `discovery_method` (`seed`, `sitemap`, `link`, `redirect`), `depth`
- `crawl_status` (`pending`, `fetched`, `blocked_robots`, `skipped`, `failed`)
- `http_status`, `content_type`, `content_length`
- `canonical_url` (validated, in scope only), `title`, `error_code`
- `first_discovered_at`, `last_discovered_at`, `last_fetched_at`, `last_job_id`

The registry is the job's **frontier**: the pending pages of `last_job_id`, shallowest first.
- Re-discovery within the same job does nothing (idempotent).
- Discovery by a new job re-queues the page.
- A redirect marks the original URL `skipped/redirected` and records the in-scope target with the
  response metadata.

No page content is stored, and no knowledge documents or versions are created.

## 11. Worker architecture

- **Entry point.** `python -m app.workers.crawler` (loop) or `--once`. It is a separate process,
  and request handlers never start background work. There is no Redis, Celery or Kafka:
  PostgreSQL is the queue.
- **Claiming.** `SELECT … FOR UPDATE SKIP LOCKED` picks the oldest `queued` job, or a `running`
  job whose lease expired (crash recovery, recorded as a `lease_recovered` event). Two workers can
  never claim the same job. The claim sets `worker_id`, `lease_expires_at` and `heartbeat_at`. The
  CHECK constraint `lease_consistent` requires that `running` ⇔ a worker and a lease are set.
- **Lease fencing.** Every transaction that writes results (seed, sitemap pages, robots events,
  page results, completion) first runs `_checkpoint`. It locks the job row and requires all of:
  - `status = running`;
  - `worker_id = me`;
  - `lease_expires_at > now()`, compared with the database clock.

  Only then does it extend the lease. If any check fails, the transaction rolls back and the
  worker stops: a paused, cancelled or taken-over job never receives results from a stale worker.
- **Heartbeats.** Before every request and every pause (rate limit, Crawl-delay, Retry-After), the
  worker extends its lease to cover the worst case. That is the wait plus every redirect hop at its
  deadline, plus 30 s. So the lease never runs out while the owner is still working.
- **Idempotent recovery.** A page result is committed atomically with the job counters. After a
  crash or pause, uncommitted pages are still `pending` and are processed again. Upserts keep URLs
  unique.
- **Rate limits.** A 429 or 503 with `Retry-After` pauses for that long (1–300 s, bounded), at most
  3 times per page, then the page is marked `failed/rate_limited`.
- **Settings.** `CRAWLER_LEASE_SECONDS` (default 120, 30–3600) and `CRAWLER_POLL_SECONDS`
  (default 5).

### Observability

- **Logs.** Structured events on the `app.crawler` logger: `crawl.job_started`,
  `crawl.job_completed`, `crawl.job_failed`, `crawl.lease_lost`, `crawl.robots`,
  `crawl.fetch_failed` (with error code). Rejections and robots blocks are counted.
- **Metrics.** In-process counters (`CrawlMetrics`): pages discovered and fetched, rejection
  reasons, robots blocks, DNS, HTTP, timeout and size errors, rate-limit events, lease
  recoveries. They are persisted per job as counters and in the final `progress` event.
- **What is never logged.** Logs carry job and source ids, codes and truncated URL hashes. They
  never carry full URLs, query strings, page content, tokens or resolved addresses.
- **Audit separation.** Admin changes go to the existing audit trail; operational history goes to
  job events.

## 12. API documentation

All routes are under `/api/v1/knowledge`. Every route requires `knowledge.manage` (super_admin,
owner, admin). Members and coaches get 403; unauthenticated callers get 401.

| Method | Path | Purpose |
|---|---|---|
| GET | `/sources/{source_id}/crawl-config` | Read configuration (`ETag`) |
| PUT | `/sources/{source_id}/crawl-config` | Create or replace configuration (optional `If-Match`, 412 if stale) |
| POST | `/sources/{source_id}/crawl-jobs` | Create a job (`{"start": true}` also queues it); 409 if not crawlable or one is active |
| GET | `/sources/{source_id}/crawl-jobs` | List jobs (paged) |
| GET | `/sources/{source_id}/crawl-pages` | List discovered pages (`crawl_status`, `job_id` filters, paged) |
| GET | `/crawl-jobs/{job_id}` | Read a job |
| GET | `/crawl-jobs/{job_id}/events` | Job events (oldest first, at most 1000) |
| POST | `/crawl-jobs/{job_id}/{start\|pause\|resume\|cancel}` | Lifecycle actions (409 on invalid transition) |

Responses never include `worker_id`, lease timestamps (only `heartbeat_at`), resolved addresses
or page content.

**Audit** (`knowledge_audit_logs`, entity `source`):
- `crawl_config.created` and `crawl_config.updated`, with an old/new diff, including any
  `source_status` reset;
- `crawl_job.created`, `crawl_job.start`, `crawl_job.pause`, `crawl_job.resume` and
  `crawl_job.cancel`, with the job id and status.

## 13. Security controls

- **RBAC.** Explicit `require_permission(knowledge.manage)` on every route, checked again in each
  service function. Approval stays `knowledge.approve` (Stage 3.2), and no crawl operation can
  approve or activate a source. Authentication is unchanged.
- **Lifecycle gating.** Only `active` website sources with `web_crawl` can be crawled. Archived,
  rejected, pending, approved-but-inactive and paused sources cannot. A scope change forces a new
  review.
- **Bounded everything.** Request validation, CHECK constraints and worker constants cap depth,
  pages, rate, timeouts, bytes (wire and decompressed), redirects, sitemap files and nesting, links
  per page, query variants and Crawl-delay.
- **SSRF.** See §4. DNS rebinding is handled by per-request resolution and IP pinning, and
  redirects are revalidated.
- **No sensitive data.** URLs with credentials or secret-style parameters are rejected before they
  are stored, logged or audited. Rejected raw URLs are never stored or logged, only counted by
  reason.

## 14. Database changes

Migration `0005_website_crawling` is additive only. It creates 4 tables and 1 trigger. It touches
no existing table, constraint or row. It was applied **only** to the local Docker test database;
Neon was not touched.

| Table | Why | Relations | Key constraints / indexes | Lifecycle and retention |
|---|---|---|---|---|
| `website_crawl_configs` | Typed, CHECK-bounded crawl settings (JSON metadata on the source could not enforce bounds) | PK/FK `source_id` → `knowledge_sources` (RESTRICT); actors → `users` (SET NULL) | Range CHECKs for every limit; `robots_policy_valid`; array cardinalities | Lives as long as the source; edits audited |
| `website_crawl_jobs` | Crawl runs with `pending`/`paused` statuses and leases (not in `ingestion_jobs`) | `source_id` → sources (RESTRICT); `requested_by_id` → users (SET NULL) | Partial unique `uq_website_crawl_jobs_active_source`; `lease_consistent`; `running_started`; `terminal_finished`; `failure_has_code`; non-negative counters; indexes on `(status, created_at)`, `(source_id, created_at)` | Kept as history; no automatic purge yet |
| `website_crawl_job_events` | Append-only operational history | `job_id` → jobs (RESTRICT) | Event-type and status CHECKs; `kms_append_only()` trigger rejects UPDATE/DELETE; index on `(job_id, created_at)` | Kept with the job; a retention policy is future work |
| `website_crawl_pages` | Discovered URL registry and frontier | `source_id` → sources (RESTRICT); `last_job_id` → jobs (SET NULL) | Unique `(source_id, url_hash)`; `url_hash` format; status, method, depth and HTTP-status CHECKs; frontier index `(last_job_id, crawl_status, depth)` | One row per URL per source, updated by later jobs |

`downgrade()` drops these tables and their data; it is for local development only. Other changes:
- `httpx==0.29.0` is now a declared direct dependency. It was already installed through
  qdrant-client; nothing new was installed.
- New settings `CRAWLER_LEASE_SECONDS` and `CRAWLER_POLL_SECONDS` (placeholders in `.env.example`).

## 15. Test results

All runs use the local Docker `*_test` database, controlled DNS (`FakeDns`) and mocked HTTP
(`httpx.MockTransport`). No test makes a network request.

| Suite | Result |
|---|---|
| Stage 2 (`test_auth`, `test_users_api`, `test_security`) | 72 passed |
| Stage 3.1 (`test_knowledge_db`, `test_knowledge_workflow`, `test_knowledge_migrations`, `test_knowledge_rules`) | 82 passed |
| Stage 3.2 (`test_url_validation`, `test_knowledge_source_rules`, `test_knowledge_sources_api`) | 351 passed |
| Stage 3.3 (`test_document_uploads`, `test_knowledge_documents_api`) | 191 passed |
| Stage 3.4 (new): `test_crawl_fetcher` 52, `test_crawl_parsing` 54, `test_crawl_robots` 56, `test_crawl_worker` 49, `test_knowledge_crawling_api` 38 | 249 passed |
| Full suite | **1000 passed** (751 before this stage) |
| `ruff check .` / `ruff format --check .` | clean / 151 files formatted |
| `alembic check` (local test DB) | No new upgrade operations detected; head `0005_website_crawling` |

`test_knowledge_migrations.py` (Stage 3.1) was updated for the new head:
- The expected head revision is now `0005`.
- The seed-idempotence tests re-run only `0004` before stamping head.
- The downgrade test also checks that the crawl tables are dropped and restored.

None of its assertions were weakened.

## 16. Known limitations

- **Sequential fetching.** The worker fetches one page at a time per job; `concurrency` is stored
  as an upper bound only. Several workers can run different jobs in parallel.
- **First address only.** The pinned address is the first validated one. There is no
  happy-eyeballs fallback to other addresses.
- **Per-process caches.** The robots cache and the query-variant guard live in each worker
  process. The variant guard restarts after a pause or recovery; `max_pages` still bounds the job.
- **Deliberate robots deviations.** 401/403 and robots.txt files over 500 KiB disallow everything
  (stricter than RFC 9309). robots.txt redirects follow at most 3 hops (RFC 9309 suggests 5).
- **Sitemap budget.** Discovery runs once per job and fetches at most 50 files. Unvisited
  sitemaps are counted in the `done` event but not resumed later.
- **TLS tests.** TLS name verification depends on httpcore passing `sni_hostname` as
  `server_hostname`. Tests check that the default transport uses `CERT_REQUIRED`,
  `check_hostname` and that httpcore code path, but no test performs a real TLS handshake: tests
  are offline.
- **Firewall is guidance.** The egress firewall is deployment guidance, not enforced by code.
- **Slow crash recovery.** A crashed worker's job is recovered only when its last lease extension
  expires: up to the worst-case request time plus the wait plus 30 s (about 3 minutes with
  default timeouts).
- **No retention policy.** Job, event and page retention policies are not yet defined.
- **No metrics export.** Counters are logged and persisted per job; there is no Prometheus endpoint.
- **No frontend.** The frontend has no crawl UI yet.
