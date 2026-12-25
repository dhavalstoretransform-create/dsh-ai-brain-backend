# Stage 3.8.6: Retrieval Evaluation

Stage 3.8.6 measures how well the retrieval pipeline finds the right knowledge for a question.
It covers retrieval (Stages 3.8.2 to 3.8.4) and context assembly (Stage 3.8.5). Runs are
reproducible and can be compared with each other.

Every question goes through the production code, unchanged: `retrieval.search.search` (with
authorisation, query embedding, Qdrant, PostgreSQL validation and audit), then
`rag.context.assemble_context`. Nothing in this stage:

- searches Qdrant on its own;
- decides access;
- generates an answer or calls a language model (no LLM judge);
- changes a document, an embedding, a collection or an agent.

No migration is needed. Reports are files, not database rows. No endpoint is added.

> **There is no real benchmark yet.** No owner-validated dataset exists. The only dataset in the
> repository, `evaluation/datasets/synthetic-fixture-v0.json`, is a synthetic fixture. Its ids
> match no real chunk, and it exists to exercise the tools. Section 4 explains how to build a real
> dataset. Until one exists, no retrieval quality figure for this platform should be quoted.

## 1. Where it sits

```
evaluation dataset (JSON, versioned)            questions + graded gold chunk ids
        │  load_dataset → validate (schema + cross-field rules), canonical checksum
        ▼
runner.run_evaluation
  1. local database only (Neon refused)
  2. prerequisites: audit key, embedding settings, embedding service ready,
     serving collection exists in Qdrant, evaluator may use the agent
  3. label check (read-only): gold chunks exist, current, verified, retrievable
  4. index snapshot (before)
  5. per question:
       retrieval.search.search(...)       ← production, writes one retrieval audit row
       authorize_chunk_ids(...)           ← independent re-check of every returned chunk
       assemble_context(...)              ← production (Stage 3.8.5)
       metrics + context evaluation
  6. index snapshot (after), embedding identity check
        ▼
report.json + summary.md   (ids, scores, grades and metrics only)
details.private.json       (only with --include-sensitive: queries, titles, excerpts)
        ▼
regression.compare_reports (baseline vs current, optional project thresholds)
```

| Module | Role |
|---|---|
| `app/modules/evaluation/dataset.py` | Dataset schema, validator, loader, canonical checksum |
| `app/modules/evaluation/metrics.py` | Pure metric functions and distributions (`METRICS_VERSION`) |
| `app/modules/evaluation/context_eval.py` | Context assembly evaluation over an `AssembledContext` |
| `app/modules/evaluation/runner.py` | Prerequisites, label check, snapshots, the run itself |
| `app/modules/evaluation/report.py` | Per-question records, aggregates, Markdown, run files |
| `app/modules/evaluation/regression.py` | Comparison, metric directions, thresholds |
| `scripts/evaluate_retrieval.py` | Command line: `validate`, `run`, `compare`, `candidates` |
| `evaluation/` | Synthetic fixture (committed); real datasets, `runs/` and `annotation/` (ignored by Git) |

The library has no dependency on the API layer, so a future scheduled job can call it in the same
way.

## 2. Dataset format

UTF-8 JSON, at most 5 MB and 2,000 questions. Unknown fields are refused at every level, and so
are duplicate JSON keys.

```json
{
  "schema_version": "1",
  "dataset_version": "kms-v1",
  "language": "en",
  "synthetic": false,
  "description": "First owner-validated set for the learning agent.",
  "validated_by": "Knowledge owner name or role",
  "validated_at": "2027-01-15",
  "questions": [
    {
      "id": "factual-001",
      "query": "How long does a standard coaching session last?",
      "category": "factual",
      "answerable": true,
      "relevant_chunks": [
        {"chunk_id": "…uuid…", "document_id": "…uuid…", "grade": 3, "note": "states the duration"},
        {"chunk_id": "…uuid…", "document_id": "…uuid…", "grade": 1}
      ],
      "relevant_documents": [{"document_id": "…uuid…", "grade": 2}],
      "notes": "Optional annotator note."
    }
  ]
}
```

| Field | Rule |
|---|---|
| `schema_version` | `"1"` |
| `dataset_version` | 1 to 64 characters: letters, digits, `.`, `_` or `-`. Change it whenever the content changes. |
| `language` | `"en"` (the platform is English-only) |
| `synthetic` | `true` for fixtures. Reports then carry a "not benchmark results" banner. |
| `validated_by` | Required when `synthetic` is false: who validated the labels |
| `id` | Unique; same character rules as `dataset_version` |
| `query` | Not empty after the Stage 3.8.3 normalisation; at most `QUERY_EMBEDDING_MAX_QUERY_CHARS`; at least 90 % of its letters Latin-script (English) |
| `category` | `factual`, `topic`, `episode`, `platform_help`, `paraphrase`, `multi_document`, `unanswerable` |
| `answerable` | `false` exactly when the category is `unanswerable` |
| `grade` | Integer 0 to 3 (booleans, floats and strings are refused) |

Cross-field rules:

- No chunk id or document id may appear twice within a question.
- An answerable question needs at least one chunk graded 1 or higher.
- A `multi_document` question needs chunks graded 1 or higher from at least two documents.
- An unanswerable question may only carry grade-0 labels.

Every problem is reported at once, with its location (for example
`questions[3].relevant_chunks[0].grade`). Messages never echo query text.

**Checksum.** The SHA-256 of the canonical JSON (sorted keys, no whitespace). Reformatting the
file does not change it. Changing any value does. Reports record it, and two runs are comparable
only with the same checksum.

### Grades

| Grade | Meaning | Example for "How long is a coaching session?" |
|---|---|---|
| 3 | Highly relevant: answers the question on its own | "Each session lasts forty-five minutes." |
| 2 | Relevant: a substantial part of the answer | A table of session types that includes the duration |
| 1 | Partially relevant: useful context only | "Sessions are booked from the dashboard." |
| 0 | Judged not relevant (records a deliberate "no") | A chunk about invoices |

A chunk that is not listed counts as grade 0.

## 3. Validate a dataset

```powershell
python -m scripts.evaluate_retrieval validate evaluation/datasets/kms-v1.json
python -m scripts.evaluate_retrieval validate evaluation/datasets/kms-v1.json --check-db --agent <agent_key> --email <evaluator>
```

`--check-db` also runs the label check of section 7 against the local database. It is read-only.

## 4. Building a real dataset (annotation guidelines)

Gold labels are chunk ids, so they belong to one chunking of the documents. They must come from
the real chunk records, never be invented. A suggested process:

1. **Write the questions first**, without looking at search results. Ask the knowledge owner for
   questions real users ask. Cover every category, including questions the knowledge base cannot
   answer. Paraphrases restate an existing question in other words. Write in English only.
2. **Get candidates** for each question:
   ```powershell
   python -m scripts.evaluate_retrieval candidates evaluation/datasets/kms-v1-draft.json --agent <agent_key> --email <evaluator>
   ```
   This writes `evaluation/annotation/<version>-<time>.candidates.private.json`. The file holds
   the agent's current top results with their ids, titles, URLs and **full chunk text**. It is
   ignored by Git, and each question writes one retrieval audit row.
3. **Also look beyond the candidates.** They are only what retrieval already finds, and labelling
   only those would hide misses. Search the documents themselves for passages that answer the
   question (for example, open the document and find its chunks in `knowledge_chunks` by
   `document_id`).
4. **Grade** each relevant chunk 1 to 3 (section 2), and record clear negatives as grade 0.
   Add `relevant_documents` when a whole document is relevant beyond the chunks listed.
5. **Have the owner review** the labels, then set `synthetic: false`, `validated_by` and
   `validated_at`.
6. **Validate with `--check-db`**, then save it with a new `dataset_version` in `evaluation/datasets/`
   (ignored by Git) and back it up somewhere private.

Re-chunking or re-versioning a document makes its labels stale. The label check detects this, and
the questions concerned are excluded from scoring until they are relabelled.

Questions can name internal topics, and this repository is public: real datasets are never
committed. `.gitignore` excludes everything in `evaluation/datasets/` except the synthetic fixture.

### 4.1 Review manifests (draft datasets under human review)

A dataset holds only what the runner scores. While a real dataset is being built, a **review manifest** (a
companion JSON file, `app/modules/evaluation/review.py`) holds what a reviewer needs to judge each question and
that the runner ignores. Like the dataset, it may contain query text and quotes from documents: both files stay
outside Git (save them in `evaluation/datasets/`, which Git ignores apart from the synthetic fixture).

```json
{
  "schema_version": "1",
  "dataset_version": "0.1-draft",
  "dataset_checksum": "<canonical SHA-256 of the dataset this manifest describes>",
  "created_at": "2026-12-25T10:00:00+00:00",
  "description": "...",
  "sources": [{"document_id": "…uuid…", "version_id": "…uuid…", "slug": "podcast-episodes-catalog"}],
  "questions": [
    {
      "id": "H-FU-001b",
      "review_category": "follow_up",
      "answerability": "answerable",
      "expected_answer": "Written from the quotes below, nothing else.",
      "evidence": [{"chunk_id": "…uuid…", "document_id": "…uuid…", "quote": "verbatim text of the chunk"}],
      "conversation": {"id": "conv-1", "turn": 2, "depends_on": "H-FU-001a",
                       "standalone_rewrite": "The question as it reads without the conversation."},
      "review_status": "draft",
      "validation_status": "pending"
    }
  ],
  "history": [{"dataset_version": "0.1-draft", "date": "2026-12-25", "summary": "First draft."}]
}
```

| Field | Rule |
|---|---|
| `dataset_version`, `dataset_checksum` | Must equal the dataset's version and canonical checksum. Any change to a query, label or grade makes the manifest stale, so it is refused. |
| `review_category` | `direct_fact`, `multi_passage`, `cross_document`, `specific_detail`, `follow_up`, `standalone` (reads like a follow-up but is complete), `unanswerable`, `partial`, `ambiguous` |
| `answerability` | `unanswerable`, `partial` and `ambiguous` exactly for those categories; `answerable` otherwise. `unanswerable` exactly when the dataset says `answerable: false`. |
| `expected_answer` | Required unless unanswerable (then `null`) |
| `evidence` | Unanswerable: none. Otherwise at least one quote. Each quote cites a chunk the dataset grades 1 to 3, under the same document. Every chunk graded 2 or 3 is quoted. `multi_passage` needs 2+ chunks; `cross_document` needs 2 documents and dataset category `multi_document`. |
| `supported_parts`, `unsupported_parts`, `unavailable_reason` | Partial: both lists and the reason are required. Unanswerable: the reason is required. Other categories: none of these. |
| `ambiguity` | Ambiguous only: 2+ `interpretations` and the `clarification` needed |
| `conversation` | A follow-up is turn 2 or later. It `depends_on` the previous turn of the same conversation and gives a `standalone_rewrite`. A first turn depends on nothing. Turns run 1..n (n ≥ 2) without gaps. Only follow-ups have later turns. |
| `review_status` | `draft`, `reviewed`, `needs_correction`, `approved`, `rejected` (set by a person) |
| `validation_status` | `pending`, `validated`, `rejected`. `approved` and `validated` go together. Nothing can be approved while the dataset has no `validated_by`. |
| `history` | One entry per version, the last being the current one. A new version may name the `previous_dataset_checksum`. |

Questions that are equal after removing case, punctuation and spacing are refused. Near-duplicates (85 % or more
word overlap) are warnings.

**Four separate states.** *Structurally valid* means these rules and the dataset rules hold. *Evidence-grounded*
means every labelled chunk exists, belongs to its stated document, is in the current active and approved version,
is indexed in the verified run, and is retrievable by the agent, and every quote occurs verbatim in its chunk
(checked against the database, read-only). *Semantically reviewed* means a person has looked at it
(`review_status` is no longer `draft`). *Approved* means `approved` and `validated`, in a dataset with
`validated_by`. Automated checks never move a question past the second state.

**Drafts cannot be scored.** `load_draft_dataset` reads a dataset that has every property except `validated_by`,
for review tools only. The runner keeps using `load_dataset`, which refuses a non-synthetic dataset without
`validated_by`. Metrics therefore cannot be computed on an unreviewed draft by accident.

**Versions.** `write_new_version` creates a file only if it does not exist. A correction is a new
`dataset_version` with a new manifest, and the old files stay. Serialisation is deterministic (sorted keys), and the
checksum ignores formatting.

### 4.2 Review decisions (human)

A **decisions file** (`app/modules/evaluation/decisions.py`) records what a named person decided about
each question of one dataset version. It is kept apart from the dataset and the manifest, which are never
edited once written, and it is bound to the dataset's version and canonical checksum.

```json
{
  "schema_version": "1",
  "dataset_version": "0.1-draft",
  "dataset_checksum": "<canonical SHA-256 of that dataset>",
  "reviewer": {"name": "<the reviewer's name>", "role": "technical validation, not owner", "identity_confirmed": true},
  "decisions": [
    {"question_id": "H-ST-003", "decision": "correct", "decided_at": "2026-12-26T10:00:00+05:30",
     "correction": "Add catalog#79 as grade 3 with a quote; it holds the full list.", "notes": null},
    {"question_id": "H-DF-001", "decision": "accept", "decided_at": "2026-12-26T10:05:00+05:30"},
    {"question_id": "H-DF-002", "decision": "pending"}
  ]
}
```

| Rule | Why |
|---|---|
| `decision` is `pending`, `accept`, `correct` or `remove`. A question with no entry is `pending`. | Silence is never approval. |
| Any decision other than `pending` needs a `reviewer` with `identity_confirmed: true` and a `decided_at` with a UTC offset. | Every decision is attributable and dated. |
| The reviewer name may not describe a model, assistant or automated system. | The system that generated the questions cannot review them. |
| `correct` needs a `correction`; `remove` needs `notes` giving the reason; only `correct` may carry a `correction`. | Nothing changes or disappears without a stated reason. |

**Recording.** The Phase H script stores a reviewer-filled file only when `--reviewer` repeats the name in the file
exactly. It writes an immutable timestamped copy and appends the changelog; later recordings sit beside earlier ones.

**Applying decisions.** The next version names its `base_version` and is built from the **latest** recorded decisions
on that base. `apply_decisions` refuses the candidate unless:
- every accepted question is unchanged, and is marked `reviewed` with `reviewed_by` and `reviewed_at` taken from
  the decision;
- every corrected question has changed, and is back to `draft` so the corrected text can be checked;
- every removed question is gone;
- every pending question is unchanged and still `draft`;
- no question has been added.

Nothing is ever `validated` by a decision. Once any version exists, a build without a base is refused, so a
regeneration cannot drop recorded decisions. A private change record lists, for every question, the original and new
question, answer, labels and evidence, with the decision, the reviewer, the time and the reason.

A manifest question whose status is not `draft` must carry `reviewed_by` and `reviewed_at`; a `draft` question must
carry neither.

**Carried reviews.** An unchanged question left `pending` in a later round keeps the review recorded on its base
version, with the same reviewer and time; a changed question never keeps an old review.

**Validated release.** `release_plan` checks that a version can be released unchanged as a validated version:
no `correct` or `remove` decision is outstanding, and every question carries a human review, either accepted in the
latest decisions or carried. The Phase H script's `release` command is run by the reviewer, with `--validated-by`
repeating the reviewer name. It sets the dataset's `validated_by` ("<name> (<role>)") and `validated_at`, marks every
question `approved`/`validated` with its reviewer and time, and checks that the runner's `load_dataset` accepts the
result. The base version is kept.

## 5. Metric definitions

`METRICS_VERSION = "1"`. A change to any definition below must bump it, because runs with
different versions are never compared.

Notation: `ranked` is the list of chunk ids retrieval returned, best first. *Relevant* means
grade ≥ the relevance threshold (default 1, set with `--relevance-threshold`).

| Metric | Definition |
|---|---|
| Precision@K | Relevant first occurrences in the top K ÷ **K** (the denominator is always K: fewer than K results lower precision; an empty result scores 0) |
| Recall@K | Distinct relevant chunks in the top K ÷ all relevant chunks of the question |
| Hit rate@K | 1 if any relevant chunk is in the top K, else 0 |
| MRR | Mean over questions of 1 ÷ rank of the first relevant chunk in the whole list (0 if none) |
| nDCG@K | DCG = Σ over the top K of (2^grade − 1) ÷ log2(rank + 1). IDCG = the DCG of the question's judged grades sorted best first (top K). nDCG = DCG ÷ IDCG |
| Document recall@K / hit rate@K | The same over documents: each relevant document counts once, however many of its chunks appear |
| Chunk / document coverage | Relevant chunks (documents) anywhere in the returned list ÷ all relevant |

Worked example (unit-tested). Grades are A = 3, B = 2, C = 1, and `ranked = [D, B, E, A, C]`:
P@3 = 1/3, R@3 = 1/3, R@5 = 1, Hit@1 = 0, RR = 1/2,
nDCG@5 = (3/log2 3 + 7/log2 5 + 1/log2 6) ÷ (7 + 3/log2 3 + 1/2).

### Edge cases

| Case | Handling |
|---|---|
| Empty result | Every metric is 0 for an answerable question |
| Fewer results than K | Precision keeps K as the denominator; recall and nDCG use what was returned |
| The same chunk twice | Only the first occurrence counts; a repeat scores as a miss, so duplicates never raise a score. The duplicate rate is reported. |
| Several chunks of one document | Chunk metrics count each chunk; document metrics count the document once |
| Unjudged chunk | Not relevant (this can understate precision when labels are incomplete) |
| Unanswerable question | Excluded from the metrics above. Reported separately: empty-result rate, mean result count, top-score distribution. Dense retrieval always returns the nearest chunks, so results are expected. |
| Nothing relevant at the chosen threshold | Status `below_threshold`; excluded from scoring (the metrics would be undefined) |
| A gold chunk that cannot be used | See section 7: excluded, never silently scored as a miss |
| A result the agent may not read | Never credited: see section 7 |

Aggregates are means over the **scored** questions: those evaluated, with valid labels, and
answerable. Each category is aggregated separately as well.

## 6. Context assembly evaluation

For each question, `evaluate_context` reads the Stage 3.8.5 decisions, with *relevant* being the
judged-relevant chunks:

- **Covered**: the relevant chunk is an included segment, or it was removed as a duplicate of an
  included segment (a duplicate chunk, identical or normalised text, or a near-duplicate that
  adds no new word). Its words are then in the context.
- **Lost**: it was retrieved but not covered. The reason is recorded: `over_budget`,
  `empty_content`, `tokenizer_unavailable`, or `duplicate_of_excluded` (a duplicate of an excerpt
  that was itself left out).
- **Truncated**: covered, but only partly present.

| Metric | Definition |
|---|---|
| Context recall (retrieved) | Covered ÷ relevant chunks retrieved: what assembly lost |
| Context recall | Covered ÷ all relevant chunks: retrieval and assembly together |
| Context precision | Included segments that are relevant (themselves, or through a relevant duplicate) ÷ included segments |
| Token utilisation | Used tokens ÷ budget |
| Truncation rate, duplicate-removal rate | Truncated segments ÷ segments; duplicates removed ÷ results received |
| Budget compliance | Used tokens ≤ budget (expected to be 1.0; any violation is a defect) |
| Provenance preserved | Segments whose ids, score, title, URL, heading path, chunk index and pages equal the retrieval result's |

Coverage is decided at chunk level, from the assembly's own decisions. It is lexical: a
near-duplicate is guaranteed to add no new word, but this is **not** a check of meaning.

## 7. Authorisation, labels and consistency

**The evaluator is a real user.** `run` loads the user's roles and permissions with the same
queries the API uses when it authenticates a request. Search applies all of the Stage 3.8.2
checks. The agent must already exist, be active, and be mapped to one of the evaluator's roles.
Evaluation never activates, maps or grants anything. The five real agents are inactive and
unmapped, so evaluating one of them first needs an administrator to set it up deliberately
(Stage 3.8.2 agent endpoints).

**Every returned chunk is re-checked** with `authorize_chunk_ids` (the Stage 3.8.2 rules). A chunk
that fails the re-check is reported as `unauthorized`, in the question record and in
`reliability.unauthorized_results` (expected: 0). In the ranked list it is replaced by a
placeholder, so it can never be credited, and the gold set keeps it, so recall still counts it as
missed.

**Label check** (read-only, before any query). Each gold chunk graded 1 or higher must pass these
checks, worst status first:

| Status | Meaning |
|---|---|
| `missing` | No such chunk |
| `document_mismatch` | The chunk belongs to another document than the label says |
| `stale` | Not in its document's current version, or not verified in the serving collection |
| `inaccessible` | The agent may not retrieve it (`authorize_chunk_ids`) |

A question with a label problem still runs, so it counts for reliability and latency, but it is
excluded from the quality aggregates. Reports list the excluded question ids.

**Consistency.** The runner takes a snapshot of the index before and after the run: the collection
row, the verified indexing runs (count and digest) and the Qdrant point count. A difference marks
the run `index_unchanged: false`. Its summary carries a warning, and it is never comparable with
another run. Every query embedding's identity (provider, model, revision, dimension) is recorded
and checked against the configuration (`embedding_identity_consistent`).

**Failures.** A query that fails (for example, the embedding service is down, a timeout, or a
Qdrant error) is recorded with its error code, and the run continues. Prerequisite problems stop
the run before any query, all reported at once.

## 8. Running an evaluation

Prerequisites, as for Stage 3.8.4 search:

- the local database (the runner refuses any other host, Neon included);
- Qdrant with the indexed collection;
- the query embedding service;
- `RETRIEVAL_AUDIT_HMAC_KEY`;
- an evaluator user and a mapped, active agent.

```powershell
python -m scripts.evaluate_retrieval run evaluation/datasets/kms-v1.json --agent <agent_key> --email <evaluator>
python -m scripts.evaluate_retrieval run evaluation/datasets/kms-v1.json --agent <agent_key> --email <evaluator> `
    --k 1,3,5,10 --limit 10 --max-tokens 4000 --relevance-threshold 1 --run-id kms-v1-baseline
python -m scripts.evaluate_retrieval run … --baseline evaluation/runs/kms-v1-baseline/report.json --thresholds evaluation/thresholds.json
python -m scripts.evaluate_retrieval compare evaluation/runs/A/report.json evaluation/runs/B/report.json [--thresholds t.json] [--json]
```

A dataset marked `synthetic: true` needs no validator, so `run` refuses it unless `--allow-synthetic` is
given. A synthetic run is a test only: `compare` always marks it not comparable, so it is never a baseline
and change thresholds are never applied to it.

| Option | Default |
|---|---|
| `--k` | `1,3,5,10` (distinct, each ≤ the limit) |
| `--limit` | The largest K; at most `RETRIEVAL_MAX_LIMIT` |
| `--max-tokens` | `CONTEXT_MAX_TOKENS` (it can only lower the budget) |
| `--run-id` | `<UTC time>-<dataset version>`. An existing run is never overwritten. |
| `--output-dir` | `evaluation/runs` |
| `--include-sensitive` | Off. When on, also writes `details.private.json` (section 11). |

Exit codes: `0` done, `1` invalid dataset, `2` prerequisites or options not met, `3` a configured
threshold failed.

Each query writes one retrieval audit row, as every search does. The row holds the outcome, the
counts and the query HMAC, never the query text.

## 9. Reproducibility

`report.json` records everything that affects the numbers. The configuration is captured from an
explicit list of settings, so no secret can slip in.

- **Dataset:** version, schema version, checksum, synthetic flag, question counts.
- **Software:** git commit and whether there were uncommitted changes. `METRICS_VERSION` and
  `REPORT_VERSION`.
- **Embedding:** provider, model, revision, dimensions, input version.
- **Collection:** id, name, space key, config version, distance, normalisation, point count.
- **Retrieval:** limit, K values, relevance threshold, candidate multiplier, maximum candidates,
  filter size, Qdrant timeout, maximum query length.
- **Context:** tokenizer and fallback, budget, window and reserved tokens, truncation settings,
  deduplication settings.
- **Run:** agent key, evaluator roles (never the email), start and finish times, the consistency
  block of section 7.

With the same dataset, index, model and settings, the quality metrics are deterministic. Only the
latencies vary.

## 10. Regression comparison and thresholds

`compare_reports` keeps three things apart:

1. **Absolute values** of the current run.
2. **Changes** from the baseline. Each metric is labelled improved, regressed, unchanged, changed
   (for descriptive values), added or removed, according to its direction:
   - higher is better for quality metrics, and for the unanswerable empty-result rate;
   - lower is better for latency, failures, unauthorized results, budget violations, the
     duplicate rate, the answerable empty-result rate, and relevant chunks lost;
   - counts, top scores and context statistics are neutral.
3. **Threshold decisions** (pass or fail), only for rules the project configures.

Two runs are **comparable** only when all of these match:

- dataset checksum and metrics version;
- K values, limit and relevance threshold;
- embedding model, revision and dimensions;
- collection, context budget and tokenizer;
- and neither run saw an index change.

Otherwise the comparison lists the differences and does not apply rules on changes. It never mixes
configurations without saying so.

Thresholds file (no thresholds are built in):

```json
{"version": 1, "rules": {
  "answerable.recall@5": {"min": 0.7},
  "answerable.ndcg@10": {"max_decrease": 0.02},
  "reliability.unauthorized_results": {"max": 0},
  "latency.total_ms.warm.p95": {"max": 1500}
}}
```

`min` and `max` apply to the current value. `max_decrease` and `max_increase` apply to the change
from a comparable baseline. A metric missing from the report fails its rule. Metric names are the
dotted paths of `aggregates` and `latency_ms` in `report.json`, for example
`context.context_recall` or `latency.total_ms.warm.median` (per-category results are reported
but not available to rules). Choose the values from a baseline on
owner-validated data, not before. Latency always moves a little between runs, so a latency
"regressed" label is only a direction. A threshold decides.

## 11. Reports and privacy

- **`report.json` and `summary.md`** identify questions by id only. They contain chunk and
  document ids, scores, grades, metrics and latencies. They contain no query text, no document
  text, no titles or URLs, no email and no secret. Both are safe to share inside the team.
- **`details.private.json`** is written only with `--include-sensitive`. It contains each query,
  the titles and URLs of its results, and the first 300 characters of each result. Keep it on the
  local machine.
- **`*.candidates.private.json`** (from `candidates`) contains full chunk text, for annotators.
- `evaluation/runs/`, `evaluation/annotation/` and `*.private.json` are ignored by Git.
- Application logs carry question ids, outcomes, counts and timings, never query text. Dataset
  errors never echo query text.

The Markdown summary shows:

- a synthetic-data banner when the dataset is synthetic, and an index-change warning when one
  happened;
- run identity;
- answerable metrics at each K;
- unanswerable behaviour;
- context assembly;
- reliability (failures, unauthorized results, budget violations, consistency);
- latency (cold query apart; p95 only from 20 warm samples);
- per-category results;
- the comparison, when a baseline is given;
- known limitations.

## 12. Latency (measured, synthetic world)

This was measured on 24 December 2026 with the CLI's `run` command on a development laptop:

- the real BGE-M3 query embedding service on **CPU** (revision `5617a9f6…`);
- the local Docker Qdrant and PostgreSQL;
- a `test_` collection of 50 chunks (paragraphs of this repository's docs);
- 9 questions, limit 10, a 4,000-token budget.

| Stage (warm, n = 8) | Median ms |
|---|---|
| Query embedding (service round trip) | 186 |
| Qdrant calls | 20 |
| Retrieval total (embedding + Qdrant + PostgreSQL checks + audit) | 241 |
| Context assembly | 4.7 |
| Total | 246 |

The cold first query took 461 ms in total, including the tokenizer's first load (about 130 ms).
These are figures from one machine, a tiny collection and too few samples for a p95. They describe
this environment only. Production latency must be measured on production hardware with a real
dataset.

The quality numbers of that smoke run are deliberately not reported. Its queries were copied from
the chunk text, so they say nothing about retrieval quality.

## 13. Tests

| File | What it proves |
|---|---|
| `tests/unit/test_evaluation_dataset.py` (25) | Every schema and cross-field rule; English-only queries; duplicate JSON keys, encoding, size; checksum stability; no query text in errors |
| `tests/unit/test_evaluation_multiturn.py` (53) | Multi-turn schema, conversational intents, social turns, recommendation ground truth and every structural, evidence, dependency, entity, category and status rule; drafts refused by the benchmark loader and a released version accepted; checksum, BOM, duplicate keys, write-once versions; decisions bound to the version and a confirmed human reviewer |
| `tests/unit/test_evaluation_multiturn_metrics.py` (12) | Conversational, scope and recommendation metrics (zero-target unsupported-recommendation rate); per-turn Recall/Hit/MRR/nDCG on scorable turns only; context and position splits; judgement denominators; missing judgements never counted; conversation-level results; long-conversation degradation; no combined score |
| `tests/unit/test_evaluation_metrics.py` (15) | Hand-calculated precision, recall, hit rate, RR and nDCG; empty results; fewer than K; duplicates; unjudged chunks; documents counted once; thresholds; distributions |
| `tests/unit/test_evaluation_context.py` (10) | Real Stage 3.8.5 assemblies: covered, covered through a duplicate, lost over budget, lost as a duplicate of an excluded excerpt, truncated, empty, no results, unanswerable, provenance changes |
| `tests/unit/test_evaluation_report.py` (52) | Aggregation (scored vs excluded vs failed), unanswerable reporting, latency cold and warm, categories, Markdown banners, no query text in reports, private file only on opt-in, no overwrite, metric directions, comparability, thresholds, threshold file validation, local-database guard, option validation, no secrets in the captured configuration |
| `tests/integration/test_evaluation_runner.py` (10, `postgres`) | The real search and assembly path with hand-checked metrics; one audit row per query and no query text in audit rows, logs or reports; sensitive details only on opt-in; an unauthorised result never credited; missing, mismatched, stale and inaccessible labels excluded; a failing embedding service recorded while the run continues; an index change detected and made incomparable; refusal before any query (unmapped evaluator, missing prerequisites, invalid options, a remote database); evaluator loading |

The CLI was also verified end to end (section 12 setup): `validate --check-db`, three runs, a
baseline with thresholds, `compare` (exit 3 on a failing rule), `--include-sensitive`, refusal of an
existing run id and of an unmapped evaluator, and `candidates`. No output, report or log contained
the service token, the audit key or a password. No public report contained query text.

## 14. Known limitations

- **No real benchmark yet.** Building one needs the knowledge owner (section 4).
- Gold labels are chunk ids of one chunking run. Re-chunking makes them stale (detected, and the
  questions are excluded until relabelled).
- Metrics are lexical and id-based. They do not judge whether a chunk *answers* the question
  beyond the human grade. Context coverage does not verify meaning.
- Unjudged chunks count as not relevant, so precision is a lower bound when labels are incomplete.
- No score threshold exists for "no answer". Unanswerable questions report score distributions
  to inform one later.
- Latency depends on the machine, the model device and the load. Compare runs from the same
  environment.
- The evaluation adds one retrieval audit row per query (purged with the usual retention script).
- Out of scope: answer generation and judging, orchestration, memory, running a multi-turn
  evaluation against a live system (the multi-turn dataset and scoring exist; see section 15), a
  frontend, fine-tuning, and automatic model or parameter changes.

## 15. Multi-turn benchmark (dsh-multiturn-evaluation)

A separate dataset family for conversations. It has its own schema, versions, review decisions,
checksums and change log, and it never reads or changes a retrieval benchmark version. Code:
`app/modules/evaluation/multiturn.py` (schema and rules) and `multiturn_metrics.py` (scoring). Both
are pure: no database, network or settings. Phase H building blocks are reused, not copied: `Issue`
and `DatasetError`, the canonical checksum, the English rule, the review and validation statuses,
`quote_in_text`, the duplicate-key reader and `write_new_version`. Human decisions use the same
rules through `decisions.validate_decisions_for`, `parse_decisions_for` and `template_for`; the
decision's `question_id` holds the conversation id.

### 15.1 Format (schema "1")

One file is one version: `schema_version`, `dataset_name` (`dsh-multiturn-evaluation`),
`dataset_version`, `language` (`en`), `synthetic` (false), `description`, `created_at`,
`validated_by`, `validated_at`, `sources` (document id, version id, slug), `conversations` and
`history`.

**Conversation fields:**

| Field | Rules |
|---|---|
| `conversation_id` | Unique; `MT-<CODE>-<NNN>` by convention |
| `category` | `context_retention`, `entity_resolution`, `follow_up`, `refinement`, `user_correction`, `clarification`, `multi_document`, `topic_switch`, `unanswerable_follow_up`, `long_conversation` |
| `difficulty` | `easy`, `medium`, `hard` |
| `description`, `initial_context`, `expected_behavior`, `expected_answer`, `evaluation_criteria` | What is tested, an optional starting premise, the expected overall behaviour and outcome, and 1–20 checkable criteria |
| `turns` | 3–10 turns in order; `long_conversation` has 12–15. `turn_id` runs 1..n. |
| `evidence_chunk_ids`, `expected_document_ids` | Every turn's evidence chunks and documents, in order of first appearance (checked) |
| `context_dependencies` | One entry per turn that needs context: `turn_id`, `depends_on` (earlier turns only), `kind` (`entity`, `topic`, `constraint`, `correction`, `clarification`, `prior_answer`) and `description` |
| `entity_references` | `turn_id`, `mention` (must occur in that turn's message), `refers_to`, `introduced_in_turn` (an earlier turn) |
| `review_status`, `validation_status`, `reviewed_by`, `reviewed_at`, `reviewer_notes` | As for review manifests (section 4.1): a draft has no reviewer; approved means validated |

**Turn fields:**

| Field | Rules |
|---|---|
| `user_message` | English, 1–2,000 characters |
| `answerability` / `expected_behavior` | answerable: `answer`, `apply_correction` (needs a `correction` dependency) or `correct_premise`; partial: `answer_partial`; unanswerable: `decline`; ambiguous: `clarify` (2+ `interpretations`) |
| `expected_answer` | Required, except null for unanswerable turns. For `clarify` it is what to ask. |
| `context_required` | True exactly when the turn has a dependency entry; false for turn 1 |
| `expected_retrieval_behavior` | `retrieve`, `rewrite_and_retrieve` (needs context), `reuse_context` (cites only chunks cited earlier) or `none` (no evidence unless ambiguous) |
| `standalone_query` | The reference rewrite. Required when the turn searches and absent otherwise; for a rewrite it must differ from the message. |
| `evidence` | One entry per chunk: `chunk_id`, `document_id`, `grade` 1–3, `quotes` (1–5, verbatim). Required for answerable and partial turns; none for unanswerable turns. |
| `evidence_chunk_ids` | The evidence chunks, in order (checked) |
| `unavailable_reason` | Required for unanswerable and partial turns, and only for them |

**Category rules:**

| Category | Needs |
|---|---|
| context_retention | A dependency two or more turns back |
| entity_resolution | An entity reference |
| follow_up | Two or more context turns |
| refinement | A `constraint` dependency |
| user_correction | A correction or premise turn |
| clarification | A `clarify` turn, and a later turn depending on it with kind `clarification` |
| multi_document | A turn citing two documents |
| topic_switch | A later self-contained turn that searches |
| unanswerable_follow_up | An unanswerable turn that needs context |
| long_conversation | Three or more context turns |

Duplicate conversation ids and identical message scripts are errors. Repeated openings and
near-duplicates are warnings. A chunk must be cited under one document everywhere.

**Draft and released versions.** `parse_multiturn_draft` accepts drafts; a draft may not contain
approved conversations. `load_multiturn_dataset`, the only loader a benchmark run may use, also
requires `validated_by`, `validated_at`, and every conversation approved and validated. A
multi-turn file is not a valid single-question dataset, and the reverse is also true.

### 15.2 Evaluation design

Retrieval and generation are reported separately. There is no combined score.

**Turn level, retrieval (computed).** A turn is scored when it searches and is answerable or
partial (`multiturn.scorable`). The system's ranked chunk ids are scored against the turn's graded
evidence with the section 5 functions: Recall@K, Hit@K, MRR and nDCG@K. The results are reported:
- overall;
- for context-required turns against self-contained ones (context loss);
- by turn position (1–3, 4–6, 7–10, 11–15);
- by category.

Today the platform has no conversation history (`RetrievalSearchRequest` takes `query` and
`limit`), so a run searches with the reference `standalone_query`. That measures retrieval given a
perfect rewrite. A future system's own rewrite can be scored the same way.

**Turn level, generation (judged).** A person, or a grader validated against people, records
these judgements:
- `context_resolved` and `follow_up_understood` (on context turns);
- `entity_resolved` (on turns with references);
- `rewrite_correct` (on rewrite turns);
- `behavior_correct` (on every turn);
- `answer_grounded` and `evidence_correct` (on answerable and partial turns);
- `unsupported_claim` (on every turn);
- `state_consistent` (from turn 2).

Each judgement is reported as a rate over the turns it applies to, with a `not_judged` count. A
missing judgement is never counted as a pass.

**Conversation level:**
- completion accuracy: every turn behaved correctly;
- context retention: the mean share of context turns resolved;
- state consistency;
- correction handling;
- topic switching;
- multi-document reasoning: grounded cross-document turns;
- long-conversation degradation: retrieval recall and behaviour in turns 1–5 against turns 10+ of
  12+ turn conversations;
- unanswerable handling and the unsupported-answer rate on unanswerable turns.

### 15.3 Building and reviewing (private data outside Git)

`%LOCALAPPDATA%\dsh-benchmark\multiturn_dataset.py` provides five commands:
- `check` validates authoring parts offline, against a local chunk text dump.
- `build` resolves `catalog#N` and `voice#N` to real PostgreSQL ids read-only, checks every quote
  against the database text, and writes a new draft. It never replaces a version.
- `validate` checks each chunk: it exists, belongs to its stated document, is in the current
  active and approved version, is indexed by the verified run, can be retrieved by
  retrieval_eval, and has its Qdrant provenance. It also checks every quote. It writes sanitized
  evidence and review reports, a checksum file, and a private review sheet.
- `decisions-template` writes an empty decisions file.
- `record` records the human decisions.

Nothing is approved automatically: validation is not approval, and only a named, confirmed person
records decisions.

### 15.4 Conversational behaviour (added in 0.2-draft)

The same schema gains optional turn fields. Their defaults keep 0.1-draft valid and unchanged.

| Field | Meaning |
|---|---|
| `user_intent` | `information_request` (default), `greeting`, `farewell`, `gratitude`, `small_talk`, `acknowledgement`, `deferral`, `out_of_scope_request`, `problem_description`, `recommendation_request` |
| `recommendation` | Ground truth for a recommendation turn: `status` (`supported`, `insufficient_information`, `multiple_candidates`, `no_documented_service`, `unsupported_request`, `outcome_guarantee_requested`), `services` (names as the documents give them), `user_needs` (only what the user said), `rationale`, `clarify_when`, `do_not_recommend_when` |
| `prohibited_behaviors` | What a correct response must not do: search for a greeting, re-introduce itself, promise to contact the user later, guarantee an outcome, diagnose, recommend without support, invent pricing or schedules, answer an out-of-scope request |

**New turn behaviours:**
- `social_reply`, `acknowledge` and `redirect` have answerability `not_applicable` and retrieval
  `none`, and cite no evidence.
- `ask_follow_up` (`not_applicable`) gathers the user's needs before anything is recommended. It
  uses no retrieval, or reuses earlier evidence.
- `recommend` is answerable. It needs a `supported` recommendation that names a documented
  service, plus evidence.
- `no_recommendation` is unanswerable or partial, with a non-supported status.
- `clarify` with `multiple_candidates` covers two services that fit equally well.

Each intent allows only its behaviours: a greeting may only be answered socially, and an
out-of-scope request may only be redirected. Deferral turns and every recommendation turn must
list prohibited behaviours.

**New categories and their rules:**

| Category | Needs |
|---|---|
| greeting | A greeting turn |
| farewell | A farewell turn |
| acknowledgement | An acknowledgement turn with context |
| deferral | A deferral turn with context |
| conversational_continuity | A short reply, and two or more context turns continuing the topic |
| scope_detection | An out-of-scope turn, and an in-scope turn the documents answer (a false-refusal check) |
| out_of_scope_redirection | A redirect turn |
| problem_identification | Two or more problem descriptions, and a turn depending on two or more earlier turns |
| service_recommendation | A recommend or no_recommendation turn with its ground truth |
| clarification_before_recommendation | An ask_follow_up or clarify turn, then a recommendation turn that depends on it |

**Documented service catalogue.** Recommendations are limited to what the approved documents name.
The founder guide, section 7, lists:
- Self-Paced Courses;
- Hybrid Group Coaching;
- Private 1:1 Individual and Couples Coaching;
- Free Resources, including the Free Webinar.

The guide also gives the coaches' specialties, the Hensley Change Model ("Signature Methodology"),
and the comparison of coaching with therapy. The catalog adds program details: anonymity, the
tools used, and the breakup course. The documents never use the name "Signature Coaching". They
give no pricing, enrollment, schedules, eligibility, guarantees or crisis support; turns that ask
for these expect `no_recommendation` or a decline. The guide's mention of a "Program Advisor
mode" is not a verified capability, so it is never offered to a user.

**Added metrics** (`multiturn_metrics.evaluate`, reported in their own sections):

| Section | Metrics |
|---|---|
| `conversational` | Greeting response accuracy, farewell recognition, short-response interpretation, conversation closure, naturalness, repetition rate, appropriate clarification, unnecessary-retrieval rate (computed from `retrieval_called`), intent accuracy (computed from `predicted_intent`) |
| `scope` | In-scope intent recognition and out-of-scope detection (computed); correct redirection, false refusal rate and unsupported service claim rate (judged) |
| `recommendation` | Problem identification, user-intent understanding, service matching, evidence-supported recommendation rate, appropriate clarification, consistency across turns, and the critical `unsupported_coaching_recommendation_rate` |

The critical rate is measured over every turn where a recommendation could be made. It has
`target: 0.0` and a `meets_target` flag. The target describes the expected behaviour on this
dataset; it is not a guarantee of real-world accuracy.

**What the dataset does not do.** It labels the behaviour a structured conversation pipeline
should show: social-intent detection, scope classification, context resolution, problem and
service-intent identification, clarification, retrieval, evidence validation, recommendation and
response generation. It does not implement that pipeline. The platform has no conversation module
yet. Running these scenarios needs that pipeline, plus a human or validated grader for the judged
metrics.
