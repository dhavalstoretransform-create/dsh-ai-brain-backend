# Stage 3.8.3 – Query Embedding Service

**Status: implemented and tested locally.** No database migration, no change to document
embeddings, no change to Qdrant collections. Retrieval against Qdrant is Stage 3.8.4.

## 1. Architecture

```
 browser ──HTTPS──▶ main API (FastAPI, no torch)            query embedding service (own process)
                    QueryEmbeddingClient ──loopback HTTP──▶  python -m app.workers.query_embedder
                      bearer token, validates every answer    loads BAAI/bge-m3 once (CPU / GPU)
```

| Piece | File | Role |
|---|---|---|
| Service app | `app/modules/query_embedding/service.py` | HTTP interface, guard, model state, one-query inference |
| Service process | `app/workers/query_embedder.py` | Settings checks, uvicorn on loopback, graceful stop |
| API client | `app/integrations/query_embedding.py` | Auth, response validation, error mapping |
| Query normaliser | `app/modules/retrieval/query.py` | One shared, idempotent normalisation (API and service) |
| Settings | `app/core/config.py` (`QUERY_EMBEDDING_*`) | Read by both processes from the same `.env` |

The main API creates the client at start-up (`app.state.query_embedding`). This opens no
connection and loads no model. Nothing calls the client yet; Stage 3.8.4 will. The API's
readiness check is unchanged.

## 2. Model compatibility with Stage 3.6 (verified)

The service reuses the Stage 3.6 code; there is no second embedding implementation.

| Property | Documents (Stage 3.6 worker) | Queries (this service) |
|---|---|---|
| Adapter | `create_embedding_provider` → `HuggingFaceLocalEmbeddingProvider` | the same factory and class |
| Model / revision | `EMBEDDING_MODEL` = `BAAI/bge-m3`, `EMBEDDING_MODEL_REVISION` = `5617a9f61b028005a4858fdac845db406aefb181` | the same settings; the loaded revision must equal the pin, or the service is not ready (`revision_mismatch`) |
| Inference call | `embed_documents(texts)` → `model.encode(..., normalize_embeddings=True)` | `embed_documents([query])`: the same call, one text |
| Pooling | CLS (`1_Pooling/config.json`: `pooling_mode_cls_token: true`), then the model's `Normalize` module | the same snapshot |
| Instruction / prefix | none | none: BGE-M3 dense retrieval uses no query instruction; the snapshot defines no prompts |
| Post-processing | `validate_vectors` then `l2_normalize` (`NORMALIZATION = "l2"`) | the same two functions |
| Dimension | 1024 (`EMBEDDING_DIMENSIONS`) | 1024; checked by the service at load and by the client on every answer |
| Qdrant | cosine on unit vectors (Stage 3.7 collection metadata: `distance=cosine`, `normalization=l2`) | unit vectors, the same space (provider, model, revision, dimensions) |

The opt-in real-model test proves this directly: for the same text, the service's query vector
and the document path's vector have cosine > 0.99999. A booking query is closer to a booking
chunk than to a tax chunk.

**Query text.** Stage 3.6 embeds a chunk as `heading path + "\n\n" + content`, after the
extraction normaliser 1.1 has cleaned it. A query has no heading, so it is embedded as itself,
after `normalize_query`. That applies the same character clean-up (`clean_text`: NFC, invisible
characters removed, Latin ligatures expanded, control characters removed), then collapses all
whitespace to single spaces and trims. Case is kept. The function is idempotent, so the client
(before sending) and the service (on receipt) agree on the text. Stage 3.8.4 should hash the same
normalised text for the retrieval audit (the Stage 3.8.2 HMAC applies NFC, which the normalised
text already is).

No incompatibility was found, and nothing in Stage 3.6 or 3.7 was changed.

## 3. Internal API

Base URL `QUERY_EMBEDDING_URL` (default `http://127.0.0.1:8090`). Errors use the main API's
shape: `{"error": {"code", "message", "request_id"}}`. Every response carries `X-Request-ID`,
taken from the client's header when it is well formed, so the two processes' logs can be joined.

| Route | Auth | Answer |
|---|---|---|
| `GET /internal/v1/health` | none | `200 {"status": "alive"}`: the process is up (nothing else is disclosed) |
| `GET /internal/v1/ready` | bearer | `200` with `status: ready`, model, revision, dimension; `503` with `status: loading` or `failed` and an error code |
| `GET /internal/v1/model` | bearer | provider, model, revision, dimension, normalization, execution, device, dtype, max_seq_length, max_query_chars, query_normalizer_version, load_ms |
| `POST /internal/v1/embeddings/query` | bearer | see below |

Request: `{"query": "How do I book a coaching session?"}`. Unknown fields are refused, so there
is no way to choose a model.

Response `200`:

```json
{
  "embedding": [0.0123, -0.0456, "... 1024 values ..."],
  "dimension": 1024,
  "provider": "huggingface_local",
  "model": "BAAI/bge-m3",
  "model_revision": "5617a9f61b028005a4858fdac845db406aefb181",
  "normalized": true,
  "normalization": "l2",
  "query_normalizer_version": "1",
  "query_chars": 33,
  "query_tokens": 11,
  "latency_ms": 205.3
}
```

| Status | Code | When |
|---|---|---|
| 401 | `not_authenticated` | token missing, malformed, wrong scheme or wrong value (checked before the body is read) |
| 403 | `permission_denied` | the peer is not a loopback address (every route, health included) |
| 413 | `request_too_large` | body over `QUERY_EMBEDDING_MAX_REQUEST_BYTES` (declared or streamed) |
| 422 | `validation_error` | not JSON, not an object, `query` missing or not a string, unknown field |
| 422 | `query_empty` | nothing left after normalisation |
| 422 | `query_too_long` | over `QUERY_EMBEDDING_MAX_QUERY_CHARS` after normalisation, or over the model's token limit |
| 429 | `service_busy` | `QUERY_EMBEDDING_MAX_PENDING` requests already admitted; `Retry-After: 1` |
| 503 | `model_unavailable` | model loading, failed to load, or stopping |
| 503 | `embedding_failed` | inference failed, or the model returned an invalid vector (NaN, infinity, zero, wrong size) |
| 504 | `embedding_timeout` | waiting plus inference took longer than `QUERY_EMBEDDING_TIMEOUT_SECONDS` |
| 500 | `internal_error` | anything unexpected (logged by type; no details returned) |

No response contains a stack trace, a path, a provider message or the submitted input.

## 4. Configuration

The model comes from the existing `EMBEDDING_*` settings, shared with the embedding worker:
`EMBEDDING_PROVIDER=huggingface_local`, `EMBEDDING_MODEL=BAAI/bge-m3`, `EMBEDDING_DIMENSIONS=1024`,
`EMBEDDING_MODEL_REVISION=5617a9f…`, plus `EMBEDDING_DEVICE`, `EMBEDDING_DTYPE`,
`EMBEDDING_CACHE_DIR`, `EMBEDDING_ALLOW_DOWNLOAD`, `EMBEDDING_CPU_THREADS` and
`EMBEDDING_MAX_SEQ_LENGTH`.

| Setting | Default | Notes |
|---|---|---|
| `QUERY_EMBEDDING_SERVICE_TOKEN` | none | shared secret, ≥ 32 characters, `SecretStr`; the service will not start without it |
| `QUERY_EMBEDDING_HOST` | `127.0.0.1` | must be `127.0.0.1`, `::1` or `localhost`; anything else is a settings error |
| `QUERY_EMBEDDING_PORT` | `8090` | 1024–65535 |
| `QUERY_EMBEDDING_URL` | `http://127.0.0.1:8090` | client side; must be plain `http` on a loopback host (no path, credentials or query) |
| `QUERY_EMBEDDING_MAX_QUERY_CHARS` | `2000` | after normalisation |
| `QUERY_EMBEDDING_MAX_REQUEST_BYTES` | `16384` | request body cap |
| `QUERY_EMBEDDING_MAX_PENDING` | `8` | requests admitted at once (one runs, the rest wait) |
| `QUERY_EMBEDDING_TIMEOUT_SECONDS` | `10` | per query in the service (waiting plus inference) |
| `QUERY_EMBEDDING_CLIENT_TIMEOUT_SECONDS` | `15` | client HTTP timeout; keep it above the service timeout |

The service refuses to start (exit code 2, with a message naming the setting) without a token,
without `EMBEDDING_PROVIDER` / `_MODEL` / `_DIMENSIONS`, or, for `huggingface_local`, without a
pinned `EMBEDDING_MODEL_REVISION`. The fake provider is accepted outside production only, for
tests.

## 5. Security

- **Loopback only.** The bind host is validated in settings, and the service checks every
  request's peer address (anything that is not loopback gets 403, even with the token). uvicorn
  runs with `proxy_headers=False`, so `X-Forwarded-For` cannot make a remote peer look local.
  The test suite confirms the port is not reachable on the machine's LAN address.
- **Authentication.** A bearer token on every route except liveness, compared with
  `hmac.compare_digest`. It is checked in an ASGI guard before routing and before the body is
  read, so an unauthenticated caller cannot learn whether a body is valid. Failures are logged as
  `query_embedding.auth_failed reason=missing|invalid`, never with the presented value.
- **Fail closed.** No token means the service will not start; a client without a token sends
  nothing and reports 503. The client refuses any answer whose model, revision, dimension or
  normalisation differs from the API's own `EMBEDDING_*` settings.
- **Secrets.** Read from the environment only, as `SecretStr` (masked in `repr`). Settings
  errors never echo values (`hide_input_in_errors`). `Settings.sensitive_values()` now includes
  the service token and the Stage 3.8.2 HMAC keys (they were missing), so the log filter scrubs
  them from every line. The client sets `trust_env=False`: the token is never routed through an
  environment proxy.
- **No raw queries in logs.** The service logs `outcome`, `chars` and `latency_ms`; the client
  logs outcome codes and HTTP status. Tests send a recognisable query and token and assert that
  neither appears in either process's logs. uvicorn's access log is off.
- **Input limits.** A body cap (declared or streamed), a strict schema (no extra fields, strict
  string), a length cap after normalisation, and the model's token limit. Nothing is truncated
  silently.
- **No public surface.** No OpenAPI, `/docs` or `/redoc`; no `Server` or `Date` headers;
  security headers on every response.

## 6. Start-up, readiness and shutdown

1. The process validates settings, then uvicorn binds the loopback port. Liveness answers at once.
2. The model loads in a background task. The service then checks that the loaded model, revision
   and dimension are the configured ones, and embeds one fixed warm-up query (which also checks
   the output). Only then does `/ready` return 200.
3. A load failure (`model_not_cached`, `model_not_found`, `provider_out_of_memory`,
   `revision_mismatch`, `model_load_failed`, ...) leaves the process up and alive, but `/ready`
   returns 503 `failed` with that code, and queries get 503 `model_unavailable`. Restart the
   service after fixing the cause; it does not retry by itself.
4. On Ctrl+C or SIGTERM (or CTRL_BREAK on Windows), uvicorn stops accepting connections, waits
   for running requests (at most the query timeout plus 5 s), cancels a load still in progress,
   waits for a running inference, logs `query_embedding.stopped`, and exits. As usual for
   uvicorn, the exit status is the signal's own one (3 for CTRL_BREAK on Windows) after a clean stop.

The model is loaded once per process and never reloaded. Run exactly one service process per
machine (uvicorn `workers=1`), because each extra process would load another copy of the model.

## 7. Concurrency and timeouts

- One inference at a time (an `asyncio.Lock` around the provider; the provider's own thread lock
  remains). Requests wait without blocking the event loop.
- At most `QUERY_EMBEDDING_MAX_PENDING` requests are admitted; more get 429 at once, so the queue
  and memory stay bounded. uvicorn's `limit_concurrency` (2 × pending + 8) also caps open
  connections.
- On timeout the caller gets 504 and the provider's cancel flag is set. The forward pass already
  running in its thread finishes (PyTorch cannot interrupt one); for one query that is at most
  one pass (≈ 0.2–0.9 s measured).

## 8. Measured performance (this machine)

Environment: Windows 10, Intel CPU (family 6 model 167, 12 logical cores; torch uses 6 threads),
**no GPU** (`torch 2.16.0+cpu`; `EMBEDDING_DEVICE=auto` resolves to `cpu`), float32,
sentence-transformers 6.3.0, model from the local cache (offline). The Stage 3.6 workers were
running, idle, on the same machine during the measurements.

| Measurement | Result |
|---|---|
| process start → liveness | 1.4 s |
| process start → ready (load + warm-up) | 8.6–9.3 s (in-process test: 11.0 s) |
| memory (working set) after load | ≈ 1.94 GB; 1.98 GB after the load test |
| short query, 11 tokens: median / p95 (30 round trips through the client) | 212–243 ms / 261–315 ms |
| medium query, 41 tokens | 192–198 ms / 203–224 ms |
| long query, 278 tokens | 706 ms / 752–880 ms |
| 8 concurrent queries (= max pending) | all served, 1.16–1.21 s wall (serialised) |
| 16 concurrent queries | 9 served, 7 refused at once with `service_busy` |
| graceful stop | 0.4–0.5 s |

Ranges are from two runs. On this CPU, very short queries were consistently no faster than
40-token ones; latency grows clearly only for long queries. A CUDA GPU (`EMBEDDING_DEVICE=cuda`
or `auto`) would serve from the GPU; this was not measured because none is available.

## 9. Running it

```powershell
# .env: EMBEDDING_* as for the embedding worker, plus QUERY_EMBEDDING_SERVICE_TOKEN=<random 48 chars>
.\venv\Scripts\python.exe -m app.workers.query_embedder
# in another terminal: the API reads the same .env (same token, URL and EMBEDDING_* values)
uvicorn app.main:app --reload --port 8000
```

Check it by hand (PowerShell):

```powershell
$h = @{ Authorization = "Bearer $env:QUERY_EMBEDDING_SERVICE_TOKEN" }
Invoke-RestMethod http://127.0.0.1:8090/internal/v1/ready -Headers $h
Invoke-RestMethod http://127.0.0.1:8090/internal/v1/embeddings/query -Method Post -Headers $h `
  -ContentType application/json -Body '{"query": "How do I book a coaching session?"}'
```

## 10. Tests

| File | What it covers |
|---|---|
| `tests/unit/test_query_embedding_service.py` (75) | contract, normalisation, validation, size limits, auth (8 bad credential forms, auth before body), non-loopback and forwarded-header peers, IPv6 loopback, single load and warm-up, loading / failed states, revision mismatch, timeout, invalid model output, safe provider errors, bounded admission, one inference at a time, shutdown during load, settings validation, secret scrubbing, no query or token in logs |
| `tests/unit/test_query_embedding_client.py` (40) | valid answer, token and request id sent, normalised query sent, 17 invalid answers refused (dimension, NaN, infinity, zero, not unit, not float32, non-numeric, model or revision mismatch, not JSON, ...), error mapping, timeout and connection errors, no token means nothing sent, local query checks, readiness, no query or token in logs |
| `tests/integration/test_query_embedding_process.py` (6) | the real process with the API client, model / dimension / token mismatches refused, graceful stop order, not reachable on a LAN address, refuses to start unsafely, the API process imports no torch / transformers / sentence-transformers even when configured for BGE-M3 |
| `tests/integration/test_query_embedding_model.py` (1, opt-in) | real BGE-M3: pinned revision, 1024 finite unit values, repeatable, equal to the document path, retrieval sanity, latency |

```powershell
pytest tests/unit/test_query_embedding_service.py tests/unit/test_query_embedding_client.py tests/integration/test_query_embedding_process.py
$env:RUN_MODEL_TESTS="1"; $env:MODEL_TEST_OFFLINE="1"; pytest tests/integration/test_query_embedding_model.py -s
```

## 11. Limitations

- One process and one inference at a time: throughput on this CPU is about 5 short queries per
  second. Several services would each need their own copy of the model in memory.
- Plain HTTP on loopback with a shared token. A service on another host would need TLS and a
  different authentication design; settings refuse a non-loopback URL for now.
- A failed load is not retried automatically: restart the process (or let a supervisor do it).
- An inference already running cannot be interrupted; a timeout frees the caller, not the CPU.
- Query language is not detected (English-only platform): any text is embedded as given.
- The API's readiness check does not include the service yet; Stage 3.8.4 decides that together
  with the retrieval endpoints.
