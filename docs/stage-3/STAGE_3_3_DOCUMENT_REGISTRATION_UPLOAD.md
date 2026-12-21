# Stage 3.3 – Knowledge Document Registration and Upload

Status: implemented and tested locally on branch `stage-3.3-document-upload`, which branches from
the Stage 3.2 commit `b5c8736`. Not deployed. **No database migration**: every field already
exists in the Stage 3.1 schema.

This stage registers knowledge **documents** under existing sources, accepts **file uploads**
(PDF, DOCX, TXT) as immutable **versions**, and routes those versions through the existing
Stage 3.1 **approval** workflow. It does not extract text, chunk, embed, index, search or
activate anything. Those steps belong to Stages 3.4–3.7.

## 1. Architecture

| Layer | File | Responsibility |
|---|---|---|
| Router | `app/api/v1/endpoints/knowledge_documents.py` | HTTP, explicit permission per route, streaming upload/download |
| Service | `app/modules/knowledge/documents.py` | Rules, permission re-check, transactions, audit; wraps the Stage 3.1 `service` |
| Upload reception | `app/modules/knowledge/uploads.py` | Streaming to a private temp file, size limits, SHA-256, file-name sanitising, cleanup |
| File checks | `app/modules/knowledge/file_validation.py` | Signature detection and structural checks (no parsing of content) |
| Storage contract | `app/integrations/storage/base.py` | `FileStorage` protocol, key generation and validation, storage errors |
| Local adapter | `app/integrations/storage/local.py` | Private-disk implementation |
| Storage factory | `app/integrations/storage/__init__.py` | `create_storage(settings)` by `STORAGE_PROVIDER` |
| Schemas | `app/modules/knowledge/schemas.py` | Document/version request and response models |
| Settings | `app/core/config.py` | `STORAGE_LOCAL_ROOT`, `UPLOAD_MAX_BYTES` |

**Reused, not reimplemented:** `service.register_version` (numbering under a document row lock,
the duplicate-hash check, `discovered → registered`), `submit_for_approval`, `decide_approval`,
`approval_history` and `archive_document` from Stage 3.1. The URL validator from Stage 3.2 is
used for `canonical_url` (SSRF and secret-parameter rules), as are the ETag/`If-Match` helpers
and the owner check.

**Database tables used:** `knowledge_documents`, `knowledge_document_versions`,
`knowledge_approvals`, `knowledge_audit_logs` (plus reads of `knowledge_sources` and `users`).

## 2. API endpoints

All paths are under `/api/v1/knowledge/documents`, and every one needs a Bearer access token.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| POST | `` | `knowledge.manage` | Register a document (`discovered`) |
| GET | `` | `knowledge.manage` | List: search, filters, sorting, pagination |
| GET | `/{id}` | `knowledge.manage` | Document detail (with `ETag`) |
| PATCH | `/{id}` | `knowledge.manage` (+ `knowledge.approve` to lower sensitivity) | Update descriptive metadata |
| POST | `/{id}/archive` | `knowledge.manage` | Archive (Stage 3.1 rule: withdraws from agents, keeps history) |
| POST | `/{id}/upload` | `knowledge.manage` | Upload a file → new version (`registered`) |
| GET | `/{id}/versions` | `knowledge.manage` | List versions, newest first |
| GET | `/{id}/versions/{vid}` | `knowledge.manage` | Version detail |
| GET | `/{id}/versions/{vid}/content` | `knowledge.manage` | Download the stored file for review (attachment) |
| POST | `/{id}/versions/{vid}/submit` | `knowledge.manage` | Submit for approval |
| POST | `/{id}/versions/{vid}/decision` | `knowledge.approve` | Approve, reject or request changes |
| GET | `/{id}/versions/{vid}/approvals` | `knowledge.manage` | Approval history (append-only) |

There is deliberately **no activation endpoint**. A version can only become `active` after
ingestion marks it `indexed` (Stages 3.4–3.7), and activation needs `knowledge.approve`
(Stage 3.1 `activate_version`).

### 2.1 Register: `POST /api/v1/knowledge/documents`

```json
{
  "source_id": "6c1f…",
  "title": "Owner FAQ",
  "document_type": "guide",
  "external_id": "faq-2026",
  "canonical_url": "https://doctorsarahhensley.com/faq",
  "language": "en",
  "sensitivity_level": "internal",
  "published_at": "2026-01-15T10:00:00Z",
  "parent_document_id": null,
  "owner_user_id": null,
  "metadata": {"pages": 12}
}
```

| Field | Rules |
|---|---|
| `source_id` | Required. The source must exist (`422`) and be `pending_review`, `approved`, `active` or `paused`. A `rejected` or `archived` source returns `409` |
| `title` | Required, 1–500 characters after trimming |
| `document_type` | `webpage`, `pdf`, `podcast_episode`, `video`, `transcript`, `guide`, `faq`, `article`, `other` |
| `external_id` | Optional, ≤ 255 characters, unique within the source (`409`) |
| `canonical_url` | Optional. Normalised and SSRF- and secret-checked (Stage 3.2 validator), globally unique (`409`) |
| `language` | BCP-47 style, e.g. `en`, `en-US` (default `en`) |
| `sensitivity_level` | `public`, `internal` (default), `confidential`, `restricted` |
| `published_at` | Timezone-aware date-time |
| `parent_document_id` | Optional. Must be a non-archived document of the **same source** |
| `owner_user_id` | Optional, existing active user |
| `metadata` | JSON object ≤ 8 KiB |

`status`, `current_version_id`, ids, creator and timestamps are rejected (`422`). The response
is `201`, with `Location` and `ETag` headers. A new document is always `discovered`. It never
starts approved or active.

### 2.2 List: `GET /api/v1/knowledge/documents`

The query parameters are `page` (1–10 000) and `page_size` (1–**100**, default 20), plus:

| Parameter | Meaning |
|---|---|
| `search` | Case-insensitive title substring, with `%` and `_` treated literally |
| `source_id`, `document_type`, `status`, `sensitivity_level` | Exact-match filters |
| `sort` | `created_at` (default), `updated_at` or `title` |
| `order` | `asc` or `desc` |

Ties are broken by `id`. The response is `{"items", "total", "page", "page_size"}`. Items are
summaries without metadata, and storage details never appear.

### 2.3 Update: `PATCH /api/v1/knowledge/documents/{id}`

Permitted fields: `title`, `document_type`, `external_id`, `canonical_url`, `language`,
`sensitivity_level`, `published_at`, `owner_user_id`, `metadata`.

* Protected or unknown fields return `422`. These include `source_id`, `status`,
  `current_version_id`, `parent_document_id`, ids, timestamps and storage fields.
* Setting a required field to `null` returns `422`. Archived documents return `409`.
* `If-Match` is optional; a stale value returns `412`.
* Edits that change nothing write no audit row.

**Does a metadata change invalidate approval?** Approval in Stage 3.1 belongs to a **version**,
and a version is bound to an immutable content hash and stored file. Document metadata
(title, type, identifiers, dates, notes) describes the content but cannot change what was
approved, so editing it leaves versions and approvals untouched (tested).

The one field that changes **exposure** is `sensitivity_level`:
* **Raising** it (more restrictive) is always allowed.
* **Lowering** it needs `knowledge.approve` (`403` for managers), because it can widen which
  agents may see already-approved content. Retrieval also applies the stricter of the source
  and document sensitivity (Stage 3.1).

### 2.4 Upload: `POST /api/v1/knowledge/documents/{id}/upload`

The request body is the **raw file** (no multipart):

```http
POST /api/v1/knowledge/documents/9e0a…/upload?change_summary=Initial%20upload
Authorization: Bearer …
X-Filename: Owner%20FAQ.pdf
X-Content-SHA256: 3a7bd3e2…        (optional, verified if present)
Content-Length: 18342
Content-Type: application/octet-stream   (ignored)

<bytes>
```

From the browser: `fetch(url, {method: "POST", body: file, headers: {"X-Filename":
encodeURIComponent(file.name), Authorization: …}})`.

The response is `201`:

```json
{
  "version": {
    "id": "…", "document_id": "…", "version_number": 1,
    "status": "registered", "approval_status": "pending",
    "content_hash": "3a7bd3e2…", "has_file": true,
    "mime_type": "application/pdf", "file_size_bytes": 18342,
    "original_filename": "Owner FAQ.pdf", "change_summary": "Initial upload",
    "scan_status": "not_scanned", "warnings": [],
    "created_by_id": "…", "created_at": "…",
    "approved_at": null, "approved_by_id": null, "activated_at": null,
    "superseded_at": null, "archived_at": null
  },
  "same_content_document_ids": []
}
```

`storage_provider` and `storage_key` are never returned.

### 2.5 Download: `GET …/versions/{vid}/content`

This endpoint is for human review and audit only. Before any byte is sent, the stored object's
size and SHA-256 are checked against the version row:
* **Mismatch:** `500 file_integrity_error`; nothing is served and `version.integrity_failed`
  is audited.
* **Missing object:** `404`.

The response is always an attachment, with these headers:
* `Content-Disposition: attachment; filename="…"; filename*=UTF-8''…`
* `X-Content-Type-Options: nosniff`
* `Content-Security-Policy: default-src 'none'; sandbox`
* `Cache-Control: no-store`
* `X-Content-SHA256`

Every download is audited as `version.downloaded`. Any version can be downloaded, including
rejected and superseded ones, because reviewers and auditors need the history. Agents never use
this path; their access goes through Stage 3.1 `access.py`, which serves only the active version.

### 2.6 Review: submit and decision

```json
POST …/versions/{vid}/submit    {"comment": "Please review"}
POST …/versions/{vid}/decision  {"decision": "approved" | "rejected" | "changes_requested", "comment": "…"}
```

Transitions are the Stage 3.1 table:
* `registered → pending_approval`
* `pending_approval → approved | rejected | registered` (changes requested)

Every step appends a `knowledge_approvals` row, so history is never rewritten.
* Rejecting or requesting changes needs a comment (`422`). Comments are at most 500 characters.
* Deciding a version that is not pending returns `409`. A rejected version is final.
* Admins get `403` on decisions.
* A version id that belongs to another document returns `404`.
* Archived documents cannot be reviewed (`409`).

**No If-Match on decisions:** the decision is addressed to a version id, and a version's
content (hash, stored file) is immutable. An approval therefore always applies to exactly the
bytes that were reviewed. Concurrent decisions are serialised by the Stage 3.1 row lock, and
the second one gets `409`.

## 3. Upload lifecycle

```
client ──► auth + permission (401/403; body not read)
       ──► prepare_upload: document exists (404), not archived, source eligible,
           source not reference_only (409); transaction ended, so no DB connection
           is held while streaming
       ──► sanitise X-Filename, check the extension is allowed (422)
       ──► Content-Length > limit? → 413 before reading
       ──► stream body → private temp file  (hash + size + format inspection per chunk)
             • size > limit           → 413
             • client disconnect      → 400 upload_incomplete
             • bytes ≠ Content-Length → 400 upload_incomplete
             • X-Content-SHA256 ≠     → 422
             • format checks fail     → 422 (reason code)
             (on any failure: temp file deleted, document.upload_rejected audited)
       ──► same hash already a version of this document? → 409 (nothing stored)
       ──► storage.put_object(generated key) — atomic, never overwrites
       ──► one transaction: re-check document/source state, register_version (Stage 3.1;
           document row lock serialises numbering), version metadata, audit, commit
             • failure → rollback + delete the stored object (compensation)
       ──► temp file deleted (finally)
```

Temp files live in `<system temp>/dsh-ai-brain-uploads/` (mode 0700). Files older than 24 hours,
left by a crashed process, are purged at the start of each upload.

## 4. File validation

| Format | Signature | Extension | Structural checks (no execution, no rendering) |
|---|---|---|---|
| PDF | `%PDF-` at byte 0 | `.pdf` | `%%EOF` within the last 1 KiB (truncation); active-content markers (`/JavaScript`, `/JS`, `/Launch`, `/EmbeddedFile`, `/OpenAction`, `/AA`, `/XFA`) are recorded as **warnings** on the version for the reviewer |
| DOCX | ZIP (`PK\x03\x04`) | `.docx` | Only the central directory is read; nothing is decompressed except `[Content_Types].xml` (≤ 1 MiB). Must contain `[Content_Types].xml` and `word/document.xml` with the WordprocessingML main type. Refused: macros (`vbaProject.bin`, `macroEnabled`), encrypted members, unsafe member names (`..`, absolute, `\`, `:`), more than 2 000 members, more than 256 MiB uncompressed, any member over 1 MiB with a compression ratio above 100:1 (ZIP bomb) |
| TXT | no signature | `.txt` | Strict UTF-8 (BOM allowed), decoded incrementally across chunks; no NUL or control characters except tab, LF, CR and FF |

Further rules:
* The **content decides** the format. The extension must name the same format, and the
  Content-Type header is ignored.
* An executable renamed `.pdf` fails the signature check (`type_mismatch`). `report.pdf.exe`
  fails the extension allowlist (`unsupported_type`).
* Empty files are refused (`empty`).
* The **file name is display metadata only**:
  * percent-decoded, last path segment only (blocks traversal);
  * NFC-normalised, with control characters and `<>:"/\|?*` replaced by `_`;
  * leading dots and surrounding spaces stripped;
  * Windows device names prefixed with `_`;
  * at most 255 characters, keeping the extension.
* The name is never part of a storage path.

Reason codes stored in `document.upload_rejected` audit rows: `too_large`, `incomplete`,
`checksum_mismatch`, `unsupported_type`, `type_mismatch`, `empty`, `truncated`, `invalid_text`,
`macro`, `unsafe_archive`, `archive_limits`, `invalid`.

## 5. Storage abstraction

```python
class FileStorage(Protocol):
    provider: str
    async def put_object(self, key, source: Path, *, content_type) -> ObjectInfo  # never overwrites
    def get_object(self, key, *, chunk_size=65536) -> AsyncIterator[bytes]
    async def delete_object(self, key) -> None                                   # idempotent
    async def object_exists(self, key) -> bool
    async def get_metadata(self, key) -> ObjectInfo | None
```

* Business code depends only on the protocol, obtained through `create_storage(settings)`.
  An unknown `STORAGE_PROVIDER` fails closed with `503`.
* **Keys** are generated by `generate_object_key("documents", document_id, ext)`, giving
  `documents/<document uuid>/<random uuid hex>.<ext>`. No user input is ever part of a key.
  Keys are validated again by the adapter, and by the Stage 3.1 database CHECK (relative path,
  no `..`, no scheme, no backslash or control characters).
* **Local adapter (`STORAGE_PROVIDER=local`):**
  * Files go under `STORAGE_LOCAL_ROOT` (default `storage/`, git-ignored, never served by the
    web server).
  * Each resolved path must stay inside the root.
  * Writes go to a hidden `.part` file and are moved into place atomically. Existing objects
    are never overwritten. Blocking I/O runs in threads.
  * There are no public URLs.
* **Future S3-compatible adapter (not built; no provider chosen):**
  * Credentials come from environment variables or a secret manager and are never stored in
    PostgreSQL.
  * The bucket is private.
  * No permanent public URLs: authorised access uses short-lived signed URLs, which are never
    stored or logged.
  * Write with an `If-None-Match: *` precondition to keep the never-overwrite rule.

## 6. File integrity and duplicates

* SHA-256 and size are calculated while streaming, and checked against `Content-Length` and an
  optional client `X-Content-SHA256`.
* Detected MIME type, safe original name, size, hash, provider and key are stored on the
  version. The Stage 3.1 trigger makes these columns **immutable**.
* **Same bytes, same document:** refused (`409`, "already version N"). This is checked before
  storing, again under the document lock in `register_version`, and enforced by the
  `(document_id, content_hash)` unique constraint. An approved version is never overwritten.
* **Same bytes, another document:** accepted, and reported in `same_content_document_ids`
  (and as a count in the audit row). Documents are never merged automatically.
* Downloads re-verify size and hash (§2.5).

## 7. Version management

* Versions are numbered `max + 1` under a document row lock (Stage 3.1), with a unique
  `(document_id, version_number)` constraint.
* A new upload always creates a new version. Earlier versions, their files and their approval
  history are kept: nothing is deleted or overwritten, and a database trigger forbids deleting
  versions.
* The first version moves the document from `discovered` to `registered`.
* Each version records its uploader (`created_by_id`), `created_at`, approval fields and
  `metadata`:
  * `scan_status: "not_scanned"`
  * `detected_format`
  * `warnings`
* Statuses follow Stage 3.1: `registered → pending_approval → approved → (ingestion) → indexed
  → active → superseded`. The database CHECK `approved_before_ingest` makes it impossible for an
  unapproved version to reach any ingestion or active status.

## 8. Approval workflow

The Stage 3.1 approval service is reused as-is (§2.6). Only `approved` versions can later enter
ingestion (`approved → ingestion_pending`, Stage 3.1 transition table and database CHECK).

None of the following can be retrieved by agents: unapproved, rejected, archived and superseded
versions, or any version of a non-active document or source. The Stage 3.1 `access.py` resolver
serves only the document's current **active** version, of an active document, of an active
source, under an explicit agent access rule, with default deny.

This stage creates no chunks, no agent access rules, and activates no agents (tested).

## 9. Malware and file safety

* **No antivirus scanner is available** in the project, and none was added (that would need an
  owner decision on an engine such as ClamAV, plus its operations and cost).
* Every version is marked `scan_status: "not_scanned"`. **The system does not claim files are
  malware-free.**
* Mitigations in place:
  * strict allowlist of three formats, signature checks and macro refusal;
  * ZIP-bomb limits;
  * files kept in private storage with no public URLs;
  * nothing is executed, rendered or parsed server-side in this stage;
  * downloads are attachments with `nosniff` and a sandbox CSP;
  * PDF active content is flagged to reviewers.
* **Hook for scanning:** `metadata.scan_status` is mutable (it is not a trigger-protected
  content column). A future scanner should run after upload and before approval or ingestion,
  setting `clean`, `infected` or `error`. The ingestion stage should then refuse versions that
  are not `clean`, and approval should show the scan result.

## 10. Security summary

| Threat | Control | Test |
|---|---|---|
| Oversized upload | `Content-Length` pre-check plus a streaming limit (`UPLOAD_MAX_BYTES`, default 25 MiB) → 413 | API + unit |
| MIME spoofing / invalid signature | Signature detection; extension must agree; Content-Type ignored | API + unit |
| Malicious file names / path traversal | Sanitised display name; generated keys; root-confined adapter; DB CHECK | API + unit |
| Double extensions | Last-extension allowlist plus signature | API + unit |
| Empty / truncated files | `empty`, PDF `%%EOF`, ZIP central directory | API + unit |
| Interrupted / cancelled uploads | `upload_incomplete`; temp file removed; stale-file purge | API + unit |
| Duplicate uploads | 409; approved version untouched; nothing stored | API |
| Half-finished storage writes | Atomic rename; compensating delete if the DB step fails | API + unit |
| Unauthorised access | Explicit permission per route plus service re-check; 401/403 | API |
| Unauthorised approval | `knowledge.approve` only; admin 403 | API |
| Lifecycle bypass | Protected fields 422; no activation endpoint; Stage 3.1 transitions and CHECKs | API |
| Exposure widening | Lowering sensitivity needs `knowledge.approve` | API |
| Old / superseded versions reaching agents | No chunks or active versions created; Stage 3.1 access rules | API |
| Tampered stored file | Hash/size verification before download | API |
| Secrets in logs | Audit rows hold ids, hashes, sizes and reason codes, never content, storage keys or paths (tested); `canonical_url` secret parameters rejected | API |

## 11. RBAC

| Role | knowledge.manage | knowledge.approve | Effect |
|---|---|---|---|
| super_admin, owner | ✔ | ✔ | everything, including decisions and lowering sensitivity |
| admin | ✔ | ✘ | register, edit, upload, download, submit, archive; **no decisions**, no sensitivity lowering |
| coach, member | ✘ | ✘ | 403 everywhere |

No new permissions were created and no role gained any. As in Stage 3.2, reads require
`knowledge.manage`, because `knowledge.read` is held by every role.

## 12. Error handling

| Status | Code | When |
|---|---|---|
| 400 | `upload_incomplete` | Disconnect, or byte count ≠ `Content-Length` |
| 401 / 403 | `not_authenticated` / `permission_denied` | Auth / permission |
| 404 | `not_found` | Unknown document or version (or a version of another document), missing stored object |
| 409 | `conflict` | Duplicate URL, external id or file; archived document; ineligible or `reference_only` source; invalid workflow step |
| 412 | `precondition_failed` | Stale `If-Match` on PATCH |
| 413 | `payload_too_large` | File over `UPLOAD_MAX_BYTES` |
| 422 | `validation_error` | Payload, protected field, file name, checksum, unsupported or invalid file (field `file`, safe message) |
| 500 | `file_integrity_error` | Stored file does not match its recorded hash or size |
| 503 | `storage_unavailable` | Storage failure or unsupported provider (details only in server logs) |

Error messages never contain file contents, storage paths, keys or provider details.

## 13. Test coverage

All tests ran against the local Docker `*_test` database with `REQUIRE_SERVICES=1`. Files were
written to per-test temporary directories.

| File | Tests | Covers |
|---|---|---|
| `tests/unit/test_document_uploads.py` | 105 | Signatures, extension mismatch, MIME spoofing, UTF-8 rules across chunk boundaries, empty and truncated PDF/DOCX, PDF active-content warnings, macros, unsafe ZIP names, ZIP bomb, member/size limits, file-name sanitising (traversal, encoding, device names, length), checksum parsing, streaming reception (limits, `Content-Length` mismatch, disconnect, cancellation, checksum), stale temp purge, local storage (round trip, no overwrite, missing objects, unsafe keys, generated keys) |
| `tests/integration/test_knowledge_documents_api.py` | 86 | Registration rules and duplicates, source eligibility, RBAC per role and endpoint, listing, filters and pagination, PATCH protections, sensitivity lowering, `If-Match`, metadata edits preserving approvals, PDF/DOCX/TXT uploads, versions and history, duplicate and cross-document uploads, checksum, ignored Content-Type, 11 unsafe-upload cases, malicious file names, interrupted upload, document/source state, compensating delete, version scoping, download headers and integrity, the full approval workflow, rejection, archive, no activation or agent access, audit hygiene |

Results:
* Stage 2: 127 passed. Stage 3.1: 82 passed. Stage 3.2: 351 passed. Stage 3.3: 191 passed.
* **Full suite: 751 passed.** Ruff lint and format checks pass, and `alembic check` reports no
  new operations (head `0004_kms_seed`).

## 14. Known limitations

* **No malware scanning** (§9). Files are `not_scanned` and must not be described as safe.
* **Local storage only.** It suits development and a single server. A multi-instance
  deployment needs a shared object store (S3-compatible adapter still to be built, provider
  undecided).
* **Crash window:** if the process dies after `put_object` and before the database commit, an
  unreferenced object remains. It is harmless (private, never served) but should be removed by a
  future reconciliation job that deletes objects with no matching version row.
* **Formats:** PDF, DOCX and TXT only. TXT must be UTF-8. Legacy `.doc`, RTF, HTML, Markdown,
  audio and video are not accepted yet, even though the Stage 3.1 MIME allowlist would permit some.
* **Structural checks only:** a well-formed but malicious PDF or DOCX can pass. Only scanning
  and later sandboxed extraction address that.
* **Refused requests:** upload attempts refused *before the body is read* (401, 403, 404, 409
  for state) are not written to the knowledge audit log. Only attempts that reach file
  validation are.
* **Download double read:** downloads read the file twice (verify, then stream). That is fine
  at the 25 MiB default; revisit for much larger limits.
* **Self-approval** is still allowed (Stage 3.1 owner decision D3).
* The frontend has not been updated for these endpoints.
