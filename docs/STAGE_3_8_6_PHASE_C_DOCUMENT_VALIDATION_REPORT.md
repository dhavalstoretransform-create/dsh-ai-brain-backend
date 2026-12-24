# Stage 3.8.6 – Phase C: Document Inspection and Validation Report

Date: 2026-12-24. Phase C is inspection and validation only. Nothing was uploaded, registered, approved,
extracted into the database, chunked, embedded or indexed.

**Authorization basis:** technical authorization by the project manager (2026-12-24) for isolated local
experimentation. This is **not owner approval**. Owner decisions D1–D5 remain PENDING
(`docs/STAGE_3_8_6_BLOCKER_RESOLUTION_STATUS.md`).

**Result:** both documents were inspected. Both are **eligible for ingestion into the local benchmark**. None is
quarantined. The catalog's `pdf_active_content:JS` warning was investigated, found to be a false positive, and
is kept on record.

## 1. Environment check

| Check | Result |
|---|---|
| Benchmark database (read-only snapshot) | `dsh_ai_brain_benchmark`, `0009_agent_authorization`. 0 documents, 0 versions. 5 seeded agents, all inactive and `public`. Tuple counters 4977/368/28, unchanged since Phase B. |
| Qdrant (read-only) | No collections |
| `storage/benchmark` | Not created |
| Repository `.env` | Never opened. The inspection ran from an empty scratch folder with an audit hook that aborts on any open of the repository `.env`. |
| Snapshot before and after Phase C | Identical |

No API, worker or launcher process was started in Phase C, because none was needed.

## 2. Documents

`DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf` was excluded, as instructed.

| Property | `DSH_OWNER_VOICE_GUIDE.pdf` | `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` |
|---|---|---|
| Size | 6,813 B | 235,224 B |
| SHA-256 | `647b0e1c503bc8d364607d47e1666bea0543dbba60845b32a9bb13ce7154a297` | `2bdeef04120288206113f9aac43d2690267c32554b3ba832554d5be5b7fcff35` |
| Header / `%%EOF` | `%PDF-1.4` / present | `%PDF-1.4` / present |
| Producer | ReportLab PDF Library | ReportLab PDF Library |
| Metadata keys | Author, CreationDate, Creator, Keywords, ModDate, Producer, Subject, Title, Trapped (values not reproduced) | same |
| Encrypted | No | No |
| Pages | 2 | 78 |
| Objects resolved | 10 | 163 |
| Images / XObjects | none | none |
| Structure repair | pypdf repaired an incorrect `startxref` pointer (`strict=False`). This is the known malformed cross-reference table, and parsing succeeds. | same |
| Original file unchanged after inspection | Yes (hash, size and mtime re-checked) | Yes |

The two files are different (hashes differ). Cross-document 8-word shingle overlap is 0.0001, so there is no
duplicate content between them.

## 3. Security findings

### 3.1 Application validator (`app/modules/knowledge/file_validation.py`, `FileInspector`)

The files were streamed in 64 KiB chunks, exactly as an upload would be.

| File | Validator result |
|---|---|
| Voice guide | Accepted, `warnings = []` |
| Catalog | Accepted, `warnings = ["pdf_active_content:JS"]` |

The validator is a raw byte scan. It flags the byte sequence `/JS` anywhere in the file, including inside
encoded stream data. It does not parse the PDF, so on its own it cannot decide whether a marker is executable.

### 3.2 Structural active-content scan (pypdf 7.4.2; pypdf never executes JavaScript)

Every resolved object was checked, including objects stored inside object streams, for:

- active keys: `/JS`, `/JavaScript`, `/OpenAction`, `/AA`, `/Launch`, `/EmbeddedFile(s)`, `/XFA`, `/RichMedia`,
  `/SubmitForm`, `/ImportData`, `/GoToR`, `/GoToE`, `/Sound`, `/Movie`;
- action types `/S` of the same kinds.

| Check | Voice guide | Catalog |
|---|---|---|
| Catalog keys | `/PageMode`, `/Pages`, `/Type` only | same |
| `/OpenAction` or `/AA` on the catalog | none | none |
| `/Names` JavaScript or EmbeddedFiles tree | none | none |
| AcroForm or XFA | none | none |
| Annotations or links | 0 | 0 |
| URI actions | 0 | 0 |
| Objects with active keys or actions | **0** | **0** |
| Active markers inside decompressed object streams | 0 | 0 |

### 3.3 The catalog warning: investigation

| Item | Finding |
|---|---|
| Original warning | `pdf_active_content:JS`, from the upload validator |
| Occurrences of `/JS` in the file | **1**, at byte offset 109,804 |
| Location | Inside the **stream data** of object 118, a page content stream encoded with `[/ASCII85Decode /FlateDecode]` (565 bytes into 3,432 bytes of encoded data). It is not in any dictionary. |
| Why the bytes appear | ASCII85 encodes binary data using printable characters, including `/`, `J` and `S`. The three characters are part of the encoded data and are not a PDF name token. The following byte is a letter, so `/JS` is not a standalone token. |
| Decoded stream (structure only) | 6,558 bytes containing only text and graphics operators: `BT`/`ET` ×10, `Tf` ×10, `Tj` ×49, `cm` ×10. **No `/JS` after decoding.** A content stream cannot carry an executable action. |
| Other active markers (`/JavaScript`, `/Launch`, `/EmbeddedFile`, `/OpenAction`, `/AA`, `/XFA`) | None anywhere in the file |
| **Outcome** | **False positive.** The PDF has no JavaScript, actions, forms, annotations or embedded files. |
| Warning handling | **Kept.** It is not suppressed, and the file is not modified or re-exported. The upload will record the same warning on the version, and the ingestion run will check it is exactly `["pdf_active_content:JS"]`. |

### 3.4 Remaining risk

- **Parser risk:** a crafted PDF could target the parser itself. These files are ReportLab-generated with no
  active content, and extraction runs in the application's sandbox child process: sockets disabled, no
  settings, database or storage access, a hard wall-clock timeout and output-size checks.
- **Windows limitation (documented in the sandbox):** POSIX memory and CPU limits do not apply on Windows; only
  the timeout and output-size checks do. The unit test for those limits is skipped on Windows for that reason.
  Accepted for two small, structurally clean, owner-supplied files in an isolated local database.
- **Viewer risk:** none in this pipeline. Text is extracted and never rendered or opened in a PDF viewer.
- **Assessment scope:** this is a structural assessment, not a guarantee. It does not change the owner's D2
  decision, which stays PENDING.

## 4. Extraction findings

Produced with the application's own extractor (`PdfExtractor`, pypdf 7.4.2), `normalize` and quality `assess`,
run in-process for inspection only. Nothing was written to the database, and no text was printed or stored.

| Property | Voice guide | Catalog |
|---|---|---|
| Status | succeeded | succeeded |
| Pages / pages with text | 2 / 2 | 78 / 78 |
| Empty pages | none | none |
| Smallest page | 2,647 characters | 2,048 characters |
| Sections | 2 (paragraph) | 78 (paragraph) |
| Characters (raw → normalized) | 6,117 → 6,100 | 307,227 → 307,142 |
| Words | 864 | 47,958 |
| Replacement characters (U+FFFD) | 0 | 0 |
| Non-ASCII characters | 12 | 1,292 (typographic punctuation; normalized in chunking) |
| Duplicate-line ratio | 0.0 | 0.0021 |
| Whitespace ratio | 0.140 | 0.153 |
| Extractor warnings | none | none |
| Quality warnings / errors | none / no | none / no |
| OCR needed | no | no |

Both are well within limits (≤ 1,000 pages, ≤ 10 M characters, ≤ 25 MiB upload).

## 5. Ingestion workflow (Stages 3.3–3.7) and lifecycle gates

Every step goes through the API with the local administrator account, and the workers run through the launcher.
No direct SQL is used.

| Step | Endpoint / worker | Gate enforced by the application |
|---|---|---|
| Register | `POST /knowledge/documents` | `knowledge.manage`; source not rejected or archived (`pending_review` is allowed); English language |
| Upload and validate | `POST /knowledge/documents/{id}/upload` | `knowledge.manage`; signature and extension match; `%%EOF`; size ≤ 25 MiB; `X-Content-SHA256` must match; active-content warnings recorded |
| Submit | `POST …/versions/{v}/submit` | `knowledge.manage` |
| Approve version | `POST …/versions/{v}/decision` | `knowledge.approve` |
| Extract | `POST …/versions/{v}/extractions` + `extractor` worker | **Only an approved version**; not archived, rejected or superseded; source not rejected or archived; has a stored file |
| Chunk and embed | `POST …/chunking-jobs` (`embed`) + `chunker`, `embedder` | A successful extraction must exist |
| Index | `POST /embedding-runs/{id}/indexing-jobs` + `indexer` | Collection policy; reconciliation and deletion need `knowledge.approve` |
| Activate version | `POST …/versions/{v}/activate` | `knowledge.approve`; the version is `indexed`; chunks verified in a collection |
| Source to active | `POST /knowledge/sources/{id}/status` | `pending_review` → `approved` → `active` (the only allowed path) |
| Retrieval | `POST /knowledge/agents/{key}/retrieval/search` | Active and approved source, document and current version; verified indexing run; sensitivity ceiling; agent rules; active agent mapped to the caller's role |

**Blockers:** none for ingestion (register → index → activate). Every gate is met with the existing
administrator account, using approval notes that cite the technical authorization.

- The application does not enforce separation of duties, so the same account can upload and approve. This is
  allowed by the code and recorded in the audit log under that account.
- **Known gap for Phase F (agreed solution):** there is no way to create an agent or a role. The agreed approach
  is a new audited `POST /knowledge/agents` endpoint (`agents.manage`) that always creates the agent inactive,
  `public` and with no rules, plus the existing `member` role for the evaluation user. This is not a security
  bypass: activation, the sensitivity ceiling, rules and role mapping still go through the existing audited
  endpoints.

## 6. Processing eligibility

| Document | Eligibility | Warning | Required next action |
|---|---|---|---|
| `DSH_OWNER_VOICE_GUIDE.pdf` | **ELIGIBLE** | none | Register, upload, submit, approve (technical authorization note), then extract |
| `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` | **ELIGIBLE**, warning kept | `pdf_active_content:JS` (false positive, recorded) | Same; the upload must report exactly this warning, or the run stops for this file |

## 7. Tests executed (actually run)

`tests/unit/test_document_uploads.py`, `test_extraction_extractors.py`, `test_extraction_normalize_quality.py` and
`test_extraction_sandbox.py` ran through the isolated runner (no repository `.env`): **219 passed, 1 skipped**.
The skip is the POSIX resource-limit test, which cannot run on Windows. The Phase B full suite (1,948 passed, 3
skipped) was not repeated, because no code changed.

## 8. Files

- **Repository:** this report only.
- **Outside the repository:**
  - the inspection script and JSON output, in the session scratchpad;
  - the earlier upload script, renamed to `%LOCALAPPDATA%\dsh-benchmark\upload_two_pdfs.py.hold` so it cannot be
    run by mistake before the ingestion phase. It was never run.

Neon, production and the five seeded agents were not touched. The original PDFs were not modified.

---

## Execution record: upload and approval (2026-12-24, about 17:03 local)

The operator ran `%LOCALAPPDATA%\dsh-benchmark\upload_two_pdfs.py` (SHA-256 prefix `d35d36358c97e48b`) in their own
terminal. It started the API through the launcher, logged in with the local administrator account and logged out
at the end. The script reported `all_ok=true`, and the results below were verified independently with read-only
queries.

| Check | Voice guide | Catalog |
|---|---|---|
| Register / upload / submit / decision | 201 / 201 / 200 / 200 | 201 / 201 / 200 / 200 |
| Document | `ffa9534a-…`, `registered`, `internal`, `en`, no current version yet | `b8c1cb45-…`, same |
| Version 1 | `9019c37e-…`: `approved` / `approved`, not activated | `77399894-…`: `approved` / `approved`, not activated |
| Stored hash = local hash | yes (`647b0e1c…`) | yes (`2bdeef04…`) |
| Warnings stored on the version | `[]` | `["pdf_active_content:JS"]` (kept) |
| Duplicate content | none | none |
| Stored file | `storage/benchmark/documents/…`, 6,813 B, hash matches | `storage/benchmark/documents/…`, 235,224 B, hash matches |

- **Approval trail:** 4 `knowledge_approvals` rows (pending, then approved, per version). Each carries the note
  *"Technical benchmark authorization by project manager, 2026-12-24 (local benchmark only). Not owner approval;
  owner decisions D1-D5 remain pending."* The uploader and approver are the same administrator account, which
  the application allows (no separation of duties).
- **Knowledge audit:** 10 rows. `document.registered`, `version.registered`, `document.upload_accepted`,
  `version.pending_approval` and `version.approved`, two of each.
- **Authentication audit:** 2 failed logins (one unknown email, one wrong password), then
  `auth.login_succeeded` and `auth.logout`, all from 127.0.0.1. The session's refresh token is revoked (2 of 2
  tokens revoked). One throttling row from the failed attempt remains in `login_attempts`.
- **Unchanged:** both sources stay `pending_review`. The 5 seeded agents, roles, rules and mappings are unchanged
  (checksums identical). There are no extraction, ingestion, chunk or indexing rows, no Qdrant collections, and
  no new files in the development `storage/documents` or `storage/extractions`.
- The original PDFs are unchanged (hashes re-checked).
- Tuple counters went from 4977/368/28 to 5002/378/29, which is consistent with the rows above and the
  login-throttle bookkeeping.

Next: Phase D, extraction through the `extractor` worker (launcher), then chunking and embedding.
