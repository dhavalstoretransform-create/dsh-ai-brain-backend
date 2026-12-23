# Stage 3.8.2 – Retrieval Foundations (Part A)

Stage 3.8.2 Part A prepares the backend for retrieval (Stage 3.8.3) without serving any retrieval
yet. It fixes the retrieval-eligibility rule and a re-indexing defect found in the Stage 3.8.1
inspection, makes document language English-only, adds a non-English warning to extraction, and
reviews PDF text normalisation.

Part B (agent authorisation) is **designed, not implemented**:
`STAGE_3_8_2_B1_AGENT_AUTHORIZATION_DESIGN.md`. There is no migration 0009, no agent admin API and
no change to agent permissions in this stage.

Platform rules that apply throughout:
- English-only. No Arabic support, translation, multilingual routing or language detection.
- PostgreSQL is the source of truth and the authorisation boundary. Qdrant is only the vector
  search engine; its payload filters are never trusted for access.
- The five seeded agents stay inactive, with a `public` ceiling and no access rules. Nothing in
  this stage grants or activates anything.

### Owner decisions that affect Part A

| # | Decision |
|---|---|
| D1 | Do not rejoin hyphenated PDF line breaks yet. Measure the issue on extracted documents, add test cases, keep the current behaviour until the results are reviewed. |
| D2 | Accept `en` and `en-*` (en-US, en-GB, …). Reject other language codes with HTTP 422. |
| D4 | Retrieval keeps the `knowledge.read` permission. No `knowledge.retrieve`. |

D3, D5 and D6 concern Part B and are recorded in the B1 design document.

## 1. Retrieval eligibility: the verified serving run (A1, A2)

`app/modules/knowledge/access.py` (`retrievable_chunks`, `authorize_chunk_ids`).

**Before (Stage 3.7).** A chunk was retrievable if its chunking run was `current` and its
`indexing_status` was `indexed`. Re-chunking immediately made the old run `superseded`, so a
version had nothing retrievable until the new run was embedded and verified. `indexing_status`
also only records the chunk's latest verified point, not a fact about a specific collection.

**Now.** A chunk is retrievable only if it is embedded in a **verified indexing run** of its own
version and chunking run, checked with an `EXISTS` subquery (a version verified in two
collections never returns a chunk twice). Every earlier condition still applies: agent active;
source, document and version active and approved; the document's current version; sensitivity
within the agent's ceiling; document rule over source rule; restricted content needs a document
rule; default deny.

Both functions take an optional `collection_id`. With it, the verified run must be in that
collection, which is what Stage 3.8.3 will pass for the collection it searched.

Re-chunking timeline:

| Moment | Old chunks | New chunks |
|---|---|---|
| Re-chunked | retrievable (old run still verified) | not retrievable |
| New run embedded | retrievable | not retrievable |
| New run's indexing fails | retrievable; cleanup of the old run refused | not retrievable |
| New run verified (old becomes `superseded`) | **not** retrievable, even though their points still exist | retrievable |
| Old run cleaned up | gone | retrievable |

## 2. Re-indexing a superseded run (A3)

The chunking worker reuses an existing chunking run when the same configuration is chosen again,
and the embedding worker reuses its embedding run. Their indexing run was `superseded`, and the
indexer refused it with `indexing_run_busy`, so the version could not go back to that
configuration without cleanup first.

Now `superseded → indexing` is an allowed transition (`INDEXING_RUN_TRANSITIONS`). The indexer
(`IndexingWorker._begin`):
- moves the run to `indexing`, clears `superseded_at` (database check `superseded_recorded`), and
  resets its counters;
- runs in re-verify mode: reads the existing points first and rewrites only missing or differing
  ones (`upserted = 0` when nothing changed);
- on verification, supersedes the other verified run of the version in that collection, as for
  any run.

The run is not served while it is `indexing`. A run in `deleting` is still refused
(`indexing_run_busy`: "finish or retry the cleanup first"), and cleanup still refuses a run whose
indexing job is active.

## 3. English-only document language (A4)

`app/modules/knowledge/schemas.py`. Document create and update accept only
`^en(-[A-Za-z0-9]{1,8})*$`, at most 16 characters (the column width): `en`, `en-US`, `en-GB`,
`en-us`, `en-001`, `en-Latn-US`. Everything else is `422`: `fr`, `ar`, `de-DE`, `es-MX`, `eng`,
`english`, `en_US`, `en-`. The tag is stored as sent. Existing rows are not changed; the Neon
development database has one document, with `en`.

## 4. Non-English extraction warning (A5)

`app/modules/extraction/quality.py` (`is_english`, `language_warning`),
`app/modules/extraction/worker.py`. When extracted metadata declares a language whose primary
subtag is not `en`, the extraction gets a
`language_not_english` warning (severity `warning`). The extraction still succeeds and nothing is
rejected. A missing declaration is not a warning: most PDFs and text files declare none. The
message is fixed and never echoes the declared value. No language detection is performed. Today
only the HTML extractor declares a language (`<html lang>` or `Content-Language`); PDF, DOCX and
TXT extractions carry none, so they never get the warning.

## 5. Normalisation review (A6)

### Ligatures: implemented, normaliser 1.1

`app/modules/extraction/normalize.py`, `NORMALIZER_VERSION = "1.1"`. Latin typographic ligatures
U+FB00–FB06 are expanded (`ﬁ` → `fi`, `ﬄ` → `ffl`, `ﬅ`/`ﬆ` → `st`), so the text is searchable by
its letters. Nothing else is folded: this is not NFKC (`x²`, `①` are unchanged). Existing
extractions keep their 1.0 output until re-extracted.

### PDF line-break hyphenation: measured, not changed (D1)

Line-end hyphens are kept exactly as extracted, in every format. To measure the issue:

- `app/modules/extraction/hyphenation.py` `measure(text)` counts candidates (a letter + `-` at a
  line end followed by a letter) and splits the lowercase–lowercase ones (what a rejoin rule would
  touch) by evidence in the same text: the joined word occurs elsewhere (rejoining likely right),
  the hyphenated word occurs inside a line elsewhere (rejoining likely wrong), both, or neither.
  It returns counts only, never words.
- `python -m scripts.measure_hyphenation [--root storage]` runs it over every stored extraction in
  local storage, read-only, and prints counts per input format.

**Result on the data available now:** local storage holds one extraction, a `txt` document
(26 lines, 0 candidates). There is no extracted PDF yet, so the PDF question is still open. The
run should be repeated once real PDFs have been extracted, and the counts reviewed before any
rejoin rule is enabled.

## 6. Tests (A7)

All tests use the local Docker PostgreSQL `*_test` database and the local Qdrant with `test_`
prefixes. Neon is never used.

- `tests/integration/kms_fixtures.py`: `add_chunks` now also records a constraint-valid embedding
  run, chunk embeddings and a verified indexing run in a fixture collection row (no Qdrant
  collection is created), so the Stage 3.1 access tests exercise the new rule.
- `tests/integration/test_qdrant_indexing.py`:
  - retrieval follows the verified run through re-chunking (old chunks served until the new run is
    verified, then excluded; new chunks served after; `collection_id` scoping);
  - a failed replacement never interrupts the verified chunks, and their cleanup is refused;
  - a superseded run is re-indexed when its configuration returns (same run, points reused,
    `upserted = 0`, the other run superseded, its chunks served again);
  - a `deleting` run is still refused with `indexing_run_busy`.
- `tests/unit/test_indexing.py`: the `superseded → indexing` transition, and never straight to `verified`.
- `tests/integration/test_knowledge_documents_api.py`: English tags accepted as sent; other codes
  rejected on create and update.
- `tests/unit/test_extraction_normalize_quality.py`: ligature expansion without NFKC folding;
  line-end hyphens kept in PDFs and other formats; the measurement's classification; the
  normaliser version; the language warning.
- `tests/unit/test_extraction_extractors.py`: a real generated PDF keeps `infor-\nmation` through
  extraction and normalisation, and the measurement finds it.
- `tests/integration/test_extraction_worker.py`: `fr` and `de-DE` pages get the warning and still
  succeed; `en-GB` and no declaration do not.

## 7. Deployment notes

- No migration in this stage. Neon was not modified.
- No agent was activated and no access rule was created or changed, locally or on Neon.
- No permanent Qdrant collection was created; the tests' `test_` collections are deleted.
- Running workers must be restarted to use normaliser 1.1, the language warning and the
  re-indexing fix.

## 8. Limitations

- No retrieval endpoint exists yet (Stage 3.8.3). The BGE-M3 adapter still rejects
  `input_type="query"`.
- PDF hyphenation has not been measured on a real PDF: none has been extracted yet.
- The language warning relies on declared metadata only; undeclared non-English text is not detected.
- Existing extractions keep normaliser 1.0 output until re-extracted.
