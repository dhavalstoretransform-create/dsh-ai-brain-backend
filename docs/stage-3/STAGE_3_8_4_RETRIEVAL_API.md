# Stage 3.8.4: Retrieval API

Stage 3.8.4 adds semantic search over an agent's knowledge. It joins three earlier parts:
- the Stage 3.8.2 authorization and audit;
- the Stage 3.8.3 query embedding service;
- the Stage 3.7 Qdrant index.

PostgreSQL decides what may be returned. Qdrant only proposes candidates, and every candidate is
checked against PostgreSQL before any of its content is used.

No migration is needed. The audit table, collection registry and indexing runs already have every
column this stage uses. Nothing in this stage creates, changes or deletes a Qdrant collection,
document or embedding.

## 1. Request lifecycle

```
POST /api/v1/knowledge/agents/{agent_key}/retrieval/search
 │  bearer token (Stage 2)                       401 if missing or invalid
 ├─ audit configured?                            503 retrieval_audit_unavailable
 ├─ 1 agent use (authorize_agent_use)            403 permission_denied   (audited: denied)
 ├─ 2 query and limit                            422 validation_error    (audited: invalid)
 ├─ 3 serving collection (PostgreSQL)            503 retrieval_unavailable
 ├─ 4 the agent's live content rules             none → 200 with no results, nothing searched
 │     ── the read transaction ends here; no transaction is open during steps 5–6 ──
 ├─ 5 query embedding (Stage 3.8.3 client)       422 / 429→503 busy / 502 / 503 / 504
 ├─ 6 Qdrant: live collection check, one search  503 retrieval_unavailable / 504 retrieval_timeout
 ├─ 7 PostgreSQL validation (one transaction):
 │     agent use again, authorize_chunk_ids,
 │     provenance check against the verified run
 └─ 8 audit row in the same transaction          503 retrieval_audit_unavailable if it fails
     → 200 with the authorized results
```

Every request that passes authentication writes exactly one audit row. A request refused by the
schema (step 0: unknown field, a query that isn't a string, a body over 40,000 characters) gets
422 without an audit row, because the handler never runs.

## 2. API

**Request**

```json
POST /api/v1/knowledge/agents/learning/retrieval/search
Authorization: Bearer <access token>

{"query": "What are the main learning objectives?", "limit": 5}
```

| Field | Rules |
|---|---|
| `agent_key` (path) | `^[a-z][a-z0-9_-]{0,63}$`: the agent's registry key |
| `query` | string. After normalization it must be non-empty and at most `QUERY_EMBEDDING_MAX_QUERY_CHARS` (2000) characters. Normalization is NFC, invisible and control characters removed, and whitespace collapsed (`normalize_query`, the same as the service). |
| `limit` | optional integer, 1 to `RETRIEVAL_MAX_LIMIT` (10). The default is `RETRIEVAL_DEFAULT_LIMIT` (5). |

Unknown fields are refused.

**Response 200**

```json
{
  "agent_key": "learning",
  "limit": 5,
  "count": 1,
  "results": [
    {
      "rank": 1,
      "score": 0.871234,
      "chunk_id": "…", "document_id": "…", "version_id": "…",
      "document_title": "Coaching programme handbook",
      "source_url": "https://example.com/handbook",
      "chunk_index": 4,
      "heading_path": ["Programme", "Objectives"],
      "page_start": 3, "page_end": 3,
      "content": "The main learning objectives are …"
    }
  ]
}
```

- `score` is the cosine similarity. The vectors are L2-normalized, so the score lies in −1..1 and a higher score is closer.
- `count` is the number of results returned. It is **not** the number of matching chunks (see §7).
- Every field comes from PostgreSQL after authorization. Titles, URLs, headings and text are never taken from the Qdrant payload.

## 3. Authentication and agent authorization

The route needs only a valid access token. Everything else is decided in PostgreSQL by the
Stage 3.8.2 function `agent_policy.authorize_agent_use`, reused unchanged. It requires:

- `knowledge.read` (D2);
- an existing, **active** agent;
- an explicit mapping of one of the user's roles to the agent. There is no implicit access for `super_admin` or `owner` (D7).

Unknown, inactive and unmapped agents, and a missing permission, all answer the same 403 with the
same message, so a caller learns nothing about agents they may not use. The audit row still
records the agent id when the key exists.

Agent use is checked **twice**: before anything else, and again inside the validation transaction
after Qdrant has answered. A mapping removed, or an agent deactivated, during a search therefore
stops that search (403, audited as denied). Nothing is cached between requests.

## 4. Query embedding

The Stage 3.8.3 `QueryEmbeddingClient` (`app.state.query_embedding`) is reused unchanged:
- loopback HTTP with a bearer token;
- the model, revision and dimension must be the configured ones;
- every value must be finite;
- the L2 norm must be within 0.001 of 1.

On top of that, the vector's embedding space is derived as
`space_key_for(provider, model, revision, dimension, "1")` and must equal the collection's space
key. A vector from any other model, revision or provider is never searched (503).

The main API still imports no PyTorch (`test_query_embedding_process.py` keeps checking this).

| Service outcome | API answer | Audit outcome |
|---|---|---|
| timeout | 504 `query_embedding_timeout` | unavailable |
| unreachable or failing | 503 `query_embedding_unavailable` | unavailable |
| busy (its 429) | 503 `query_embedding_busy`, `Retry-After: 1` | rate_limited |
| invalid vector (NaN, ∞, wrong dimension, not normalized, other model) | 502 `query_embedding_invalid_response` | unavailable |
| not configured (no `EMBEDDING_MODEL`) | 503 `retrieval_unavailable` | unavailable |

## 5. Collection resolution

`indexing.collections.serving_collection` derives the space key from the `EMBEDDING_*` settings
and the input version, then reads that single row of `knowledge_vector_collections`. The row must
be:
- `active`;
- `cosine` distance and `l2` normalization;
- an exact match on provider, model, revision, dimensions and input version.

Anything else counts as no collection (503, before the query is embedded). The collection name
always comes from PostgreSQL, never from the caller.

Before searching, the live Qdrant collection is read and checked with the Stage 3.7
`check_compatible`: dimensions, distance and all identity metadata. A missing or mismatching
collection is never searched and never created here.

**`EMBEDDING_MODEL_REVISION` must be set** to the revision the documents were indexed with. The
row stores the full commit hash, so an unset revision matches no collection.

## 6. Qdrant search and candidate checks

`QdrantVectorIndex.search` is the one new adapter method. It calls `query_points` with
payloads, without vectors, with the per-request timeout `RETRIEVAL_QDRANT_TIMEOUT_SECONDS` (5).
It runs inside an overall `asyncio.timeout` of the same length that also covers the collection
check. Errors are the Stage 3.7 `VectorStoreError` codes: a timeout becomes 504
`retrieval_timeout`, and everything else becomes 503 `retrieval_unavailable`. Messages never
mention Qdrant, keys or payloads.

**Narrowing (an optimisation, not authorization).** The search is filtered to
`source_id ∈ S OR document_id ∈ D`:
- `S` is the set of sources with a live `retrieve`/`full` source rule for the agent;
- `D` is the set of documents with such a document rule.

Every chunk PostgreSQL can authorize lies in that set, so narrowing never hides authorized
content; it only avoids wasting candidates on sources the agent can't use. The filter is left out
when there are more than `RETRIEVAL_FILTER_MAX_IDS` (1000) ids, or when that setting is 0. With
no live content rule at all, the answer is an empty result without embedding or searching.

**Candidate consistency** (`parse_candidates`). Hits are sorted by score, ties by point id, and
duplicates are dropped. A hit becomes a candidate only if all of these hold:
- its payload has `payload_version` 1;
- its `space_key` is the collection's;
- its chunk, document, version, chunking-run and embedding-run ids are UUIDs;
- the score is finite;
- **its point id equals `point_id(space_key, chunk_id)`**, the Stage 3.7 deterministic id.

A point whose id doesn't match the chunk it names, in this space, is dropped. Nothing in the
payload authorizes anything.

## 7. PostgreSQL validation and over-fetching

In one short transaction:

1. `authorize_agent_use` again.
2. `access.authorize_chunk_ids(session, agent_id, ids, collection_id=collection.id)`: the Stage
   3.8.2 rules, reused unchanged:
   - the chunk exists;
   - the source, the document and the document's **current** version are active, and the version is approved;
   - the effective sensitivity (the stricter of document and source) is within the agent's ceiling;
   - a document rule overrides a source rule, and expired rules don't count;
   - `restricted` needs a document rule;
   - default deny;
   - the chunk belongs to the version's **verified indexing run in this collection**.
3. `confirm_provenance`: the payload's document, version and chunking run must be the chunk's
   own, and its embedding run must be that verified run's embedding run. A stale or foreign point
   is dropped.
4. The audit row is written, then the transaction commits.

Results keep the similarity order among accepted candidates. Rejected candidates leave no trace
in the response: no ids, titles, URLs or counts per reason. The log has only the total rejected
count.

**Over-fetching.** Qdrant is asked **once** for `min(limit × RETRIEVAL_CANDIDATE_MULTIPLIER,
RETRIEVAL_MAX_CANDIDATES)` candidates (4× and at most 80 by default, never fewer than `limit`).
There is no second round and no retry. If PostgreSQL rejects most of them, fewer than `limit`
results come back, even when more authorized chunks exist further down the ranking. Narrowing
makes this rare, because rejections then come only from document-level denials, sensitivity,
inactive content or stale points. `count` therefore means "returned", not "all that match".

## 8. Retrieval audit

Writing is done by the Stage 3.8.2 `record_retrieval_event`, reused unchanged:
- `endpoint` is `search`;
- `query_hmac` is HMAC-SHA256 of the **normalized** query under the active key, with `query_key_id`;
- `query_chars` is the length of the normalized query;
- `k` is the limit;
- `candidate_count` is the number of Qdrant hits, and `authorized_count` the number that passed PostgreSQL;
- `returned_count` and `returned_chunk_ids` cover what was returned. `RETRIEVAL_MAX_LIMIT` is at most 20, the audit cap, so every returned chunk is recorded;
- `collection_id`, `latency_ms` and `outcome` are also recorded.

The query text, chunk text and vectors are never stored or logged. Rows stay append-only (the
0009 trigger, unchanged) and are purged only by the controlled purge after
`RETRIEVAL_AUDIT_RETENTION_DAYS`.

**Fail closed:**
- With `RETRIEVAL_AUDIT_REQUIRED=true` and no key, every search answers 503 before anything is contacted.
- If the audit row of a successful search can't be written, the transaction rolls back and the caller gets 503 with no content.
- Refusals and failures are audited in their own short transaction; if even that fails, the answer is 503.

## 9. Errors

| Situation | Status | Code |
|---|---|---|
| no or invalid token | 401 | `not_authenticated` |
| no `knowledge.read`, unknown, inactive or unmapped agent | 403 | `permission_denied` |
| malformed agent key, schema error | 422 | `validation_error` (not audited) |
| empty or too-long query, limit out of range | 422 | `validation_error` (audited) |
| audit key missing, or audit write failed | 503 | `retrieval_audit_unavailable` |
| no serving collection, live collection missing or incompatible, vector from another space, Qdrant unavailable | 503 | `retrieval_unavailable` |
| Qdrant timeout | 504 | `retrieval_timeout` |
| embedding service failures | see §4 | |
| PostgreSQL unavailable | 503 | `service_unavailable` (existing handler) |
| no match, or nothing authorized | 200 | `results: []` |

All errors use the standard error body. Messages never contain the query, payloads, SQL or
service names.

## 10. Configuration

| Setting | Default | Range |
|---|---|---|
| `RETRIEVAL_DEFAULT_LIMIT` | 5 | 1–20, at most the maximum |
| `RETRIEVAL_MAX_LIMIT` | 10 | 1–20 (the audit records up to 20 ids) |
| `RETRIEVAL_CANDIDATE_MULTIPLIER` | 4 | 1–20 |
| `RETRIEVAL_MAX_CANDIDATES` | 80 | 1–500, at least the maximum limit |
| `RETRIEVAL_QDRANT_TIMEOUT_SECONDS` | 5 | 1–60 |
| `RETRIEVAL_FILTER_MAX_IDS` | 1000 | 0–10000 (0 turns narrowing off) |

These need the existing `RETRIEVAL_AUDIT_*`, `QUERY_EMBEDDING_*` and `EMBEDDING_*` settings as well.

## 11. Performance

The following were measured on the development machine (CPU only, torch 2.16 CPU, 6 threads)
with the real BGE-M3 service. The other components were the local Docker PostgreSQL and Qdrant:
- 200 real English paragraphs from this repository's docs, embedded by the same model;
- one source with 8 active documents, verified indexing runs, and a source rule.

The call went straight to `retrieval.search`, so HTTP and login overhead are not included:

| Measurement | Result |
|---|---|
| search, limit 5 (24 requests, 8 queries × 3) | median **253 ms**, p95 293 ms, max 330 ms |
| search, limit 10 (8 requests) | median 222 ms |
| query embedding alone, same queries | median 181 ms, p95 245 ms |
| retrieval without embedding (PostgreSQL ×2, Qdrant collection check and search, validation, audit) | median ≈ 57 ms (paired difference) |
| candidates per search, limit 5 | 20 fetched, 20 authorized, 5 returned |

Indexing the 200 document vectors through the service took 85 s. That is setup for the
measurement, not part of a search. The top results were on topic, for example agent-access
paragraphs for "How are agent access rules granted and revoked?". With one source and one rule,
nothing was rejected. Neither the service log nor the API log contained a query or the token.

Query embedding dominates. Everything else (two short PostgreSQL transactions, one Qdrant
collection check, one search and the audit insert) is a small part of each request. No database
transaction is open while the embedding service or Qdrant is working.

## 12. Security decisions

- PostgreSQL is the only authority. Qdrant payloads are used for two things only: to say which
  chunk a hit claims to be, which is then checked; and to confirm the point matches its verified
  run. Narrowing filters are built from PostgreSQL rules and can only shrink the candidate set.
- Nothing is contacted (embedding service, Qdrant) before agent use is authorized, and nothing is
  searched without a valid vector from the collection's own space.
- Agent use is re-checked after the search. Chunk access is checked at validation time, so an
  expiry or revocation in between takes effect.
- Refusals look identical for unknown, inactive and unmapped agents.
- No raw query is stored or logged. Log lines carry outcome codes, counts and latency; the agent
  key appears only after authorization succeeds.
- No new tables, no new permissions, no change to Stage 2 authentication.

## 13. Tests

| File | What it covers |
|---|---|
| `tests/unit/test_retrieval_search.py` (35) | space keys (the API and the embedding worker agree); candidate parsing: order, ties, every tampering case, duplicates, non-finite scores; over-fetch bounds; narrowing; settings validation; heading bounds; the Qdrant `search` call and error mapping |
| `tests/integration/test_retrieval_search_api.py` (78) | over HTTP with real login and PostgreSQL, a scripted index and the real client over a mocked service: authentication; denial cases (including `super_admin`/`owner` without mapping); mapped owner, admin, coach and super_admin; expired, expiring and revoked rules; a removed mapping, before and during the search; the sensitivity ceiling; a document rule overriding a source rule; restricted content; metadata-only rules; filters not being authorization; ten tampered-candidate cases; archived, paused and superseded content; never-activated versions; chunks without a verified run or verified elsewhere; input errors; every embedding failure; collection and Qdrant failures; a slow Qdrant; a missing audit key; an audit write failure; a database failure; append-only audit; and the 20-id cap. Logs are checked for the query, the HMAC key and the service token. |
| `tests/integration/test_retrieval_pipeline.py` (4) | end to end: real extraction, chunking and indexing into local Qdrant, the real 3.8.3 service app (fake provider) and the real client. Checks that results equal the brute-force cosine ranking of the authorized chunks; a closer document of another source is never returned; narrowing; the audit row and HMAC; revocation; and re-indexing serving only the new verified run. |

Run them against the local services only:

```powershell
$env:REQUIRE_SERVICES = "1"
.\venv\Scripts\python.exe -m pytest tests/unit/test_retrieval_search.py tests/integration/test_retrieval_search_api.py tests/integration/test_retrieval_pipeline.py -q
```

## 14. Known limitations

- **One round of candidates.** The result can be shorter than `limit` when many candidates are
  rejected (§7). Raising `RETRIEVAL_CANDIDATE_MULTIPLIER` trades latency for fill.
- **One collection per request**: the configured embedding space. Content indexed only in
  another space (an older model or revision) is not searched.
- **Re-embedding the same chunking run into the same space** (not done by the current workers)
  would overwrite payloads before the new run is verified. Those chunks would be left out until
  verification, which fails closed.
- **No rate limiting** of the endpoint itself. The embedding service bounds concurrent work, and
  its "busy" answer is passed on as 503 with `Retry-After`.
- **Dense vectors only**: no keyword or hybrid search, no re-ranking, no minimum score. English only.
- The main API's `/health/readiness` does not include the embedding service. Search reports it
  per request.
- No agent can use this until an administrator activates it, maps roles and grants rules (Stage
  3.8.2). The five real agents remain inactive with no mappings or rules.
