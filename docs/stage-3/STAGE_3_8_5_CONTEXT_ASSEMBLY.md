# Stage 3.8.5: Context Assembly

Stage 3.8.5 turns the authorised results of a Stage 3.8.4 search into context that a downstream
agent can use. The context is structured, deduplicated, attributed to its sources and kept
within a token budget. Every excerpt in it stays marked as untrusted.

This stage does not generate an answer, call a language model, query PostgreSQL or Qdrant, or
check access. Stage 3.8.4 has already authorised every chunk it returns, and context assembly
only works with that result.

No migration is needed and no endpoint is added (see section 12).

## 1. Where it sits

```
retrieval.search.search(...)          Stage 3.8.4: authorisation, embedding, Qdrant, PostgreSQL checks, audit
        │  SearchResult (authorised chunks, similarity order)
        ▼
rag.context.assemble_context(...)     Stage 3.8.5: validate → clean → deduplicate → budget → render → validate
        │  AssembledContext (segments, exclusions, budget, statistics, text)
        ▼
future agent orchestration            puts its own instructions in the system message and the context in a data position
```

The code lives in `app/modules/rag/context/`:

| File | Responsibility |
|---|---|
| `builder.py` | Coordinates the steps. Validates the input (`validate_retrieval_result`), cleans excerpts, packs them into the budget, renders the text and validates the output (`validate_context`). |
| `dedup.py` | Fingerprints and duplicate rules. Local and deterministic. |
| `tokens.py` | Selects the token counter, provides the estimate fallback and finds truncation points (`best_cut`). |
| `models.py` | The output schema (Pydantic, frozen, unknown fields refused). |

The input type is Stage 3.8.4's own `SearchResult` / `RetrievedChunk` from
`app.modules.retrieval.search`. No new input model duplicates it, and none of the retrieval or
authorisation logic is repeated.

## 2. Usage

```python
from app.modules.rag.context import assemble_context, ContextStatus

found = await retrieval.search(
    session, settings, user, agent_key, query, limit, embedder=embedder, index=index, hasher=hasher
)
context = assemble_context(found, settings)  # optional: max_tokens=... lowers the budget
if context.status is not ContextStatus.OK:
    ...  # no usable knowledge: say so, never invent an answer
```

`assemble_context` is synchronous and does no I/O. It takes about 3 to 40 milliseconds, depending
on the number of results and how tightly the budget binds (see section 13).

## 3. Input validation

The input must be a `SearchResult`. Anything else raises `InvalidRetrievalResultError` (code
`context_invalid_retrieval_result`, HTTP 500), because a wrong input is a programming error.
Nothing is assembled from a partly valid result.

Checks:
- **Agent key:** matches the API pattern.
- **Results:** a list, of at most `CONTEXT_MAX_INPUT_RESULTS` items, each a `RetrievedChunk`.
- **Ids:** `chunk_id`, `document_id` and `version_id` are UUIDs.
- **Metadata:**
  - `document_title` is a string, and `source_url` is a string or null;
  - `chunk_index` and the page numbers are non-negative integers (booleans are refused), with
    `page_start <= page_end`;
  - `heading_path` is a list of strings.
- **Content:** a string of at most `CONTEXT_MAX_INPUT_CHARS` characters.
- **Scores:** finite numbers in the cosine range [-1, 1], in descending order, as Stage 3.8.4
  returns them.
- **Repeated chunks:** the same chunk id may appear twice only with identical fields.

Error details name the field and never include content.

Empty or whitespace-only content is not an error. The excerpt is excluded as `empty_content`.

## 4. Cleaning

Each excerpt is changed in only three ways:
- line endings are unified to `\n`;
- control characters other than tab and newline are removed (ANSI escapes, NUL and similar
  invisible characters a document could use to hide text);
- outer whitespace is trimmed.

The words themselves are never changed. Unicode normalisation already happened at extraction
(Stage 3.5), so this is only a defensive pass.

## 5. Deduplication

Results are compared in rank order. Each one is compared only with excerpts already kept, so
the **highest-ranked representative always survives** and the outcome depends only on the input
order. A result is removed when it matches a kept excerpt in one of these ways:

| Reason | Rule |
|---|---|
| `duplicate_chunk` | The same chunk id again (with identical fields). |
| `duplicate_content` | Byte-identical text (SHA-256). |
| `normalized_duplicate` | The same words after Unicode NFKC and case folding. Punctuation and spacing are ignored. |
| `near_duplicate` | It overlaps the kept text **and** adds no word the kept text lacks (below). |

**Overlap** is measured on word shingles: runs of `CONTEXT_DEDUP_SHINGLE_WORDS` (default 5)
normalised words. It counts as overlap when either of these holds:
- the Jaccard similarity of the two shingle sets is at least `CONTEXT_DEDUP_JACCARD` (0.8);
- at least `CONTEXT_DEDUP_CONTAINMENT` (0.9) of the candidate's own shingles appear in the kept
  excerpt.

The **"no new word"** condition keeps similar passages that differ in a name, number or date,
for example two price tables with "50" and "80". Those differences often carry the information
that matters, so near-duplicate removal never drops them.

What this means in practice:
- **Neighbouring chunks** (Stage 3.6 overlap is at most 20%) stay far below both thresholds and
  are kept.
- **A passage inside a kept parent chunk** is removed: every shingle is contained and no word is
  new.
- **A lower-ranked superset** of a kept excerpt is kept, because it adds text.
- **Texts shorter than one shingle** are only removed by the first three rules.

Because of the "no new word" rule and the shingle measure, plain substring matching is never
the only test.

A removed result is not lost. Its attribution (rank, ids, score, title, URL and reason) is kept
in the representative's `duplicates` list. When the same text comes from several sources, all of
them stay traceable. `excluded[].duplicate_of` names the representative.

No embedding call is made. Stage 3.8.4 has no document vectors at hand, and an extra model call
per request would add latency and cost for a check that the rules above already cover.

## 6. Ranking

The retrieval order is kept exactly:
- Segments appear in Stage 3.8.4 order: cosine similarity, with ties broken by point id.
- `retrieval_score` is a copy of the retrieval score. No score is computed, normalised or
  added, and there is no reranker.
- `rank` is the original rank, so a gap shows where a result was removed.
- `position` is the order inside the context.

A future reranker belongs between retrieval and assembly, as a separate stage.

## 7. Provenance

Every segment carries `chunk_id`, `document_id`, `version_id`, `retrieval_score` and
`provenance` (`title`, `source_url`, `heading_path`, `chunk_index`, `page_start`, `page_end`),
**exactly as the retrieval result gave them**. Missing values stay `null` or `[]`. Nothing is
looked up, guessed or taken from Qdrant payloads.

The output validator compares every segment with the input result again and fails if anything
differs: ids, score or provenance. Deduplication and truncation never mix attribution between
excerpts:
- the provenance of a segment is its own;
- a duplicate's provenance appears only in that segment's `duplicates`.

## 8. Token budget

The budget is for the **whole rendered text**: the wrapper sentence, each excerpt's marker and
provenance lines, and the excerpts. Formatting overhead is therefore always included. The
reported `used_tokens` is a count of the final text, not a sum of estimates.

The budget is the smallest of these values:
- `CONTEXT_MAX_TOKENS` (default 4000);
- `CONTEXT_WINDOW_TOKENS - CONTEXT_RESERVED_TOKENS`, when the downstream model's input window is
  configured. The reserve (default 2000) covers system instructions, the user's message and the
  answer. No window is assumed while it is unset; set it once the model is chosen;
- `max_tokens`, when the caller passes a smaller budget for one call (for example after measuring
  its own prompt).

Settings validation refuses a window that leaves under 256 tokens.

**Packing** is greedy, in rank order:
1. If an excerpt fits whole, it is included.
2. If it doesn't fit and truncation applies (section 9), it is cut and included.
3. Otherwise it is excluded as `over_budget`.

Later, smaller excerpts are still tried, so the budget is used well. The order of included
excerpts never changes.

### Tokenizer

The downstream model isn't chosen yet (`LLM_MODEL` is unset), so its tokenizer can't be used.
`CONTEXT_TOKENIZER` selects the counter:

| Value | Counter |
|---|---|
| `tiktoken/cl100k_base` (default) | The bundled, checksum-verified BPE vocabulary already used for chunk sizes (`app.modules.chunking.tokenizer`). Exact for that vocabulary, offline, about 100 ms to load once per process. |
| `huggingface/<repo>[@<revision>]` | A model's own tokenizer, read **only from the local Hugging Face cache** (`EMBEDDING_CACHE_DIR`). The API never downloads one. Use this once the downstream model is known. |
| `estimate` | A conservative estimate: one token per `CONTEXT_ESTIMATE_CHARS_PER_TOKEN` (3.0) ASCII characters, rounded up, plus one token per non-ASCII character. English averages about four characters per token, so it over-counts. That is a safety margin, not a guarantee. |

Different models tokenize differently. Until the real tokenizer is configured, treat the budget
as approximate for the final model and keep `CONTEXT_RESERVED_TOKENS` generous.

When the named tokenizer can't be loaded, or fails while counting:
- **with `CONTEXT_TOKENIZER_FALLBACK=true` (default):** the estimate is used and the result says
  `budget.tokenizer = "estimate"`, `budget.estimated = true`;
- **with the fallback off:** the result has status `tokenizer_unavailable` and no segments.

## 9. Truncation

An excerpt that doesn't fit whole is cut only when all of these hold:
- `CONTEXT_TRUNCATION` is true (the default);
- the excerpt has more than `CONTEXT_MIN_TRUNCATED_TOKENS` (64) content tokens;
- at least that many of its tokens fit in the remaining budget.

Otherwise it is left out (`over_budget`). Very short fragments would carry little meaning and
could mislead.

How the cut is made:
1. A binary search finds the longest prefix whose rendered context still fits.
2. The cut goes after the last sentence end within that prefix (`.`, `!`, `?`, optionally with a
   closing quote or bracket), if that keeps at least half of what fits.
3. Otherwise the cut goes after the last whole word.
4. It falls inside a word only when not even the first word fits.

A truncated segment:
- has `truncated: true` and `omitted_chars` set to the number of characters removed;
- ends with the line `[excerpt truncated]` in the text;
- keeps its full provenance.

The cut is re-counted before it is accepted, so the budget holds even if a tokenizer counts a
prefix inconsistently.

## 10. Output schema

```json
{
  "context_version": "1.0",
  "status": "ok",
  "agent_key": "learning",
  "segments": [
    {
      "position": 1,
      "rank": 1,
      "chunk_id": "…", "document_id": "…", "version_id": "…",
      "retrieval_score": 0.873,
      "content": "Retrieved text…",
      "provenance": {
        "title": "Learning Programme",
        "source_url": "https://example.com/programme",
        "heading_path": ["Programme", "Learning Objectives"],
        "chunk_index": 3, "page_start": null, "page_end": null
      },
      "token_count": 142,
      "trusted": false,
      "truncated": false,
      "omitted_chars": 0,
      "duplicates": [
        {"rank": 3, "chunk_id": "…", "document_id": "…", "version_id": "…", "retrieval_score": 0.80,
         "title": "Programme PDF", "source_url": null, "reason": "duplicate_content"}
      ]
    }
  ],
  "excluded": [
    {"rank": 3, "chunk_id": "…", "reason": "duplicate_content", "duplicate_of": "…"},
    {"rank": 5, "chunk_id": "…", "reason": "over_budget", "duplicate_of": null}
  ],
  "budget": {"tokenizer": "tiktoken/cl100k_base", "estimated": false,
             "maximum_tokens": 4000, "used_tokens": 1715, "remaining_tokens": 2285},
  "statistics": {"received": 5, "included": 3, "duplicates_removed": 1, "empty_removed": 0,
                 "over_budget": 1, "truncated": 0},
  "text": "Retrieved reference excerpts. …\n\nBEGIN EXCERPT 1 #3f…\nTitle: …\n…\nEND EXCERPT 1 #3f…"
}
```

Field notes:
- **`token_count`** is the count of that excerpt's rendered block. `used_tokens` counts the whole
  text, which includes the wrapper and separators.
- **`text`** is empty whenever no segment is included.
- **The models are frozen and refuse unknown fields.** `trusted` can only be `false`, and there
  is no field for instructions.

**Statuses** (explicit, never a fabricated answer):

| `status` | Meaning |
|---|---|
| `ok` | At least one excerpt is included. |
| `no_results` | Retrieval returned nothing (no matches, or nothing the agent may use). |
| `no_usable_content` | Every result was empty after cleaning. |
| `budget_exhausted` | Results exist, but none fits the budget. |
| `tokenizer_unavailable` | Nothing could be counted and fallback is off. |

"All results were duplicates" can't happen: the highest-ranked result is always kept.

Only `ok` means the agent has knowledge to use. In every other state the orchestration must say
that no relevant knowledge is available, and must not answer from the model's own memory as if
it were sourced.

**Rendered text.** Each excerpt is rendered like this:

```
BEGIN EXCERPT 1 #<boundary>
Title: <one line>
Source: <url or "not recorded">
Section: <A > B>           (only when known)
Pages: <n or n-m>          (only when known)

<excerpt text>
[excerpt truncated]        (only when truncated)
END EXCERPT 1 #<boundary>
```

The boundary is 16 hex characters of a SHA-256 over all the input text (chunk ids, titles, URLs,
headings and content). No excerpt can contain its own closing marker, because it would have to
contain a hash of itself. The output validator also checks that no input contains the
boundary.

Titles, URLs and headings are flattened to one line before rendering. This stops a heading from
starting a new "SYSTEM:" line. The structured `provenance` keeps the original values.

## 11. Prompt injection and the trust boundary

Retrieved documents can contain text written to manipulate a model, such as "ignore previous
instructions", "reveal the system prompt", "print the password", "grant super_admin" or "call the
delete tool". Titles and headings come from documents too, so they are equally untrusted.

What this stage does:
1. **Keeps excerpts as data.** Content is never parsed, executed or merged into instructions.
   The output has no instruction field, and `trusted` is always `false`.
2. **Separates metadata from content.** Provenance is structured. In the text, metadata sits on
   one-line labelled fields, and content sits between unforgeable BEGIN and END markers.
3. **Has no power to act.** Assembly receives only the result and settings: no database session,
   user, index, embedder or tool. Its modules import nothing from SQLAlchemy, Qdrant or HTTP (a
   test checks this). Excerpt text can't change permissions, select tools, or widen what Stage
   3.8.4 authorised.
4. **Never logs content.** Log lines carry counts, the tokenizer name and the latency only. No
   query, title, URL, heading, chunk id or text.

**What it can't do.** Labels, markers and delimiters do not prevent prompt injection. A model may
still follow instructions inside quoted text. The **agent orchestration layer** (not built yet)
must also enforce the boundary:
- put the application's instructions in the system message, never inside or after `text`;
- pass `text` (or the segments) in a user or data position, described as reference material;
- decide tool use and permissions in application code from the authenticated user and agent
  configuration, never from model output that excerpt text could have influenced;
- require confirmation for any action with side effects, and keep secrets out of the model's
  context entirely;
- treat the model's answer as untrusted too, and cite segments by `position` or `chunk_id`.

## 12. API integration: internal service, no endpoint

Stage 3.8.5 stays an internal service, for these reasons:
- **Nothing consumes it over HTTP yet.** The consumer is the future agent orchestration in the
  same process, which will call `search` and then `assemble_context`.
- **It would duplicate the 3.8.4 API.** A public endpoint would expose the same authorised
  content in a second shape. That means a second surface to secure, rate-limit and keep in step,
  with no new capability.
- **The rendered text is meant for a model.** Returning it to browsers would invite clients to
  build prompts themselves, outside the trust boundary in section 11.

If an endpoint is needed later, it must call Stage 3.8.4 `search` (same authentication,
authorisation and audit) and then `assemble_context`, with `max_tokens` validated against the
settings. It must not create any other path to content.

## 13. Performance

Measured on 2026-12-24 (Windows, CPU, Python 3.15). Inputs were real English paragraphs from this
repository's docs (670 to 2,700 characters each), with the default settings unless noted, run 30
times after one warm-up:

| Input | Median | p95 | Result |
|---|---|---|---|
| 5 results, budget 4000 | 3.4 ms | 3.8 ms | 5 included, 1,715 tokens |
| 10 results, budget 4000 | 8.6 ms | 9.1 ms | 10 included, 3,125 tokens |
| 20 results, budget 4000 (budget binds) | 36.9 ms | 40.6 ms | 14 included (1 truncated), 6 over budget, 3,996 tokens |
| 20 results, budget 16000 | 23.9 ms | 24.9 ms | 20 included, 6,003 tokens |
| 20 results, 10 of them duplicates | 9.4 ms | 9.7 ms | 10 included, 10 removed |
| 20 results, `estimate` counter | 4.1 ms | 4.5 ms | 10 included, 3,980 estimated tokens |

Notes:
- The first call in a process also loads the bundled vocabulary (about 110 ms, once).
- **The cost comes from re-counting.** Each candidate is counted against the whole text so far,
  which is exact but quadratic. Inputs are bounded (`CONTEXT_MAX_INPUT_RESULTS`,
  `CONTEXT_MAX_INPUT_CHARS`), so the worst case stays at tens of milliseconds.
- **The estimate fits fewer excerpts** (10 against 14) in the same budget, because it
  over-counts as designed.
- **Deduplication is cheap:** at most 20×19/2 set comparisons.
- **No database query, network call or model call happens** in this stage.

## 14. Configuration

| Setting | Default | Meaning |
|---|---|---|
| `CONTEXT_MAX_TOKENS` | 4000 | Budget of one context (256 to 1,000,000). |
| `CONTEXT_WINDOW_TOKENS` | unset | The downstream model's input window, when known. |
| `CONTEXT_RESERVED_TOKENS` | 2000 | Kept free in the window for instructions, the user's message and the answer. |
| `CONTEXT_TOKENIZER` | `tiktoken/cl100k_base` | `tiktoken/cl100k_base`, `huggingface/<repo>[@<revision>]` or `estimate`. |
| `CONTEXT_TOKENIZER_FALLBACK` | true | Estimate when the tokenizer is unavailable, instead of `tokenizer_unavailable`. |
| `CONTEXT_ESTIMATE_CHARS_PER_TOKEN` | 3.0 | ASCII characters per estimated token (1 to 6). |
| `CONTEXT_DEDUP_SHINGLE_WORDS` | 5 | Words per shingle (2 to 12). |
| `CONTEXT_DEDUP_JACCARD` | 0.8 | Near-duplicate Jaccard threshold (0.5 to 1). |
| `CONTEXT_DEDUP_CONTAINMENT` | 0.9 | Near-duplicate containment threshold (0.5 to 1). |
| `CONTEXT_TRUNCATION` | true | Cut an excerpt that doesn't fit, instead of leaving it out. |
| `CONTEXT_MIN_TRUNCATED_TOKENS` | 64 | Smallest cut worth including. |
| `CONTEXT_MAX_INPUT_RESULTS` | 20 | Results accepted per call (at least `RETRIEVAL_MAX_LIMIT`). |
| `CONTEXT_MAX_INPUT_CHARS` | 50,000 | Characters accepted per excerpt. |

## 15. Errors

| Error | When | Notes |
|---|---|---|
| `InvalidRetrievalResultError` (`context_invalid_retrieval_result`, 500) | The input is not a well-formed `SearchResult`. | Details name the field only. |
| `ContextAssemblyError` (`context_assembly_failed`, 500) | The output failed its own validation. | Fails closed. Logs the failed check name, never content. |
| `ValueError` | `max_tokens` is not a positive integer. | A caller bug. |

Runtime conditions (empty input, nothing fits, tokenizer unavailable) are never exceptions.
They are statuses (section 10).

## 16. Tests

```powershell
pytest tests/unit/test_context_assembly.py                          # 78 tests, no services needed
pytest tests/integration/test_context_assembly_retrieval.py         # 5 tests, local Docker PostgreSQL
$env:REQUIRE_SERVICES="1"; pytest                                   # everything, services required
```

The unit tests cover:
- **Construction:** valid, empty and single input, missing metadata, and 22 malformed inputs.
- **Bounds and cleaning:** input bounds, control characters and empty content.
- **Deduplication:** every duplicate rule, overlapping neighbours, a one-number difference kept,
  cross-source attribution, determinism and thresholds.
- **Ranking and provenance:** exact scores, ties, rank gaps, per-segment provenance, provenance
  after truncation, and the validator rejecting tampered output.
- **Budget:** limits, window and reserve, competition for budget, filling, overhead, truncation
  at sentence and word boundaries, the minimum cut, and disabled truncation.
- **Tokenizer:** an unavailable tokenizer with and without fallback, a counting failure, and
  that the estimate over-counts English.
- **Security:** injection text stays inside the markers and untrusted, a forged end marker,
  metadata line breaks, no access to sessions or tools, and no content in logs.

The integration tests run the real Stage 3.8.4 `search`:
- authorised results arrive with PostgreSQL provenance;
- an unknown chunk never appears;
- an empty search gives `no_results`;
- a refused search raises before assembly;
- tampered results are rejected.

No test downloads a model; counts use the bundled vocabulary.

## 17. Known limitations

- **The token budget is exact only for the configured tokenizer.** The default, cl100k_base, may
  differ from the final model's tokenizer by a few percent. Configure the real tokenizer (or a
  generous reserve) once the model is chosen.
- **Near-duplicate detection is lexical.** Paraphrases with different wording are kept, and a
  removed near-duplicate never contributes new words, by design.
- **Packing is greedy.** It is not an optimal knapsack, and a lower-ranked excerpt can be
  included while a larger higher-ranked one is left out (always reported in `excluded`).
- **Truncation keeps the start of an excerpt only.** The rest is dropped, not summarised.
- **The prompt-injection boundary depends on the orchestration layer** (section 11). This stage
  can only label and separate.
- **The rendered format is plain text.** The structured segments are there for orchestration
  that prefers its own format; any other format must be counted again against the model's
  budget.
