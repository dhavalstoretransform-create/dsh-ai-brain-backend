# Stage 3.8.6 Phases G–J: smoke tests, dataset, benchmark and final audit (plan)

**Status: PLAN ONLY.** It depends on:
- document and source activation ([STAGE_3_8_6_ACTIVATION_READINESS_REPORT.md](STAGE_3_8_6_ACTIVATION_READINESS_REPORT.md)): **done on 2026-12-24**;
- the evaluation agent ([STAGE_3_8_6_PHASE_F_EVALUATION_AGENT_DESIGN.md](STAGE_3_8_6_PHASE_F_EVALUATION_AGENT_DESIGN.md)).

Both need explicit authorization. Everything runs in the isolated benchmark (launcher `bench_run.py`, local PostgreSQL and Qdrant, no `.env`, no Neon or production).

## Phase G: retrieval smoke tests

**Runtime:** the launcher targets `api` and `query-embedder` (local BGE-M3, downloads off), with Qdrant running. A script in `%LOCALAPPDATA%\dsh-benchmark\` follows the Phase D/E pattern:
- preflight, then a terminal login as the evaluator (`member`) and, for the negative cases, as the super-admin;
- `POST /knowledge/agents/retrieval_eval/retrieval/search` only;
- after **every** request, an independent re-check of each returned chunk in PostgreSQL. The chunk must belong to one of the 2 documents, to the active version and to its verified run; its payload provenance must match; one retrieval event must have been written.

Reports contain question IDs, chunk IDs, scores and decisions, never query or chunk text. A private details file is written only on explicit local opt-in.

| # | Case | How | Expected |
|---|---|---|---|
| G1 | Basic factual | a question one catalog chunk answers | that chunk in the top 5; all results authorized |
| G2 | Multiple passages | a question needing ≥2 catalog chunks | several relevant chunks; no duplicates |
| G3 | Multiple documents | a question touching the voice guide and the catalog | chunks from both documents |
| G4 | Follow-up | a second question that depends on G1 and is sent as a standalone query (retrieval has no conversation state) | records the current behaviour: the follow-up must be rewritten upstream. Documented, not failed |
| G5 | Unanswerable | a topic absent from both documents | low scores; reported as the empty or low-score rate. No threshold invented |
| G6 | Insufficient evidence | a question only partly covered | only the partial chunks; context assembly marks the limits |
| G7 | Unauthorized user | the super-admin (no `member` mapping) calls the evaluation agent | **403**, one `denied` retrieval event (no super-admin bypass) |
| G8 | Unauthorized document | a document of another source, without a rule | never returned (default deny); checked through PostgreSQL re-validation |
| G9 | Inactive agent | the search runs **before** activation, or after a reversible deactivation | 403 |
| G10 | Expired content | a rule expiring a few minutes after creation (a past expiry is rejected at creation), queried again after it lapses | the document is no longer returned. Optional: needs authorization because it changes a rule. Already covered by `tests/integration/test_agent_authorization.py` |
| G11 | Superseded version | needs a second version, which means new ingestion: **not done in the benchmark** | covered by the existing retrieval pipeline integration tests; recorded as not run on real data |
| G12 | Prompt injection in retrieved text | The two PDFs contain no injection text, and none may be added (no new ingestion; the PDFs are unchanged). Instead: (a) context assembly wraps every excerpt in hash-bound markers, checked on real results; (b) unit tests with hostile excerpts | Excerpts stay inside the data markers. Excerpt text never changes permissions, because authorization happens before assembly. This is not proof of model-level resistance; that needs the later generation stage |

Every test checks the same invariant: **a result is never returned unless PostgreSQL authorization accepts it.** The script fails if any returned chunk fails the independent re-check.

## Phase H: real benchmark dataset

**Format:** the existing `app/modules/evaluation/dataset.py` schema, with `"synthetic": false` and `"language": "en"`. A version string and a SHA-256 checksum of the canonical JSON are computed by the loader. For a non-synthetic dataset, `validated_by` is required.

**Process (approved decision 3):**
1. **Draft** (`dataset_version: "0.1-draft"`, `validated_by: null`). Claude reads the 170 indexed chunks locally (read-only) and writes about 40–60 English questions:
   - categories `factual`, `episode`, `topic`, `paraphrase`, `multi_document`, and `unanswerable` (at least 15%);
   - graded chunk labels (0–3) using **real chunk IDs and document IDs** taken from the database.

   The file is kept outside the repository, because it contains query text. The draft is clearly marked and is **never** used for reported numbers.
2. **Validation:** the project manager reviews each question and label (a review sheet shows the chunk text locally) and accepts, corrects or removes it. Nothing is invented: a label is a judgement of an existing passage, not a written gold answer.
3. **Validated** (`"1.0"`): `validated_by: "<name> (technical validation, not owner)"`, `validated_at`, and the checksum is recorded. The December 90Q report is not used.
4. **Label check:** `evaluate -- validate <dataset> --check-db` confirms that every positive chunk exists, is current and is in the verified run, and is retrievable for the agent.

The voice guide has only 3 chunks, so multi-document and voice-guide questions will be few; this is recorded as a dataset limitation.

### Execution record (2026-12-25, DRAFT DATASET GENERATED; not reviewed, not validated)

**What was built.** Two files describe one dataset version:
- the runner dataset (schema `"1"`, unchanged), and
- a review manifest that holds what the runner does not score: fine category, answerability, expected answer, verbatim evidence quotes, partial and ambiguity details, conversation turns, and review and validation status. The format is in [STAGE_3_8_6_RETRIEVAL_EVALUATION.md §4.1](stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md); the rules are in `app/modules/evaluation/review.py`.

Both files and every report live outside the repository in `%LOCALAPPDATA%\dsh-benchmark\phase_h\`, because they contain query text and quotes.

| Item | Value |
|---|---|
| Dataset version | `0.1-draft`, `synthetic: false`, `validated_by: null` |
| Dataset canonical SHA-256 | `60b8fbe52eb350ce69c26c2b7c0258f8de9195c898b7d4e929b509074f82bda8` |
| Dataset file SHA-256 | `90be5b5d9b2a73f824f84fb82e5161e6536fcb6bddbe1d69d9894806aa2dd54d` |
| Manifest canonical SHA-256 | `31f0bb256eb7deb0e0d4e5bb5859d98745907e79eb1c960209c2a1f13447d355` |
| Questions | 55: direct_fact 9, specific_detail 10, multi_passage 6, cross_document 4, follow_up 5 (5 two-turn conversations), standalone controls 3, unanswerable 9 (16 %), partial 5, ambiguous 4 |
| Labels and quotes | 77 chunk labels (all real database IDs), 83 evidence quotes (all verbatim) |
| Review state | 55 `draft` / 55 `pending`. Nothing reviewed, nothing approved. |
| Validation run | `20261225-103755-c66e9f`: structurally valid, evidence-grounded, 0 source problems, 1 warning |

**How the questions were written.**
- Claude read the current chunk text read-only from the local benchmark database.
- Each answerable question's expected answer is written only from quoted passages of the two active documents.
- No retrieval or search request was made in Phase H. The planned `evaluate -- candidates` step was deliberately not used, so search results could not shape the questions or labels.
- Unanswerable questions have no supporting chunks. Absence was checked by keyword search over the full text: no prices, phone numbers, refunds, durations, dissertation, or Season 2 Episode 60.

**Checks (read-only).**
- Every label resolves to a chunk of the stated document, in the current active, approved version.
- Every labelled chunk is indexed in the verified indexing run, has a matching Qdrant point (provenance checked), and falls under a live `retrieve` rule of `retrieval_eval`.
- The runner's `load_dataset` still refuses the draft (`validated_by` required), so no metrics can be computed from it.
- Tests:
  - new and existing evaluation tests: 73 passed, through the isolated runner;
  - full suite: 2092 passed, 3 skipped (the platform and model-download skips already known);
  - the Phase H script's own tests: 45 of 45.
- The benchmark snapshot matches the Phase G baseline on every line but one. Postgres's database-wide write counters (`tup`) read 0/0/0: they reset when Docker Desktop restarted, and none have been recorded since.

**Findings for the reviewer.**
- **H-ST-003:** the quoted sentence also appears in catalog#79 (chunk overlap). That chunk is unlabelled; decide whether to add it.
- **H-CD-001 / H-PA-002, a real source conflict:** the voice guide says Elizabeth Pomeroy's master's degree is from Asbury Theological Seminary; the S2 E8 show notes say Asbury University.
- **Labels are not exhaustive** for very common names or topics: Raina Butcher appears in about 70 chunks (H-CD-004), and dismissive avoidants in about 30 (H-AM-004).
- **Coverage limitation:** the voice guide has only 3 chunks, which limits cross-document questions.

**Next (unchanged):**
1. A person reviews each question using the private review sheet and sets the statuses.
2. Corrections become a new version (`0.2-draft`, and so on); earlier files are never replaced.
3. Version `1.0` gets `validated_by`.
4. Only then does Phase I run.

## Phase I: retrieval benchmark

**Runner:** the existing `scripts.evaluate_retrieval`, through the launcher's `evaluate` target. It goes through the production search and `assemble_context` path, refuses non-local databases, and snapshots the index before and after.

Subcommands of `scripts/evaluate_retrieval.py` (checked in its parser):

```powershell
$B = "$env:LOCALAPPDATA\dsh-benchmark\bench_run.py"
# Phase H, private and local: top retrieved chunks per question, for the annotator
& $PY -I $B evaluate -- candidates <dataset.json> --agent retrieval_eval --email <evaluator>
# label check against the database
& $PY -I $B evaluate -- validate <dataset.json> --check-db --agent retrieval_eval --email <evaluator>
# baseline run
& $PY -I $B evaluate -- run <dataset.json> --agent retrieval_eval --email <evaluator> --k 1,3,5,10
# later runs against the baseline
& $PY -I $B evaluate -- compare <baseline report.json> <current report.json>
```

`--email` names the local evaluator account; no password is used or passed. The runner loads the local user and refuses any non-local database. The email is typed by the operator and is not written to the reports.

**Metrics produced:**

| Group | Metrics |
|---|---|
| Ranking | Precision@K, Recall@K, Hit rate@K, nDCG@K, MRR (`evaluation/metrics.py`, graded, duplicates count as 0) |
| Document level | document precision, recall and hit rate |
| Context | context recall (retrieved and total), context precision, token utilisation, truncation, duplicate removal, budget compliance, provenance (`evaluation/context_eval.py`) |
| Latency | retrieval, context assembly and total, cold and warm, p50 and p95 |
| Unanswerable | empty-result rate, result counts, top scores |

K is at most 10 (`RETRIEVAL_MAX_LIMIT`).

**Thresholds:** none are built in, and none will be proposed before a measured baseline on the validated dataset. After the baseline, thresholds may be recommended in a `thresholds.json` for `--baseline` regression comparisons.

**Reports:** `report.json` and `report.md` contain question IDs only; the private details file needs explicit opt-in.

**Repetition:** 3 runs, to measure latency variance. The index snapshot must be unchanged, or the run is marked inconsistent.

## Phase J: final architecture and security audit (checklist)

| Area | What is checked |
|---|---|
| Authentication | login, refresh and logout; token lifetimes; failed-login records (Stage 2 behaviour unchanged) |
| Authorization and RBAC | permission matrix per role; D4 (widening needs `knowledge.approve`); D7 (no `super_admin` bypass); identical 403 for unknown, inactive and unmapped agents |
| Retrieval boundary | Qdrant is only a candidate source; per-chunk PostgreSQL validation; provenance checks; verified-run-only chunks |
| Prompt injection | data markers in context assembly; instructions kept separate; tools never driven by excerpt text; gap: generation is not yet evaluated |
| Sensitive data | ceilings; `internal` content only for the evaluation agent; no query text in the audit (HMAC); reports without content; secrets kept out of logs |
| Audit logging | completeness: agent, approval, lifecycle and retrieval events; retention (`RETRIEVAL_AUDIT_RETENTION_DAYS`); a missing audit row blocks the result |
| PostgreSQL / Qdrant consistency | reconciliation results; deterministic IDs; no orphan or duplicate points; repair only with approval |
| Failure recovery | job leases, retries and cancellation; crash recovery (Phase D record: 4 runs); idempotent reruns |
| Worker reliability | worker model registration (fixed in `a19ba3c`); `--once` behaviour; timeouts |
| Performance and scalability | Phase I latency; the candidate multiplier; Qdrant filter narrowing; the batch sizes used |
| Cost | local embedding (no API cost); storage per vector; re-embedding triggers |
| Monitoring | logs without content; reconcile statistics endpoint; what is still missing (metrics and alerts) |
| Evaluation and regression | dataset versioning and checksum; comparability rules; thresholds only after the baseline |

The output will be a `docs/STAGE_3_8_6_FINAL_AUDIT.md` with findings rated by severity, evidence (file and line, or a test), and what is open.

## Order and gates

1. ~~Authorize and execute activation (2 versions and 2 sources).~~ **Done on 2026-12-24** (see the readiness report, section 8).
2. Authorize the Phase F code (`POST /knowledge/agents` and its tests), then the setup (evaluator user, agent, ceiling, 2 rules, mapping, activation).
3. Phase G smoke tests.
4. Phase H draft, then validation by the project manager.
5. Phase I baseline.
6. Phase J audit.

Each step stops on failure and is reported before the next one starts.
