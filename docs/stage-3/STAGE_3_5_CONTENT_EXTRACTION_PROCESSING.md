# Stage 3.5 – Website and Document Content Extraction & Processing

Stage 3.5 turns two kinds of registered input into versioned plain text with structure,
metadata and quality warnings:
- uploaded document versions (PDF, DOCX, TXT) from Stage 3.3;
- discovered website pages (HTML) from Stage 3.4.

Extraction does **not** approve, activate, chunk, embed or index anything. It creates no
Qdrant points and never changes a version's lifecycle status. OCR, transcription, chunking,
embeddings, search, RAG and agent activation are out of scope.

Branch: `stage-3.5-content-extraction-processing`, created from the Stage 3.4 commit `266dc9e`.
That commit is local only and not pushed; the Stage 3.2–3.4 pull requests are not merged yet.

## 1. Architecture

```
API (FastAPI, knowledge.manage)                 Worker process (python -m app.workers.extractor)
  POST .../versions/{id}/extractions ─┐           claim text_extraction job (SKIP LOCKED, lease)
  POST .../crawl-pages/{id}/extractions│ ingestion_jobs  │ re-check eligibility (live state)
  POST extraction-jobs/{id}/start|    ├─► (+ events)   ◄┤ obtain input → private temp dir
       cancel|retry                   │                 │   version: storage → size+SHA-256 → inspect
  GET  extraction-jobs, events        │ knowledge_      │   page: SafeFetcher + robots, text/html only
  GET  extractions, {id}, {id}/output ┘ extractions    ◄┤ reuse identical result, or …
                                        (append-only)   │ sandbox child process (timeout, rlimits)
                                                        │   extractor → normaliser → quality
                                        FileStorage    ◄┤ store raw / normalised / metadata JSON
                                        (private keys)  └ fenced commit: row + job + audit
```

Request handlers only write job rows and audit entries. All parsing happens in the worker, and
every input is parsed in a separate child process.

### New module `app/modules/extraction/`

| File | Responsibility | Runs in |
|---|---|---|
| `types.py` | `ExtractionResult`, `Section`, `ExtractionContext`, `ExtractionLimits`, `ExtractionFailed`, statuses | both |
| `extractors/base.py` | `Extractor` interface (`validate_input`, `extract`, `get_metadata`, `get_extraction_report`) | sandbox |
| `extractors/html.py`, `pdf.py`, `docx.py`, `txt.py` | One extractor per format | sandbox |
| `extractors/__init__.py` | Registry `get_extractor(format)`, `extractor_versions()` | both |
| `normalize.py` | Versioned normalisation (`NORMALIZER_VERSION`) | sandbox |
| `quality.py` | Structured quality warnings (`QUALITY_VERSION`) | sandbox |
| `sandbox.py` | Child-process entry point: rlimits, network disabled, one JSON result | sandbox |
| `runner.py` | Parent side: start the child, enforce the timeout, check the output size | worker |
| `models.py` | `KnowledgeExtraction` (append-only history) | worker / API |
| `service.py` | Eligibility, job requests and actions, listings, verified output reads, audit | API |
| `worker.py` | Claim, lease, heartbeat, input acquisition, reuse, storage, fenced commit, retries | worker |
| `schemas.py` | Request and response models (no text, no storage keys) | API |

Also new: `app/api/v1/endpoints/knowledge_extraction.py` and `app/workers/extractor.py`.

The sandbox-side modules import neither settings nor the database nor storage.

### Reused, not duplicated

- **`ingestion_jobs` / `ingestion_job_events`** (Stage 3.1) are the extraction job queue, with
  `job_type = 'text_extraction'`. The `ingestion.service` functions are used for every
  transition: `create_job`, `start_job`, `complete_job`, `fail_job`, `retry_job`, `cancel_job`
  and the new `queue_job`. The changes are additive; see section 11.
- **SafeFetcher, CrawlScope, robots parser and cache, UrlValidator** (Stage 3.4/3.2) fetch pages:
  DNS revalidation on every hop, IP pinning with SNI, allowlist, manual redirects, size and time
  limits.
- **`crawling.service.ensure_crawlable` and `snapshot`** decide page eligibility and freeze the
  crawl configuration into the job.
- **FileStorage / LocalFileStorage / `generate_object_key`** (Stage 3.3) store outputs.
- **`FileInspector`** (Stage 3.3 upload checks) re-inspects every stored file before parsing.
- **`require_permission`, `knowledge.manage`**: no new permissions.
- **`record_knowledge_event` + `redact`**: audit, using the existing entity types `version`,
  `source` and `ingestion_job`.
- **`kms_append_only()`** (migration 0003) protects `knowledge_extractions`.

## 2. Website extraction

Only **registered discovered pages** are accepted (`website_crawl_pages` rows) and only when:
- `crawl_status = 'fetched'`;
- the recorded content type is HTML or unknown;
- the page belongs to the source in the URL (otherwise 404);
- the source is an `active` website source with ingestion method `web_crawl` and an enabled
  crawl configuration (`ensure_crawlable`).

The crawl configuration is frozen into the job (`parameters.config`) when it is requested.

The worker:
1. Re-checks the live source state and refuses if the source was paused or disabled meanwhile.
2. Re-validates the page URL against the frozen scope.
3. Reads `robots.txt` for the origin with the frozen user agent and policy. It uses the shared
   per-origin cache and fails closed exactly as in Stage 3.4. A disallowed page fails with
   `robots_disallowed`.
4. Fetches with `SafeFetcher`:
   - DNS is resolved and checked on every hop; a rebinding to a private address is refused;
   - the connection goes to the validated IP with Host and SNI set to the hostname;
   - at most 3 redirects, each validated; the final URL must still be in scope;
   - the size limit is the frozen `max_response_bytes`, with bounded gzip/deflate decoding.
5. Accepts only HTTP 200 with `Content-Type: text/html`. Other responses:
   - 429, 503 and 5xx are retried automatically;
   - other 4xx fail as `http_<status>`;
   - non-HTML fails as `unsupported_content_type`.
6. Parses with the HTML extractor (section 3) in the sandbox. No JavaScript runs and no browser
   is used.

What is extracted:
- page title (`<title>`, else `og:title`), main text, headings, paragraphs, nested lists, data
  tables (as rows), preformatted text and quotes;
- canonical URL: resolved against the page URL and kept only if inside the crawl scope;
  otherwise it is dropped with the `canonical_out_of_scope` warning;
- meta description and author (URL-valued authors are dropped);
- publication date, only from explicit meta tags (`article:published_time`, `date`, `DC.date…`,
  …) and only if it parses as ISO 8601 with a plausible year;
- language from `<html lang>`, else `Content-Language`, validated as a language tag;
- robots meta;
- HTTP metadata: status, content type, `Last-Modified`, `ETag`, `Content-Language` (Stage 3.5
  added these three headers to the fetcher's kept-header list);
- source URL (final URL after redirects) and fetch timestamp.

**Meaningful text is not dropped silently.** Elements removed as non-content are counted in
`metadata.removed_elements` and their text length in `metadata.discarded_chars`. If no main
element exists, the body is used (`main_content_fallback`). If the main element holds less than
25% of the body's text (and under 200 characters), the body is used instead
(`main_content_too_small`).

## 3. Document extraction

### HTML (`html-stdlib` 1.0, standard library `html.parser`)

- A bounded tree builder:
  - at most `max_html_nodes` (500,000) elements, otherwise `html_too_complex`;
  - deeper than 256 levels, elements are flattened into their parent (`html_depth_truncated`);
  - forgiving implicit closing of `p`, `li`, `td` and similar elements.
  - Rendering is iterative, so deep trees cannot hit Python's recursion limit.
- Never rendered: script, style, noscript, template, svg, math, iframe, frame, object, embed,
  canvas, audio, video, form controls, dialog and head. Hidden elements are also skipped:
  `hidden`, `aria-hidden="true"`, inline `display:none` or `visibility:hidden`.
- Removed as clear non-content:
  - `nav` and `aside`;
  - the roles navigation, banner, contentinfo, complementary and search;
  - page-level `header` and `footer` (they are kept inside `article` or `main`).
- Main content is `main` / `role=main`, else a single top-level `article`, else `body`.
- Character set, in order:
  1. the BOM;
  2. the header `charset`;
  3. `<meta charset>` in the first 4 KiB;
  4. otherwise UTF-8.

  Unknown charsets, UTF-7 and Python codecs that are not text encodings (`base64`, `hex`,
  `zlib`, `rot13` …) fall back to UTF-8 with `unknown_charset`. Undecodable bytes
  become U+FFFD with `invalid_encoding`, never a silent guess.
- Entities and character references are decoded exactly once, by the parser.

### PDF (`pypdf` 1.0, engine `pypdf 7.4.2`, pure Python, BSD licence)

- The `%PDF-` signature is checked first.
- `strict=False` lets pypdf recover malformed cross-reference tables. Any parser exception
  becomes `malformed_pdf`, `MemoryError` becomes `memory_limit`, and `RecursionError` becomes
  `malformed_pdf`.
- Encrypted files:
  - only an empty user password is tried (owner-password-only files are readable);
  - otherwise the result is `encrypted`;
  - AES files need the optional `cryptography` package, which is not installed, so they are also
    reported as `encrypted`.
- The page count is checked against `EXTRACTION_MAX_PDF_PAGES` (default 1000) before any page is
  parsed: `too_many_pages`.
- Pages are read in order. Every section carries its 1-based page number, and the raw text puts a
  form feed between pages.
- Basic reading order is pypdf's content-stream order: good for single-column documents.
- Per-page OCR detection: a page with an image XObject and fewer than 20 characters is
  "image-only".
  - If there is no text at all, or at least half of the pages are image-only and the total text
    is under 20 characters per page, the status is `ocr_required` with an error-level warning.
  - Otherwise the result is `ocr_required_some_pages` with `metadata.image_only_pages`.
  - Blank documents are `empty`.
- Metadata: title, author, subject, creation and modification dates (unparsable dates are
  dropped), `page_count`, `empty_pages`.
- pypdf never executes JavaScript, launches actions or fetches URLs. A PDF `/OpenAction` with
  `/JavaScript` is just ignored data. Upload-time active-content markers stay as warnings on the
  version (Stage 3.3).

### DOCX (`python-docx` 1.0, engine `python-docx 1.2.0`, MIT licence, lxml with entity resolution off)

Before python-docx opens the package, the archive is checked again **inside the sandbox**:
- ZIP signature;
- at most 2,000 members and 256 MiB expanded;
- a member over 1 MiB with an expansion ratio above 100 is refused (`archive_limits`);
- absolute, `..`, backslash and drive-letter names are refused (`unsafe_archive`);
- encrypted members are refused (`encrypted`);
- macro parts are refused (`macro`);
- embedded objects and executables (`/embeddings/`, `.exe`, `.dll`, `.js`, …) are refused
  (`unexpected_content`);
- `[Content_Types].xml` and `word/document.xml` are required;
- **every XML part is streamed and refused if it contains `<!DOCTYPE` or `<!ENTITY`**
  (`xml_doctype`). This blocks XXE and billion-laughs attacks before lxml sees them.

Content is read in body order with `Document.iter_inner_content()`:
- `Title` and `Heading N` styles become headings;
- numbered paragraphs (`numPr`, nesting from `ilvl`) and `List…` styles become list items;
- `Quote` and `Intense Quote` styles become quotes;
- tables become rows of cells (merged cells appear once);
- core properties are kept: title, author, subject, language, created and modified.

### TXT (`txt-utf8` 1.0)

- Strict UTF-8 (a BOM is allowed). Invalid bytes fail with `invalid_encoding`; there is no
  guessing and no replacement.
- CRLF and CR become LF. Paragraphs split on blank lines. The text and section budgets are
  enforced.

## 4. Extractor interfaces

```python
class Extractor(ABC):
    format: ClassVar[InputFormat]; name: ClassVar[str]; version: ClassVar[str]
    engine: str                                  # library and version
    def validate_input(path, context) -> None    # raises ExtractionFailed(code)
    def extract(path, context) -> ExtractionResult
    def get_metadata(result) -> dict
    def get_extraction_report(result) -> dict    # section counts, sizes, warnings; never text
```

`ExtractionResult` is the same for every format:
- `extractor`, `extractor_version`, `engine`;
- `raw_text` and `sections` (`kind`, `text`, `level`, `page`, `rows`);
- `metadata` and `warnings`;
- `page_count`;
- `status` (`succeeded`, `empty`, `ocr_required`; failures raise `ExtractionFailed`);
- `extracted_at`.

The input checksum is in the `ExtractionContext`; the output checksums are computed when the
outputs are stored. All of them are recorded on the `knowledge_extractions` row.

`ExtractionFailed(code, message, retryable)` uses stable codes, for example `invalid_encoding`,
`malformed_pdf`, `encrypted`, `too_many_pages`, `xml_doctype`, `macro`, `archive_limits`,
`unsafe_archive`, `unexpected_content`, `html_too_complex`, `output_too_large`,
`unsupported_content_type`, `timeout`, `memory_limit`, `resource_limit` and
`extractor_crashed`.

## 5. Normalization (`NORMALIZER_VERSION` 1.0)

Normalisation is conservative and only adds a normalised copy: raw text is always stored too,
and the original file is never touched.

- **Unicode:**
  - NFC;
  - no-break and other space separators become a space;
  - zero-width space, word joiner, BOM, soft hyphen and Mongolian vowel separator are removed;
  - ZWJ and ZWNJ are kept, because they carry meaning in several scripts;
  - control characters are removed.
- **Whitespace:** collapsed, lines trimmed, at most one blank line between blocks. Preformatted
  blocks keep their inner spacing.
- **Structure:**
  - `#` headings, with a consistent hierarchy: levels never jump by more than one;
  - `-` list items indented two spaces per level;
  - `cell | cell` table rows;
  - `>` quotes.
- **Pages:** PDF page boundaries stay as a form-feed line, and `page_spans` records each page's
  character range in the normalised text.
- **Entities:** decoded once by the HTML parser and never again, so `&amp;amp;` stays `&amp;`.
- Scripts, styles and non-content elements are removed by the HTML extractor (section 3).
- Source references are kept in provenance (section 8).

## 6. Metadata

Two places hold metadata:
- **`knowledge_extractions` columns:** `title`, `language`, `page_count`, `char_count`,
  `word_count`, plus the JSONB `metadata` column. It holds format metadata such as description,
  author, dates, canonical URL, charset, content strategy, removed and discarded counts and the
  `http` headers. It never holds text.
- **Metadata document** (stored object, `kind=metadata`):
  - `provenance` (section 8), `metadata`, `report` (`get_extraction_report`);
  - `normalized` (version, counts, `page_spans`) and `quality`;
  - `sections`: the structured text for later chunking.

## 7. Content validation

`quality.assess` returns `{quality_version, warnings[], has_errors, char_count, word_count,
replacement_ratio, duplicate_line_ratio, whitespace_ratio}`. Each warning has the form
`{code, severity: info|warning|error, message}`.

| Code | When |
|---|---|
| `empty_text` (error) | No text |
| `too_short` | < 200 characters or < 30 words |
| `invalid_encoding` | Extractor replaced bytes, or U+FFFD ratio > 0.1% |
| `excessive_repetition` | ≥ 10 lines and > 50% duplicate lines |
| `excessive_whitespace` | Raw text > 60% whitespace |
| `low_text_yield` | Input ≥ 256 KiB but < 0.002 characters per byte |
| `near_size_limit` | Text ≥ 90% of `EXTRACTION_MAX_TEXT_CHARS` |
| `ocr_required` (error) / `ocr_required_some_pages` | Scanned PDF (section 3) |
| `page_text_error`, `pdf_pages_without_text` | Per-page PDF problems |
| `main_content_fallback`, `main_content_too_small`, `html_depth_truncated`, `unknown_charset`, `robots_noindex`, `canonical_out_of_scope` | HTML information |

Hard failures are recorded as failed extractions with their `error_code`:
- unsupported formats;
- malformed files;
- invalid TXT encoding;
- unexpected sizes (`output_too_large`, `too_many_pages`).

**A successful extraction or a clean quality report approves nothing.** Approval stays the
separate `knowledge.approve` decision, and activation, chunking and indexing do not exist in
this stage.

## 8. Extraction versioning

Every attempt that reaches the extractor adds one **append-only** `knowledge_extractions` row,
whether it succeeds or fails. The `kms_append_only()` trigger rejects UPDATE and DELETE.

Provenance on every row:
- `job_id`, `source_id`, `document_id` + `version_id` (composite FK keeps the version inside its
  document) **or** `page_id`;
- `input_kind`, `input_format`, `input_sha256`, `input_size`;
- `content_type`, `source_url`, `http_status`, `fetched_at`;
- `extractor`, `extractor_version`, `engine`, `normalizer_version`, `quality_version`;
- `extracted_at`, `created_at`.

PDF page links are kept per section and in `page_spans`.

Reprocessing:
- **Identical input** (same `input_sha256`) with the same extractor, extractor version and
  normaliser version reuses the existing successful result. The job completes with
  `{"extraction_id", "reused": true}`; nothing new is stored and an `extraction.reused` audit
  row is written. Partial unique indexes `uq_knowledge_extractions_{version,page}_result`
  enforce this even under races; the loser reuses the winner.
- A result is reused only while its three stored objects exist with their recorded sizes.
  Otherwise the job fails permanently with `stored_result_missing` instead of handing out a
  result that cannot be read (recovery: a new extractor or normaliser version, see limitations).
- **A new extractor or normaliser version**, or changed page content, adds a new row. Older rows
  and their stored objects stay untouched (history is never overwritten). The latest result is
  the newest row for the version or page.

The extraction state lives in jobs and `knowledge_extractions`. `knowledge_document_versions.status`
is not changed by extraction: approved versions stay `approved`, and the existing
`ingestion_pending → processing → indexed` path is left for the indexing stages.

## 9. Worker architecture

`python -m app.workers.extractor [--once]` starts a separate process. Several workers can run at
once. There is no Redis and no Celery.

**Claiming.** `SELECT … FOR UPDATE SKIP LOCKED` picks, ordered by `priority`, then `created_at`
(a lower priority value runs first):
- `text_extraction` jobs that are `queued` with `next_retry_at` null or due;
- or `running` jobs whose lease expired (crash recovery: a `warning` event; after 3 takeovers the
  job fails with `lease_recovery_limit`).

**Leases.**
- `worker_id` + `lease_expires_at` are compared with the database clock.
- `EXTRACTION_LEASE_SECONDS` defaults to 300.
- A heartbeat runs every lease/3 while the input is obtained and while the sandbox runs. It
  locks the row, proves ownership (running, same worker, unexpired) and extends the lease.

**Fencing.**
- The final transaction checkpoints ownership again.
- It re-checks eligibility (version still approved and not archived; source still active), then
  inserts the result, completes the job and audits, all atomically.
- If the operator cancelled the job or another worker took over, the heartbeat raises
  `LeaseLost`: the sandbox task is cancelled (the child is killed) and nothing is committed.
- Stored objects written before a failed commit are deleted again, but only after the row is
  confirmed absent: an error can arrive after PostgreSQL committed (lost COMMIT acknowledgement,
  cancellation). If the outcome cannot be checked, the objects are kept (a harmless orphan).
- Operator actions (`start`, `cancel`, `retry`) re-read the job under its row lock
  (`populate_existing`), so a transition is checked against the current status, never a copy
  read earlier in the same request (e.g. cancelling a job that has just succeeded is refused).

**Sandbox.**
- The command is `python -E -s -m app.modules.extraction.sandbox request.json`.
- The child gets:
  - a minimal environment (no secrets; only `SYSTEMROOT`/`WINDIR` on Windows);
  - no stdin, and discarded stdout/stderr;
  - its own session (process group) on POSIX.
- On POSIX, the child sets:
  - `RLIMIT_AS` = `EXTRACTION_MEMORY_LIMIT_MB` (default 1024);
  - `RLIMIT_CPU` = `EXTRACTION_TIMEOUT_SECONDS`;
  - `RLIMIT_FSIZE` = the output limit;
  - `RLIMIT_CORE` = 0.
- The child disables sockets for itself.
- The parent kills the child after `EXTRACTION_TIMEOUT_SECONDS` (default 120) and checks the
  output file size before reading it. Allowed size = text budget × 12 bytes + 16 MiB.

**Retries.**
- Transient failures are retried automatically with exponential backoff (60 s × 2ⁿ, at most 1 h)
  while `retry_count < max_retries` (3):
  - network errors (timeout, connect or DNS failure), 429, 503 and 5xx;
  - storage read errors;
  - a crashed child;
  - an unexpected worker error.
- Permanent failures are not retried: malformed or malicious files, robots disallow, integrity
  failure, timeout, resource limits, ineligible input.
- A manual `retry` (operator) is allowed again after the automatic budget is spent, and resets
  it.

**Statuses.** `pending → queued → running → succeeded | failed | cancelled`; `failed → queued`
on retry.
- `pending` is new: the job is created but not released to workers (`start=false`).
- The specification's "completed" status is the existing `succeeded`.
- Every transition is an append-only `ingestion_job_events` row.

**Logs.** Logs are structured (`extraction.job_started`, `…completed`, `…job_failed`,
`…lease_lost`, `…reused`) and carry identifiers and codes only.

## 10. Storage

- Outputs go through the existing `FileStorage` abstraction (local provider today).
- Keys come from `generate_object_key("extractions", <version or page id>, "txt"|"json")`:
  `extractions/<uuid>/<random hex>.<ext>`. No user text is part of a key.
- Each output's SHA-256 and byte size are recorded. The database CHECKs require keys to be
  relative, free of traversal, without a scheme and without control characters or backslashes.
  Outputs are present exactly when `status <> 'failed'`.
- Storage is private:
  - responses never contain keys, the provider or paths;
  - the only read path is `GET /extractions/{id}/output`. It reads the object, **verifies size
    and SHA-256 before returning anything** (in memory, bounded by the text limit) and audits
    `extraction.output_downloaded`;
  - on mismatch it returns 500 `file_integrity_error` and audits `extraction.integrity_failed`.
- Version inputs are streamed into a private temporary directory. While streaming, the worker
  writes at most the recorded size and verifies size and SHA-256 against the version row
  **before** any content inspection, so tampering is always reported as `integrity_failed`
  (audited as `version.integrity_failed`).

## 11. Security

| Threat | Control |
|---|---|
| Executing uploaded content | Nothing is executed. PDF actions and JavaScript are ignored data; DOCX macros and embedded objects are refused; HTML scripts are never rendered or run. No external programs. |
| Parser exploits / resource exhaustion | Child process per input with timeout, POSIX memory/CPU/file-size limits, page/node/section/text budgets, output size check |
| Zip bombs | Member count, total expansion and per-member ratio checks before decompression; streamed XML scanning bounded by declared sizes |
| XXE / entity expansion | DOCX XML parts with DOCTYPE/ENTITY refused; lxml entity resolution off; sitemap/HTML parsers do not resolve entities |
| Malicious HTML | No JS, no browser, no network from the parser; hidden/script/style/iframe/form content dropped; entities decoded once; UTF-7 refused |
| Invalid encodings | TXT strict UTF-8 → `invalid_encoding`; HTML replacement flagged; quality warnings |
| SSRF / DNS rebinding | Stage 3.4 SafeFetcher (validated pinned IP, allowlist, manual redirects, size/time limits); robots fail closed; sockets disabled in the sandbox |
| Path traversal | Generated keys only; storage validates keys and roots; DB CHECKs on keys; unsafe DOCX member names refused |
| Storage tampering | Size+SHA-256 verified for inputs (before inspection) and for every output read; failures audited |
| Unauthorized / cross-source access | `knowledge.manage` on every route and service function; version must belong to the document and page to the source (404 otherwise) |
| Repeated submissions | Partial unique index: one pending/queued/running extraction job per version and per page (409); idempotent reuse of identical results |
| Secrets in the child | Minimal environment, `-E -s`; no settings, database or storage objects in the child |
| Logging raw text | Text is never logged; audit `redact()` drops content keys; reports and job summaries carry counts and codes only |
| Malware scan status | `version.metadata.scan_status` stays `not_scanned`. Nothing here claims a file is malware-free. |

Lifecycle: only approved, non-archived/rejected/superseded versions of non-archived documents
of non-rejected/archived sources enter processing, and eligibility is checked again by the
worker and at commit. Extraction never approves, activates, creates embeddings or Qdrant points.

## 12. API endpoints

All routes are under `/api/v1/knowledge` and require `knowledge.manage` (super_admin, owner,
admin). Members and coaches get 403; anonymous callers get 401.

| Method & path | Purpose |
|---|---|
| `POST /documents/{doc}/versions/{ver}/extractions` | Request extraction of a version. Body `{"start": true, "priority": 100}` (optional, strict). 201 job · 404 unknown/cross-document · 409 ineligible or already active |
| `POST /sources/{src}/crawl-pages/{page}/extractions` | Request extraction of a discovered page (same body). 404 cross-source · 409 not fetched / source not crawlable / non-HTML |
| `GET /extraction-jobs?status=&source_id=&version_id=&page_id=&page=&page_size=` | List extraction jobs |
| `GET /extraction-jobs/{id}` · `GET /extraction-jobs/{id}/events` | Job and its append-only events |
| `POST /extraction-jobs/{id}/start` · `/cancel` · `/retry` | Operator actions (409 on invalid transitions) |
| `GET /extractions?source_id=&document_id=&version_id=&page_id=&job_id=&status=` | Extraction history (provenance, counts, quality; no text) |
| `GET /extractions/{id}` | One extraction |
| `GET /extractions/{id}/output?kind=normalized\|raw\|metadata` | Verified output as an attachment (`nosniff`, `default-src 'none'; sandbox`, `no-store`, `X-Content-SHA256`), audited |

Job responses omit `worker_id`, `parameters` and lease internals. Extraction responses omit every
storage field.

## 13. Database changes (migration `0006_content_extraction`)

The migration is additive, applied and tested on the local Docker `*_test` database only.
**Neon is untouched.**

- `ingestion_jobs`:
  - the status CHECK is widened to include `pending`, and so are the event `from_status` and
    `to_status` CHECKs;
  - new nullable columns `page_id` (FK `website_crawl_pages`, RESTRICT), `lease_expires_at` and
    `heartbeat_at`;
  - new CHECKs `lease_only_running` and `page_needs_source`;
  - new partial unique indexes `uq_ingestion_jobs_active_extraction_{version,page}` and index
    `ix_ingestion_jobs_page_id`.
- Existing rows, transitions and Stage 3.1 behaviour are unchanged:
  - `pending` only adds `pending → queued | cancelled`;
  - `_move` now clears the lease when a job leaves `running`.
- New table `knowledge_extractions`:
  - the CHECKs listed in section 8 and 10, plus statuses, formats, input kind, http status and
    URL format;
  - FKs with RESTRICT (history is kept);
  - indexes by version, page, source and job;
  - two partial unique reuse indexes;
  - the append-only trigger `trg_knowledge_extractions_append_only`.
- `downgrade()` restores the Stage 3.1 CHECKs and drops the new table, columns and indexes,
  which deletes all extraction history. It fails, and rolls back as a whole, while any job is
  still `pending`. Never run it against production.

Settings (also in `.env.example`, no secrets):

| Setting | Default |
|---|---|
| `EXTRACTION_TIMEOUT_SECONDS` | 120 |
| `EXTRACTION_MEMORY_LIMIT_MB` | 1024 |
| `EXTRACTION_MAX_PDF_PAGES` | 1000 |
| `EXTRACTION_MAX_TEXT_CHARS` | 10,000,000 |
| `EXTRACTION_LEASE_SECONDS` | 300 |
| `EXTRACTION_POLL_SECONDS` | 5 |

New dependencies in `requirements.txt`:
- `pypdf==7.4.2` (BSD);
- `python-docx==1.2.0` (MIT; brings `lxml`).

## 14. Known limitations

1. **Windows has no rlimits.** On Windows (development), the sandbox enforces only the
   wall-clock timeout, the output-size check and the parser budgets. Memory and CPU limits
   apply on POSIX (Linux production). The POSIX memory-limit test is skipped on Windows.
2. **No OCR.** Scanned PDFs are reported as `ocr_required`.
3. **AES-encrypted PDFs** are reported as `encrypted`, because the `cryptography` package is not
   installed.
4. **PDF reading order** is content-stream order. Multi-column layouts, tables and repeated
   headers or footers are not reconstructed or removed. Hyphenated line breaks are not joined.
5. **DOCX:** headers, footers, footnotes, endnotes, comments, text boxes and tracked changes are
   not extracted. Nested table content is flattened into its cell.
6. **HTML main-content detection** is heuristic (semantic elements, roles, hidden attributes). It
   does not use CSS classes or a readability score, and stylesheet-hidden content (CSS files) is
   not detected.
7. **Language detection** uses declarations only (`lang`, `Content-Language`, DOCX core
   properties). There is no statistical detection.
8. **Output reads are buffered in memory** for verification. They are bounded by
   `EXTRACTION_MAX_TEXT_CHARS`, and so is the in-memory JSON result from the child.
9. **Single storage provider:** objects written before a crash, between storage and commit, can
   remain unreferenced. The same applies to Stage 3.3 uploads; a cleanup job is future work.
   Objects are also kept, deliberately, when a failed commit's outcome cannot be confirmed.
10. **No batch request endpoint.** The specification marked it optional; extractions are
    requested one input at a time.
11. **A damaged stored result blocks reuse of that input.** If a result's stored objects are
    lost or altered, later jobs for the same input fail with `stored_result_missing` (the
    append-only history and the reuse index keep one usable row per input and version set).
    Recovery needs a new extractor or normaliser version, or an operator restoring the objects.
12. **The sandbox is not an OS-level isolation boundary.** The child runs as the same OS user
    and could read files that user can read (e.g. `.env`) if a parser were exploited. "No
    network" is enforced inside Python only. Production should run the worker under a separate
    user or container without `.env` mounted and with outbound traffic blocked.
11. **The Stage 3.3 `scan_status` stays `not_scanned`.** No malware scanner exists yet.
12. **Priority:** a lower `priority` value is claimed first. There is no fairness between
    sources.

## 15. Test results

See the final Stage 3.5 report for the exact commands and counts. Summary:

| Area | File | Tests |
|---|---|---|
| Extractors (TXT/HTML/PDF/DOCX, malicious inputs) | `tests/unit/test_extraction_extractors.py` | 77 |
| Normalisation and quality | `tests/unit/test_extraction_normalize_quality.py` | 16 |
| Sandbox / runner (timeout, crash, output size, env, network, rlimits) | `tests/unit/test_extraction_sandbox.py` | 16 (1 POSIX-only skip on Windows) |
| Worker + service (eligibility, reuse, history, tampering, retries, leases, pages, constraints) | `tests/integration/test_extraction_worker.py` | 45 |
| HTTP API (flow, verified download, RBAC, conflicts, strict bodies) | `tests/integration/test_knowledge_extraction_api.py` | 8 |
| Migration 0006 up/down, pending guard | `tests/integration/test_knowledge_migrations.py` | +2 |
