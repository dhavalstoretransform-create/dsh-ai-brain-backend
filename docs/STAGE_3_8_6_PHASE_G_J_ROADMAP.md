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

### Smoke script (prepared 2026-12-24; run SUCCESS, see the execution record below)

`%LOCALAPPDATA%\dsh-benchmark\phase_g_smoke.py` (SHA-256 prefix `be49e5221879531b`) loads the Phase F setup script as its library and refuses to run if that file's hash is not `a4dc645f10407bfd`. Tests: `phase_g_smoke_tests.py` (`60be706c1e22a783`), 152/152 pass, using a fake API and a fake database. Real `--preflight-only` against the benchmark database: PREFLIGHT_OK (`phase_g_smoke_20261224-200220-abdc4b`), with the database and Qdrant snapshot unchanged.

| Case | Request | Gate (pass/fail) |
|---|---|---|
| no login | search without a token | 401, no retrieval event |
| G1a, G1b, G2, G3, G4, G5, G6 | evaluator, `retrieval_eval` (G1b without `limit`: server default 5) | 200; every returned chunk re-checked independently; exactly one `ok` event whose chunk IDs equal the response |
| G9 | evaluator, inactive seeded agent `owner` | 403, one `denied` event |
| G9b | evaluator, unknown agent key | 403, one `denied` event without an agent |
| input | empty query; `limit` 11; an unknown body field | 422 with one `invalid` event; 422 with one `invalid` event; 422 schema error with no event |
| G7 | super-admin (no `member` role), `retrieval_eval` | 403, one `denied` event: no super-admin bypass |

**Independent re-check of each returned chunk** (PostgreSQL and Qdrant, read-only):
- the document is one of the 2 granted documents, with a live `retrieve`/`full` allow rule;
- the chunk belongs to the document's current version; version active and approved; document and source active;
- sensitivity within `internal`;
- the chunk is a text chunk, indexed, in the verified indexing run of the registered collection;
- SHA-256 of the returned text equals the stored `content_hash`;
- the Qdrant payload names the same chunk, document, version, chunking run and embedding run;
- ranks run 1..n, there are no duplicates, scores are finite and descending, and the count is within the limit.

Also gates:
- the after-snapshot: exactly 12 new retrieval events, plus login and logout rows; every pre-existing row unchanged (retrieval events included); Qdrant fingerprint unchanged;
- process logs free of query text and secrets.

**Not gates:** the relevance expectations. Claude read the chunks and drafted which ones should answer G1–G3 and G6. These are smoke expectations, not validated labels. The report shows them as observations ("met" or "not met", with ranks), never as benchmark results. G4 and G5 only record behaviour and scores; no threshold is invented.

**Not run here:**
- G8: the benchmark has no ungranted document, so default deny on real data cannot be shown. Every result is still re-checked against the granted set.
- G10 and G11: they need a rule change or new ingestion.
- G12: context assembly is a library step, exercised by the evaluation runner in Phase I and by the existing unit tests.

Reports contain case IDs, chunk IDs, ranks, scores and verdicts: no query text, chunk text or emails.

### Execution record (run `20261224-200319-8466ca`, SUCCESS; verified independently)

Run by the operator at their own terminal: 20:03:19 to 20:04:28 local time (UTC+5:30), including the model load. Both services started through the launcher with downloads disabled. Both were stopped afterwards, and no launcher process was left running. Both process logs were clean: no query text and no secrets.

**Gates:** all 14 checks passed.

| Case | Status | Results | Expected chunk ranks (smoke expectation, not a benchmark result) | Top score |
|---|---|---|---|---|
| no login | 401 | - | - | - |
| G1a | 200 | 5 | catalog#144: 1 (met) | 0.669 |
| G1b (default limit) | 200 | 5 | catalog#101: 1 (met) | 0.633 |
| G2 | 200 | 5 | catalog#7: 1, #8: 2, #9: 4 (met) | 0.760 |
| G3 | 200 | 10 | voice#1: 1, catalog#112: 3; both documents returned (met) | 0.712 |
| G4 (follow-up alone) | 200 | 5 | observation only | 0.411 |
| G5 (unanswerable) | 200 | 5 | observation only | 0.390 |
| G6 (partly covered) | 200 | 5 | catalog#101: 3 (met) | 0.613 |
| G9 inactive `owner` | 403 | - | - | - |
| G9b unknown agent | 403 | - | - | - |
| empty query / limit 11 / unknown field | 422 / 422 / 422 | - | - | - |
| G7 super-admin | 403 | - | - | - |

**Independent read-only verification (SQL and snapshots):**
- `knowledge_retrieval_events`: exactly 12 rows.
  - 7 `ok` for the member evaluator on `retrieval_eval`, with the collection set; k 5 (10 for G3); candidates, authorized and returned counts consistent.
  - 3 `denied`: the evaluator on `owner`, the evaluator on an unknown key (no agent), and the super-admin on `retrieval_eval`.
  - 2 `invalid` for the evaluator. Every row has a query HMAC and a character count, never the text.
- All 40 logged chunk IDs (32 distinct) are text chunks of the current version of a document granted to `retrieval_eval`.
- `audit_logs` +4 (2 logins, 2 logouts); 0 unrevoked refresh tokens; `knowledge_audit_logs` unchanged at 48.
- Agents: 6, of which 1 is active (`retrieval_eval`).
- Snapshot of the database and Qdrant: the only changes are those three counts (`audit_logs`, `knowledge_retrieval_events`, `refresh_tokens`).

**What this shows, and what it does not:**
- Authorization holds on real data: the evaluator is served, the super-admin is refused (no bypass), inactive and unknown agents are refused, and every request is audited without query text.
- Every candidate was authorized (`authorized_count` = `candidate_count`), because the collection holds only the two granted documents. The PostgreSQL filter that drops unauthorized candidates was therefore not exercised on real data. This is the same limitation as G8, and it remains covered by the integration tests.
- The ranks and scores come from 7 questions that Claude drafted and nobody has validated. They are not retrieval-quality measurements. The scores of G4 and G5 (0.41 and 0.39) are lower than those of the answerable questions (0.61–0.76), but no threshold is derived from that. Thresholds are for Phase I, with the validated Phase H dataset.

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

### Human review (2026-12-25, HUMAN REVIEW IN PROGRESS; no decisions recorded yet)

**Recording mechanism.** `app/modules/evaluation/decisions.py` adds human review decisions, one file per dataset version, outside Git; the format is in [STAGE_3_8_6_RETRIEVAL_EVALUATION.md §4.2](stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md). The Phase H script gains three things:
- `decisions-template`: writes an empty decisions file;
- `record --reviewer "<name>"`: the reviewer confirms their identity, and an immutable copy is kept;
- builds bound to a base version: the build refuses any change, removal or addition that the latest recorded decisions do not cover, and writes a private change record.

The manifest records `reviewed_by` and `reviewed_at`. Decisions never validate anything; approval remains a later, separate step (version `1.0`, with `validated_by`).

**Review materials (private, in `phase_h\review\`):**
- the review report: eight flagged-question analyses with verbatim source quotes, and Claude's recommendation for each of the 55 questions;
- an empty decisions template.

Claude generated the questions, so its recommendations are not decisions. **Human decisions recorded: 0.** 0.1-draft is unchanged (dataset file SHA-256 `90be5b5d…dd54d`).

**Recommendations (not decisions):**
- 42 accept;
- 8 correct: answers that summarise more than their quotes cover (H-MP-001, -003, -004, -005), H-CD-003 (interpretive, to be rewritten narrower), H-CD-004 (the voice guide alone answers it), H-ST-003 (catalog#79 holds the full answer), H-AM-004 (answer misses 3 episodes);
- 4 correct with quotes only;
- 1 accept-or-remove (H-UN-007, an out-of-domain control).

The Asbury conflict (H-CD-001, H-PA-002) is recommended to be kept, with the answer stating both names. It is not resolved with outside knowledge.

**Tests:**
- 30 new decision tests and 2 new manifest tests (one existing test also gained the reviewer fields the new rule requires);
- the Phase H script's tests: 67 of 67;
- full suite: 2124 passed, 3 skipped.

The benchmark snapshot is identical to the post-build snapshot.

### Version 0.2-draft (2026-12-25, DRAFT 0.2 READY FOR HUMAN REVIEW)

**Decisions recorded** for 0.1-draft by the reviewer (Dhaval, technical validation, not owner), with identity confirmed through `record --reviewer`:
- 43 accept, 12 correct, 0 remove, 0 pending;
- decisions file canonical SHA-256 `55784ffa…50110`.

The reviewer adopted Claude's recommendations in bulk, and every entry says so in its notes. Claude typed the decisions into the file at the reviewer's request; the reviewer supplied and confirmed the identity, and ran `record` themselves.

**0.2-draft** was built from those decisions only. The build checked that the 43 accepted questions are unchanged, the 12 corrected ones changed, and nothing was added or removed. The 12 corrections:
- quotes added for claims that had none (H-MP-001, -002, -003, -004, -005, H-FU-001a, -002b, -005b);
- H-ST-003: catalog#79 added at grade 3;
- H-CD-004: re-categorised to direct_fact (voice#3 alone answers it);
- H-CD-003: rewritten narrower, with catalog#112 added;
- H-AM-004: all seven dismissive-avoidant episodes listed and labelled.

| Item | Value |
|---|---|
| Dataset canonical SHA-256 | `6a509a4b2ba8a91e5993d4db2b7fbdc60608a9c1aae023c5641634814b1c9408` |
| Dataset file SHA-256 | `a3399cbcd976c2747c0d5f6a84ddbfb0a1842778030086c276268ce520d3cf41` |
| Manifest canonical SHA-256 | `0e48ab876e610e0f769221801d2a61af15723c3b1e8403d7037317d373a3700d` |
| Questions | 55: cross_document 3, direct_fact 10, all other counts as before; unanswerable 9 (16 %) |
| Review state | 43 `reviewed` (reviewer and decision time recorded), 12 `draft` (corrected, awaiting re-review); 55 `pending` validation; `validated_by` null; 0 approved |
| Validation run | `20261225-113131-0e648b`: structurally valid, evidence-grounded; 86 labels and 114 quotes verified; 0 warnings |

**Other records:**
- 0.1-draft is unchanged (file SHA-256 `90be5b5d…dd54d`).
- A private change record lists, for each of the 12 questions: the original and new question, answer, labels and evidence, the reason, and the decision.
- The benchmark snapshot is unchanged.

**Corrections to the record:**
- The changelog's automatic status line for 0.2-draft wrongly said every question was draft. A correction entry was appended, and the script now writes the real counts.
- The adopted correction for H-AM-004 called catalog#43 an Episode 21 continuation. It is the Season 2 Episode 20 Q&A, where dismissive avoidants are a major theme. It is labelled grade 1 as decided, with an accurate note. Whether to list Episode 20 as an eighth episode is left to the re-review.

### Release preparation for 1.0 (2026-12-25; waiting for the reviewer)

**Prepared:**
- **Carried reviews:** an unchanged question left pending keeps its recorded reviewer and time, so a new version cannot drop a human decision.
- **`release` command:** run by the reviewer. It publishes a base version unchanged as `1.0`, setting `validated_by`, `validated_at`, and `approved`/`validated` on every question. It is refused if any question lacks a human review or a correction or removal is outstanding. The runner's `load_dataset` must accept the result.

**Tests:**
- library: 6 new tests (111 evaluation tests in total);
- Phase H script: 83 of 83.

**State:**
- The reviewer's decisions on 0.2-draft (accept the 12 corrections) are written but **not yet recorded**: identity not yet confirmed.
- A read-only simulation with confirmation shows the release would pass: 55 of 55 questions reviewed (43 carried from 0.1-draft, 12 accepted on 0.2-draft).
- No 1.0 exists yet.

### Version 1.0 released (2026-12-25, VALIDATED BY HUMAN REVIEW; technical validation, not owner)

**How it was released.**
- The reviewer recorded the 0.2-draft decisions: accept the 12 corrections; 43 pending, carried from 0.1-draft. Decisions file canonical SHA-256 `ccd7025b…4af3`.
- The reviewer then ran `release 0.2-draft 1.0 --validated-by "Dhaval"`.
- Claude did not run the release.

| Item | Value |
|---|---|
| Dataset canonical SHA-256 | `30e615a278dfdb93367e340b6a251f110583b7a06167a811f8628c1f94d32805` |
| Dataset file SHA-256 | `d617e6d969b7bf61a7fe04d5d882d95f2deb951106df5d15dcc217f9dcfa2c92` |
| Manifest canonical SHA-256 | `05d813b85de7e1efb2333ca822d4c41ff27177836ec313889882a03afc5cfcf9` |
| `validated_by` / `validated_at` | `Dhaval (technical validation, not owner)` / `2026-12-25T06:18:59+00:00` |
| Questions | 55: direct_fact 10, specific_detail 10, multi_passage 6, cross_document 3, follow_up 5 (5 conversations), standalone 3, unanswerable 9 (16 %), partial 5, ambiguous 4 |
| Review state | 55 `approved` / `validated`. Each question carries its reviewer and decision time: 43 from the 0.1-draft review (11:27 +05:30), 12 from the 0.2-draft review (11:35 +05:30). |
| Validation run | `20261225-114908-9a5fef`: structurally valid, evidence-grounded; 86 labels and 114 quotes verified; 0 warnings |

**Verified independently:**
- The benchmark runner's own `load_dataset` accepts 1.0 and still refuses 0.1-draft and 0.2-draft.
- Questions, labels and review content are identical to 0.2-draft. Only `dataset_version`, `description`, `validated_by` and `validated_at` differ.
- The history links 0.1-draft → 0.2-draft → 1.0 by checksum.
- The 0.1-draft and 0.2-draft files are unchanged.
- The benchmark database and Qdrant snapshot are unchanged.

**Validation scope.** The validation is a technical review against the two documents. It is not a content-owner sign-off. Two points are recorded for the owner:
- the Asbury source conflict (H-CD-001), kept as stated in both documents;
- whether the S2 E20 Q&A belongs in H-AM-004's episode list.

H-UN-007 is the single out-of-domain control (no note was added). Phase I has not been run.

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
