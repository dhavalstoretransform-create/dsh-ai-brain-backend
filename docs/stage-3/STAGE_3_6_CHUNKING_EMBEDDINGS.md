# Stage 3.6 – Intelligent Chunking and Embedding Generation

Stage 3.6 turns the successful extraction of an approved document version into:
- **chunks**: structure-aware pieces of text, versioned per chunking configuration, with full
  provenance;
- **embeddings**: one validated, L2-normalised vector per chunk, stored per embedding space
  (provider, model, revision, dimensions, input format), ready for Stage 3.7 to index.

The first real provider is **Hugging Face Local**: the free, open-source model
[`BAAI/bge-m3`](https://huggingface.co/BAAI/bge-m3) (MIT licence), run on the worker's own CPU or
GPU with sentence-transformers. **Only its dense 1024-dimension embeddings are used.** Sparse
vectors, ColBERT multi-vectors and Qdrant indexing are out of scope. No API key is needed, and no
document text leaves the machine.

Stage 3.6 does **not** write to Qdrant, create collections or points, index, search, rerank,
summarise, approve or activate anything. It never changes a version's lifecycle status or
approval, and no embedding work runs inside a FastAPI request handler.

Branch: `stage-3.6-chunking-embeddings`, created from the reviewed Stage 3.5 commit `22fb6b6`.
Nothing in this stage is committed, pushed or applied to Neon yet.

### Decisions taken with the owner before implementation

| Question | Decision |
|---|---|
| Embedding provider | Provider-independent interface, a deterministic **fake** provider for tests, and (owner request after the first review) **`huggingface_local`** with `BAAI/bge-m3`, dense only. Hosted inference, OpenAI, Voyage and other local models can be added later through the same factory; none is implemented now. |
| Tokenizer | `CHUNK_TOKENIZER=auto`: the embedding model's own tokenizer for `huggingface_local`, otherwise tiktoken `cl100k_base` (bundled, no download). |
| Vector storage | PostgreSQL binary column (`bytea`, packed float32), not JSONB and not Qdrant. |
| Website pages | Only document versions are chunked for now. Crawled pages have no version or approval lifecycle yet (see limitations). |
| Workers | The Stage 3.5 claim/lease/heartbeat/retry code moved into a shared base that all three workers use. |

## 1. Architecture

```
approved version ──► extraction (3.5) ──► chunking job ──► ChunkingWorker ──► chunking run + chunks
                                                         (embed=true)  │
                                                                       ▼
                                          embedding job ──► EmbeddingWorker ──► embedding run + vectors
                                                                                      │
                                                                     Stage 3.7 reads ─┘ (not built)
```

* API routes only create jobs and audit rows. Chunking runs in `python -m app.workers.chunker`,
  embedding in `python -m app.workers.embedder`. Both are separate processes that claim jobs
  from the existing `ingestion_jobs` table.
* No Redis or Celery. The PostgreSQL job queue from Stage 3.5 (`FOR UPDATE SKIP LOCKED`,
  leases, heartbeats, fenced commits, retry with backoff) already serves every need here.

### Modules

| Path | Purpose |
|---|---|
| `app/modules/ingestion/worker.py` | **New shared base** `LeasedJobWorker`: claim, lease, heartbeat, fencing (`_checkpoint`), failure with retry and backoff. Moved out of the extraction worker and reused unchanged by all three workers. |
| `app/modules/ingestion/control.py` | **New shared job-control helpers** (permission check, one-active-job guard, get/list/events, start/cancel/retry with audit). Used by the chunking and embedding services. |
| `app/modules/chunking/` | Tokenizer, configuration, sentence splitter, `StructureChunker`, run model, service, schemas, worker. |
| `app/modules/embeddings/` | Vector validation and storage format, generation (batching, rate limit, retries), run and vector models, service, worker. |
| `app/integrations/llm/` | `EmbeddingProvider` protocol, `FakeEmbeddingProvider`, `HuggingFaceLocalEmbeddingProvider` (`huggingface_local.py`), and the single factory `create_embedding_provider(settings)` with its provider registry. |
| `app/api/v1/endpoints/knowledge_chunking.py` | HTTP routes (section 10). |
| `app/workers/chunker.py`, `app/workers/embedder.py` | Worker processes (`--once` for a single job). |

### Reused, not duplicated

* The ingestion job table, its status machine and its events (Stage 3.1 and 3.5).
* The Stage 3.5 eligibility check `check_version_eligible` (source active, document not
  archived, version approved and not superseded).
* Verified storage reads: `load_verified` now serves both the Stage 3.5 download route and the
  chunking worker (size and SHA-256 checked before any byte is used).
* The Stage 3.5 normaliser's own rendering (`_render`, `_heading_levels`), so the chunker
  rebuilds exactly the stored normalised text.
* Existing authentication, RBAC (`knowledge.manage`), KMS audit log and structured logging.

## 2. Chunking strategy (`structure_recursive`, version 1.0)

The input is the structured section list of a successful extraction (headings with levels,
paragraphs, list items, tables with rows, quotes, preformatted text, PDF page numbers) plus its
normalised text. HTML, PDF, DOCX and TXT all arrive in this one shape, so one algorithm serves
every format and produces one output structure.

1. **Blocks.** The normalised text is rebuilt from the sections with the normaliser's
   rendering. Each block records its character range, its heading path (the stack of enclosing
   headings) and its PDF page.
   * If the rebuilt text equals the stored text, chunk offsets are exact positions in the stored
     normalised text.
   * If not, offsets are left empty (`offsets_unavailable`); they are never guessed.
2. **TXT headings.** Plain text has no markup, so a short, single-line, title-like paragraph
   followed by a paragraph is treated as a heading: Markdown `#`, numbered (`1.2 Next steps`),
   ALL CAPS or Title Case. Lines ending in sentence punctuation never qualify. The line keeps its
   plain rendering, so offsets stay exact.
3. **Sections.** Consecutive blocks under the same heading path form a section. A chunk never
   spans two unrelated sections.
4. **Recursive splitting.** A block that does not fit `max_tokens` is split at the most
   meaningful boundary available:
   1. table rows, list lines or code lines;
   2. sentences (abbreviations such as `Dr.`, `e.g.`, `a.m.` and decimals such as `3.5` are not
      boundaries);
   3. as a last resort, token boundaries. Every range is re-counted, so a range never exceeds
      the limit, even with multi-byte characters.
5. **Packing.** Pieces are packed in order up to `target_tokens`, never above `max_tokens`.
   * A chunk still below `min_tokens` takes the next piece if it fits `max_tokens`.
   * A PDF page change closes a chunk that has already reached `min_tokens`.
6. **Merging.** A chunk below `min_tokens` is merged with its neighbour when they belong to a
   related section (same top-level heading) and the result fits `max_tokens`. The merged chunk
   keeps the common heading path and records every original path in `merged_sections`.
7. **Overlap.** Consecutive chunks of the same section share whole sentences from the end of
   the previous chunk.
   * The overlap is at most `overlap_tokens` and at most `max_overlap_ratio` of the chunk.
   * It never crosses sections, never applies to tables, and never uses part of a sentence (if
     one sentence exceeds the budget, there is no overlap).
8. **Tables.** A chunk that starts inside a table repeats the table's header row, so every
   chunk is readable on its own. If a single row only fits without the header, the header is
   left out rather than breaking the `max_tokens` limit.
9. **Exact re-count.** Every chunk is counted again after assembly. A chunk over `max_tokens`
   (joins can add tokens) is halved until it fits.
10. **Parents.** A section split into several chunks also gets one parent chunk (type
    `section`) holding the whole section, when it fits `parent_max_tokens`. Its children point
    to it through `parent_chunk_id`. Parents give Stage 3.7 retrieval more context; they are
    never embedded.

The algorithm is deterministic: the same input and configuration always produce identical
chunks (tested).

### Chunk types

| Type | Content | Embedded |
|---|---|---|
| `text` | paragraphs, quotes, or mixed blocks | yes |
| `list` | list items only | yes |
| `table` | table rows only (header repeated) | yes |
| `code` | preformatted text only | yes |
| `section` | parent chunk: a whole section | no |

## 3. Tokenizer

Chunk sizes must be counted with the tokenizer of the model that will embed them, otherwise a
chunk can fit the chunker's limit and still exceed the model's. `CHUNK_TOKENIZER` selects it:

| Value | Tokenizer |
|---|---|
| `auto` (default) | `huggingface/<EMBEDDING_MODEL>[@<EMBEDDING_MODEL_REVISION>]` when the provider is `huggingface_local`, otherwise `tiktoken/cl100k_base` |
| `tiktoken/cl100k_base` | tiktoken 0.14.0 (MIT), vocabulary bundled |
| `huggingface/<repo>[@<revision>]` | the repository's `tokenizer.json`, run with the `tokenizers` library |

* **Real counts.** Counts are real tokens, never character estimates. Chunk counts exclude the
  model's special tokens (`<s>`, `</s>`); the embedding worker counts again with the model itself,
  specials included (for BGE-M3 exactly chunk tokens + 2, tested against the real model).
* **tiktoken needs no download.** The vocabulary is bundled at
  `app/modules/chunking/data/cl100k_base.tiktoken` and verified against tiktoken's published
  SHA-256 (`223921b7…b2a7`) before use. `.gitattributes` marks it binary.
* **Hugging Face tokenizers fetch one file.** The chunking worker downloads only
  `tokenizer.json` (17 MB for BGE-M3) with `hf_hub_download`, into the same cache as the model,
  once per process. Truncation and padding are switched off. With `EMBEDDING_ALLOW_DOWNLOAD=false`
  it must already be cached; a missing file fails with `tokenizer_unavailable` (retried only when
  downloads are allowed). The chunking worker does not need torch.
* **Untrusted text cannot inject control tokens.** Special-token strings such as
  `<|endoftext|>` or `</s>` inside a document are counted as ordinary text.
* **Part of the configuration.** The tokenizer name is a field of `ChunkingConfig` and so of the
  configuration hash. Changing model, revision or tokenizer produces a new chunking run; existing
  `cl100k_base` hashes are unchanged.

## 4. Configuration and versioning

| Setting | Default | Meaning |
|---|---|---|
| `CHUNK_TARGET_TOKENS` | 500 | preferred chunk size |
| `CHUNK_MAX_TOKENS` | 700 | hard limit for embeddable chunks |
| `CHUNK_MIN_TOKENS` | 100 | smaller chunks are merged when possible |
| `CHUNK_OVERLAP_TOKENS` | 75 | sentence-aligned overlap budget |
| `CHUNK_MAX_OVERLAP_RATIO` | 0.2 | overlap never exceeds this share of a chunk |
| `CHUNK_PARENT_MAX_TOKENS` | 2000 | parent chunk size limit; `0` turns parents off |
| `CHUNK_MAX_CHUNKS_PER_VERSION` | 5000 | safety limit; a larger result fails with `too_many_chunks` |
| `CHUNK_TOKENIZER` | `auto` | see section 3 |

* **Validation.** Settings are checked at start-up: `min < target ≤ max`, `overlap < min`,
  `overlap ≤ max × ratio`, and `parent` either 0 or greater than `max`. `ChunkingConfig` checks
  the same rules again.
* **Snapshot on the job.** A chunking job stores the full configuration snapshot when it is
  requested, so a settings change while the job is queued cannot alter it.
* **Configuration hash.** SHA-256 of the canonical JSON of every setting plus strategy,
  strategy version, tokenizer and embedding-input version. `max_chunks` is excluded, because
  changing a safety limit must not re-chunk anything.
* **Version bumps.** Bump `STRATEGY_VERSION` when the algorithm's output changes, and
  `EMBEDDING_INPUT_VERSION` when the text sent to the model is assembled differently. A queued
  job whose strategy or snapshot no longer matches fails with `strategy_changed` instead of
  silently producing different output.

## 5. Chunk history and idempotency

* **One run per extraction and configuration.** A chunking run is the result of one extraction
  chunked with one configuration hash (unique constraint).
* **Re-chunking reuses.** Chunking the same extraction with the same hash completes the job
  with the existing run (`reused: true`, audit `chunking.reused`). No duplicates are created.
* **Changes add a new run.** A new configuration, strategy version or extraction creates a new
  run. The previous run becomes `superseded`; exactly one run per version is `current`
  (partial unique index).
* **Going back reactivates.** Requesting an older configuration again reactivates its run
  instead of chunking again.
* **History is immutable.** Database triggers refuse:
  * deleting a run;
  * changing a run in any way except its status;
  * changing a chunk's content, hash, run, type, parent, pages or metadata.

  The Stage 3.1 chunk deletion rules are unchanged.
* **Concurrency.** Two workers finishing the same result race on the unique constraint. The
  loser completes its job with the winner's run.

## 6. Provenance

| Recorded on | Fields |
|---|---|
| Chunking run | source, document, version, extraction (and through it the source URL, input SHA-256, extractor, engine and normaliser versions), job, strategy and version, tokenizer, full configuration and hash, counts, total tokens, whether offsets are reliable, warnings, duration |
| Chunk | run, version, document, index, type, parent, content and SHA-256, exact token count, character offsets in the normalised text, PDF page range, heading path, section index, part *n* of *m*, overlap tokens, `merged_sections`, `table_header_repeated` |
| Embedding run | chunking run, version, job, provider, model, **model revision** (resolved commit), **tokenizer**, dimensions, **normalisation** (`l2`), space key, input version, counts (embedded / reused), input and provider tokens, requests, retries, failed batches, estimated cost and the price used, duration, and usage details (execution `local`, device, dtype, threads, torch version, model load time, inference time) |
| Vector | embedding run, chunking run, chunk, space key, dimensions, SHA-256 of the exact input text, SHA-256 of the vector bytes, whether it was reused |

Composite foreign keys keep every row inside its own version and run:
* a run can only point at an extraction of its own version;
* a chunk can only belong to a run of its own version;
* a parent must be in the same run;
* a vector must belong to a chunk of the same chunking run.

## 7. Embedding generation

### Provider interface (`app/integrations/llm/base.py`)

```python
class EmbeddingProvider(Protocol):
    # get_model_info: provider, model, revision, dimensions, limits, tokenizer, execution, details
    def get_model_info(self) -> EmbeddingModelInfo: ...
    def get_dimensions(self) -> int: ...
    def get_token_limit(self) -> int: ...
    def get_supported_input_types(self) -> tuple[InputType, ...]: ...
    async def load(self) -> None: ...  # idempotent; heavy set-up happens here
    def count_tokens(self, texts) -> list[int]: ...  # with the model's own tokenizer
    async def embed_documents(self, texts, *, input_type="document") -> EmbeddingResult: ...
```

* Business code depends only on this protocol; nothing outside `app/integrations/llm/` knows
  about BGE-M3, sentence-transformers or torch.
* One factory (`create_embedding_provider`) turns `EMBEDDING_PROVIDER` into an adapter through a
  small registry (`huggingface_local`, `fake`). Building an adapter is cheap and never loads a
  model.
* Adapter errors are `EmbeddingProviderError(code, message, retryable, retry_after)`.
* **Adding a provider later** (Hugging Face hosted inference, OpenAI, Voyage, another local
  model): write an adapter in `app/integrations/llm/`, register a builder, add the name to the
  `EMBEDDING_PROVIDER` choices, configure model, dimensions and (for remote providers)
  `EMBEDDING_API_KEY`. A remote adapter reports `execution="remote"`. Workers, storage and the API
  do not change, and a new provider or model gets its own embedding space.

### Hugging Face Local (`huggingface_local`)

| Requirement | How it is met |
|---|---|
| Weights from Hugging Face on first use, cached | `snapshot_download` into the Hugging Face cache (or `EMBEDDING_CACHE_DIR`) on the worker's first embedding job. Later loads are offline from the cache. |
| Never at application start-up | The API never imports torch or sentence-transformers. The embedding worker builds the adapter lazily and calls `load()` inside its first job, under the job's heartbeat. |
| Local CPU or GPU | `EMBEDDING_DEVICE=auto` picks `cuda`, then `mps`, then `cpu`. An explicit device that is not available fails with `device_unavailable`. |
| No API key, no external inference | The model runs in the worker process. The only network traffic is the one-off download from the Hugging Face Hub (telemetry off: `HF_HUB_DISABLE_TELEMETRY=1`); document text is never sent anywhere. |
| Only what is needed is downloaded | Allow list: config JSON files, `sentencepiece.bpe.model`, `*.safetensors` or `pytorch_model.bin`, pooling and normalise modules. Skipped: `onnx/` (2.3 GB), OpenVINO, `colbert_linear.pt`, `sparse_linear.pt`. |
| No remote code | `trust_remote_code=False`. BGE-M3 publishes only `pytorch_model.bin`; transformers loads it with torch's weights-only unpickler, so no pickled code runs. |
| Model's own tokenizer | `count_tokens` uses `model.tokenizer` (no truncation); input tokens on the run come from it. |
| Exactly 1024 dimensions | Checked when the model loads (`model_dimension_mismatch`, permanent) and again for every vector by the generic validation. |
| Batches and memory limits | One provider call holds up to `EMBEDDING_BATCH_SIZE` texts. Inside it, texts are sorted by length and grouped into forward passes of at most `EMBEDDING_LOCAL_BATCH_SIZE` texts and `EMBEDDING_LOCAL_MAX_BATCH_TOKENS` padded tokens (texts × longest). Results go back in the original order. |
| Out of memory | A pass that runs out of memory is split in half and retried, down to one text. One text that still does not fit fails with `provider_out_of_memory` (permanent: lower the limits). |
| Never truncated | An input longer than `EMBEDDING_MAX_SEQ_LENGTH` fails with `input_too_long` instead of being silently cut. |
| Cancellation and timeouts | Inference runs in a worker thread; a timeout or cancellation stops it between forward passes. A lock serialises inference within the process. |
| Pinned weights | The resolved snapshot commit is the model revision recorded on the run and part of the space key. Production requires `EMBEDDING_MODEL_REVISION`. |

Error codes: `provider_dependency_missing` (worker requirements not installed), `model_not_cached`
(offline and not in the cache), `model_not_found` (unknown or gated repository or revision),
`model_download_failed` (network; retried), `model_load_failed`, `device_unavailable`,
`provider_out_of_memory`, `inference_failed`, `input_too_long`, `model_dimension_mismatch`,
`token_count_failed`.

#### Settings

| Setting | Default | Meaning |
|---|---|---|
| `EMBEDDING_PROVIDER` | empty | `huggingface_local`, `fake` (not in production), or empty (embedding jobs fail with `embedding_not_configured`) |
| `EMBEDDING_MODEL` | empty | `BAAI/bge-m3` |
| `EMBEDDING_DIMENSIONS` | empty | `1024` |
| `EMBEDDING_MODEL_REVISION` | empty | commit hash; required in production (`5617a9f61b028005a4858fdac845db406aefb181` was tested) |
| `EMBEDDING_DEVICE` | `auto` | `auto`, `cpu`, `cuda`, `cuda:N`, `mps` |
| `EMBEDDING_DTYPE` | `float32` | `float16` / `bfloat16` on GPU only (refused with `cpu`) |
| `EMBEDDING_CACHE_DIR` | empty | Hugging Face cache by default |
| `EMBEDDING_ALLOW_DOWNLOAD` | `true` | `false` = offline, cache only |
| `EMBEDDING_LOCAL_BATCH_SIZE` | 8 | texts per forward pass |
| `EMBEDDING_LOCAL_MAX_BATCH_TOKENS` | 8192 | padded tokens per forward pass (must be ≥ max sequence length) |
| `EMBEDDING_MAX_SEQ_LENGTH` | 1024 | longest accepted input (must be > `CHUNK_MAX_TOKENS`; the model allows 8192) |
| `EMBEDDING_CPU_THREADS` | empty | torch's default (half the logical CPUs) |
| `EMBEDDING_GPU_MEMORY_FRACTION` | empty | share of GPU memory this process may use |

#### Model size, memory and speed

| Fact | Value |
|---|---|
| Parameters | ~568 M (XLM-RoBERTa large, 24 layers, hidden size 1024, 250k vocabulary) |
| Download | ~2.3 GB (`pytorch_model.bin` 2.27 GB + tokenizer 22 MB); cache on disk 2.2 GB |
| Pooling | CLS token, then normalisation (sentence-transformers pipeline) |
| Languages | 100+; multilingual similarity tested (English/French) |
| Max input | 8192 tokens (limited here by `EMBEDDING_MAX_SEQ_LENGTH`) |

Measured on the development machine (Windows, 12 logical CPUs, 16 GB RAM, **no GPU**, torch
2.16 CPU, 6 threads, float32), with ~465-token chunks:

| Measurement | Result |
|---|---|
| Load from cache | 7–8 s (first run: download time on top) |
| Throughput, local batch 8 / 8192 tokens | 1.02 s per chunk, ~450 tokens/s |
| Throughput, local batch 16 / 16384 tokens | 0.98 s per chunk, ~470 tokens/s |
| Process memory (peak working set) | 0.8 GB after load, **~2.1–2.3 GB** while embedding |

Rules of thumb:
* **CPU:** plan for 3 GB of RAM per embedding worker and about 1 s per 500-token chunk (a
  1,000-chunk document takes around 15–20 minutes). Larger local batches barely help on CPU; more
  physical cores do. Set `EMBEDDING_REQUEST_TIMEOUT_SECONDS` to a few minutes (e.g. 600) and
  `EMBEDDING_BATCH_SIZE` to about 16, so one provider call stays well inside the timeout.
* **GPU (CUDA):** use `EMBEDDING_DTYPE=float16` (or `bfloat16`): about 1.2 GB of weights in GPU
  memory plus activations, which grow with `EMBEDDING_LOCAL_MAX_BATCH_TOKENS`. Expect tens of
  chunks per second on a modern GPU (not measured here). Raise the local batch limits for speed;
  lower them, or set `EMBEDDING_GPU_MEMORY_FRACTION`, when the GPU is shared.
* **Apple silicon:** `mps` works with float32; it is not tested here.
* Memory grows with padded tokens, not with document size, because each forward pass is bounded.

#### Deployment considerations

* **Separate requirements.** The API keeps `requirements.txt` (no torch). Embedding workers
  install `requirements-embeddings-local.txt` (sentence-transformers 6.3.0, torch 2.16.0,
  transformers 5.27.1, tokenizers, huggingface_hub). On Linux servers without a GPU, install the
  CPU-only torch wheel (`--index-url https://download.pytorch.org/whl/cpu`) to avoid ~2 GB of CUDA
  libraries. Chunking workers need only `tokenizers` and `huggingface_hub`.
* **Persistent cache.** Mount `EMBEDDING_CACHE_DIR` on a persistent volume, so containers do not
  download 2.3 GB on every start.
* **Production is offline and pinned.** Pre-download the model once (for example run one
  embedding job, or `huggingface_hub.snapshot_download` with the same revision), then set
  `EMBEDDING_ALLOW_DOWNLOAD=false` and `EMBEDDING_MODEL_REVISION`. Workers then never contact
  the Hub, and an uncached model fails clearly with `model_not_cached`.
* **One model per worker process.** The adapter is built once per process and the model loaded
  once, then reused for every job. Several workers on one machine each hold their own copy
  (~2.3 GB each on CPU); scale with care.
* **Windows.** Without Developer Mode the Hugging Face cache cannot use symlinks; it still works
  but uses more disk space (a warning is printed).
* **Licence.** BGE-M3 is MIT-licensed; no usage fee.

### The fake provider

* Each vector is derived from the SHA-256 of the input text (unit length), so identical text
  always gives the identical vector. There is no network and no key. It counts tokens with
  `cl100k_base`.
* It carries no meaning and must never be used for real retrieval. Settings validation and the
  factory both refuse it in production. All automated tests use it or a scripted stand-in model.

### What is sent to the model (`EMBEDDING_INPUT_VERSION` 1)

The chunk's heading path joined with ` > `, a blank line, then the chunk text (for example
`Guide > Pricing\n\nBasic costs…`). This gives each chunk its context. The exact input's
SHA-256 is stored with the vector, so the input is reproducible.

### Batching, rate limits, retries, timeouts

| Concern | Behaviour |
|---|---|
| Batching | Texts per request: the stricter of `EMBEDDING_BATCH_SIZE` and the model's limit. Tokens per request: the stricter of `EMBEDDING_BATCH_MAX_TOKENS` and the model's limit. A single chunk above the model's input limit fails permanently (`input_too_long`). |
| Rate limits | A sliding one-minute window per worker process over `EMBEDDING_REQUESTS_PER_MINUTE` and `EMBEDDING_TOKENS_PER_MINUTE`. With several workers, divide the limits by the number of workers. |
| Retries in the job | Transient errors (rate limit, timeout, 5xx) are retried up to `EMBEDDING_MAX_ATTEMPTS` per batch, with exponential backoff and jitter, honouring the provider's `retry_after`. Permanent errors (authentication, bad request, unknown model) stop at once. |
| Retries after the job | If a batch still fails after its attempts, the job itself is rescheduled with the shared worker backoff (up to `max_retries`). |
| Timeouts | Each request is limited to `EMBEDDING_REQUEST_TIMEOUT_SECONDS`; a timeout counts as transient. |
| Partial results | None. A run is stored only when every chunk has a valid vector. |

### Vector validation

Every response is validated before anything is accepted. A malformed response fails the job at
once, is never retried, and stores nothing:

| Problem | Error code |
|---|---|
| wrong number of vectors | `vector_count_mismatch` |
| wrong number of dimensions | `vector_dimension_mismatch` |
| a value that is not a number (booleans included) | `vector_not_numeric` |
| NaN, ±infinity, or a value outside the float32 range | `vector_not_finite` |
| an all-zero vector (no direction, breaks cosine similarity) | `vector_all_zero` |

### Normalisation

After validation, every vector is **L2-normalised** by the generator (`vectors.NORMALIZATION =
"l2"`), whatever the provider returns. BGE-M3 already normalises, so this changes nothing for it,
but it keeps every space consistent: cosine similarity equals the dot product. The strategy is
stored on each run (`normalization`, database check `IN ('l2')`).

### Embedding spaces: models are never mixed

`space_key = provider:model[:revision]:dimensions:in<input version>` (model lower-cased,
revision shortened to 12 characters), for example
`huggingface_local:baai/bge-m3:5617a9f61b02:1024:in1` or `fake:fake-embedding-v1:256:in1`.
New model weights therefore form a new space and are never mixed with old vectors.

* An embedding run belongs to exactly one space. A different model or a different dimension
  count is a different space with its own run, and it never replaces another space's run.
* There is one current run per version and space.
* Vector reuse only looks inside the same space and dimension count.
* The database checks that every vector is exactly `dimensions × 4` bytes.

### Idempotency and reuse

* **Same chunking run, same space.** Embedding again completes the job with the existing run
  (`embedding.reused`) and makes no provider call.
* **Identical inputs elsewhere.** Vectors already computed in the same space for identical
  input (same input SHA-256, each verified against its own vector checksum) are copied
  (`reused = true`). Only the remaining chunks go to the provider. For example, re-chunking
  that changes only the parent setting re-embeds nothing (tested).
* **Chunk integrity.** Every chunk's content is checked against its stored SHA-256 before
  embedding. A mismatch fails the job and is audited (`embedding.chunk_integrity_failed`).
* **Superseded runs are never embedded.** A chunking run that has been superseded is refused,
  both when the job is requested (409) and when the worker starts (`chunking_run_superseded`).

## 8. Vector storage (designed for Stage 3.7)

Vectors are stored in `knowledge_chunk_embeddings.vector` as `bytea`: packed little-endian
float32, 4 bytes per dimension.

* **Why not JSONB.** A 1536-dimension vector takes about 6 KB this way, against 25–30 KB as JSON
  text. Binary also has no float parsing, rounds exactly to what Qdrant stores (float32), and a
  length check enforces the dimensions.
* **Why not Qdrant yet.** Out of scope for Stage 3.6.

### What Stage 3.7 needs to do

1. Read the version's `current` embedding run for the chosen space, then its vectors (unpack
   with `app.modules.embeddings.vectors.unpack`, verify `vector_sha256`).
2. Join each vector to its chunk (content, heading path, pages, parent) and the run's
   provenance (source, document, version) for point payloads and access-control filters.
3. Write points and record `qdrant_collection` / `qdrant_point_id` / `indexed_at` on the chunks.
   These columns exist since Stage 3.1 and are deliberately left untouched here.
4. Use one Qdrant collection per space key, so vectors of different models are never mixed.

## 9. Cost tracking and limits

* `EMBEDDING_MAX_TOKENS_PER_JOB` (default 2,000,000) is checked **before the first provider
  request**. A larger job fails with `token_budget_exceeded` and costs nothing.
* `EMBEDDING_PRICE_PER_MILLION_TOKENS` (USD, optional) gives an estimate, stored on the run
  together with the price used.
* `EMBEDDING_MAX_COST_PER_JOB` (USD, optional) refuses jobs above it (`cost_budget_exceeded`).
  If a cost limit is set without a price, jobs fail with `cost_limit_without_price`: a cost is
  never guessed.
* A local model costs nothing per token; leave the price empty. The token budget still limits
  how much worker time one job may use.
* Each run records input tokens (counted locally), provider-reported tokens when available,
  requests, retries and failed batches. Reused vectors cost nothing and are counted separately.

## 10. API endpoints

Every route requires `knowledge.manage` (admin and owner roles). Read-only roles get 403 and
anonymous callers 401. Bodies are strict (unknown fields give 422). Responses never contain
vectors, storage keys, worker ids or leases.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/knowledge/documents/{doc}/versions/{ver}/chunking-jobs` | request chunking of the latest successful extraction. Body `{start, priority, embed}`. 409: no successful extraction, version not eligible, or a chunking job already active. |
| GET | `/api/v1/knowledge/chunking-jobs` | list (filters: `status`, `source_id`, `version_id`, paging) |
| GET | `/api/v1/knowledge/chunking-jobs/{id}` and `…/events` | one job; its status history |
| POST | `/api/v1/knowledge/chunking-jobs/{id}/{start\|cancel\|retry}` | job actions (audited on the job) |
| GET | `/api/v1/knowledge/chunking-runs` | list runs (filters: `source_id`, `document_id`, `version_id`, `status`) |
| GET | `/api/v1/knowledge/chunking-runs/{id}` and `…/chunks` | one run; its chunks, paged and in order |
| POST | `/api/v1/knowledge/chunking-runs/{id}/embedding-jobs` | request embedding of a current run. 409: run superseded, version not eligible, no provider configured, or an embedding job already active. |
| GET / POST | `/api/v1/knowledge/embedding-jobs`, `…/{id}`, `…/{id}/events`, `…/{id}/{action}` | same as chunking jobs |
| GET | `/api/v1/knowledge/embedding-runs`, `…/{id}` | embedding runs with usage and cost |

`embed: true` on a chunking request queues an embedding job automatically when chunking
succeeds, unless one is already active. The requester of the original job is recorded on it.

## 11. Workers

```bash
python -m app.workers.chunker            # loop; --once runs at most one job
python -m app.workers.embedder           # loop; --once runs at most one job
```

Both use the shared `LeasedJobWorker`:
* claims with `FOR UPDATE SKIP LOCKED`, leases of `CHUNKING_LEASE_SECONDS` /
  `EMBEDDING_LEASE_SECONDS`, and heartbeats while working;
* expired leases are taken over after a crash; after `MAX_LEASE_RECOVERIES` the job fails;
* every result is committed in **one fenced transaction**. The worker re-locks its job, proves
  it still holds the lease, re-checks eligibility and that the run is still current, then
  writes the results, completes the job and audits.

A cancelled job, or a worker whose lease was taken over, commits nothing (tested). Chunk
planning, tokenizer and model loading, token counting and inference all run in worker threads,
so heartbeats keep running during large documents and the first model load. The embedding
worker keeps one provider instance per process and records the model load time on the run that
paid for it.

## 12. Security

* **No content leaves the machine.** With `huggingface_local`, inference happens in the worker
  process. The Hub is contacted only to download public model files, never with document text.
* **Credentials.** `EMBEDDING_API_KEY` (remote providers only) is a `SecretStr` read from the environment only. It is
  masked in `repr` and logs (added to the logging redaction list), and `.env.example` holds
  placeholders only. No key exists in code, tests or documentation.
* **No content in logs.** Logs and audit rows carry ids, counts, hashes and error codes only:
  never chunk text, embedding input, vectors or storage keys.
* **Content is data.** Extraction output is parsed as JSON and text only, never executed or
  interpreted. The JSON shape is validated (`invalid_extraction`), and tokenizer control tokens
  cannot be injected.
* **Integrity.** Extraction outputs are verified by size and SHA-256 before use
  (`chunking.integrity_failed` on mismatch). Chunks are verified against their hash before
  embedding, and reused vectors against their checksum.
* **No cross-version reads.** A worker only reads the extraction or chunking run pinned in its
  job, and only if it belongs to the job's version. Composite foreign keys enforce the same rule
  in the database.
* **Production.** The fake provider is refused in production (settings and factory). With no
  provider configured, jobs fail with `embedding_not_configured` and nothing is called.
* **Tests.** No network calls: every provider in tests is the fake or a scripted local object.
* **Unchanged.** Malware scan status and approval state are never touched, and nothing is
  activated.

## 13. Database changes (migration `0007_chunking_embeddings`)

| Change | Details |
|---|---|
| New `knowledge_chunking_runs` | `tokenizer` up to 128 characters (Hugging Face names); composite FKs to the version and to an extraction of the same version; unique (extraction, config hash); one current run per version (partial unique index); checks on counts, hash format and supersede bookkeeping |
| New `knowledge_embedding_runs` | unique (chunking run, space key); one current run per version and space; space-key format check; `model_revision`, `tokenizer`, `normalization` (check `IN ('l2')`); usage and cost columns (`estimated_cost` numeric) |
| New `knowledge_chunk_embeddings` | `vector bytea` with a length check (`dimensions × 4`); unique (embedding run, chunk); index (space key, input SHA-256) for reuse; append-only trigger |
| `knowledge_chunks` changed | new `chunking_run_id` (required), `chunk_type`, `parent_chunk_id`, `page_start`, `page_end`; uniqueness is now (run, index) instead of (version, index), so history can keep several runs per version; checks for type, no self-parent, sections have no parent, valid page range; new index on `version_id` |
| `knowledge_extractions` changed | unique (id, version_id), the target of the run's composite FK |
| Triggers | `kms_protect_chunk` now also freezes run, type, parent, pages and metadata; new `kms_protect_run` (no delete, status-only updates) on both run tables |

* **Safety guard.** The migration refuses to run in either direction while `knowledge_chunks`
  has rows. The upgrade adds a required column, and existing chunks must be reviewed rather than
  given an invented run. Nothing is changed when it refuses (tested both ways).
* **Applied only locally so far.** The migration has been applied to the local `*_test`
  database only (up, down, up, `alembic check` clean). It has **not** been applied to Neon:
  that needs explicit approval.

## 14. Known limitations

1. **One real provider, dense only.** `huggingface_local` with BGE-M3 dense vectors. BGE-M3's
   sparse and ColBERT outputs are not used; hosted providers are not implemented.
2. **Website pages are not chunked.** Crawled pages have no version or approval lifecycle. They
   can be added once pages get an approval step, by the same chunker (HTML sections already
   work, tested).
3. **CPU speed.** On CPU, BGE-M3 needs about 1 s per chunk; large libraries need a GPU or
   several machines. GPU behaviour is designed and unit-tested with stand-ins but not measured on
   real hardware here.
4. **Rate limits are per process.** They are not shared between worker processes; divide the
   limits by the number of embedding workers.
5. **Heuristic TXT headings.** Detection is conservative, so some real headings in plain text
   stay paragraphs. Offsets are unaffected.
6. **Language-agnostic splitting.** Sentence splitting uses punctuation and capital letters.
   Scripts without these (Chinese, Japanese) fall back to token boundaries.
7. **Superseded runs are kept for ever.** There is no retention policy yet; storage grows with
   each new configuration.
8. **No OCR.** Scanned PDFs (Stage 3.5 `ocr_required`) produce no chunks.
9. **Memory limits are best effort on CPU.** Forward passes are bounded and out-of-memory errors
   are split, but the operating system may still kill a worker that runs out of RAM; size the
   machine (section 7).

## 15. Test results

Run against the local Docker `dsh_ai_brain_test` database only (never Neon), with no network
calls:

| Check | Result |
|---|---|
| Full suite | `pytest`: **1287 passed, 1 skipped** (POSIX resource limits on Windows) |
| New Stage 3.6 tests | `tests/unit/test_chunking.py` (52), `tests/unit/test_embedding_generation.py` (35), `tests/integration/test_chunking_embedding_worker.py` (30), `tests/integration/test_knowledge_chunking_api.py` (4), plus 3 new migration tests and new chunk constraint checks in `test_knowledge_db.py` |
| Lint | `ruff check .` clean; `ruff format --check .` clean |
| Migrations | `alembic check`: no new upgrade operations; 0007 down/up round trip OK on the test database |

Existing Stage 3.1 tests that built chunks without a run now use a minimal provenance chain
(`make_chunking_run`: job, extraction, run). Every original check is kept, and the chunk
uniqueness test now covers (run, index) plus the new structure checks.

### Fixes found while testing (each with a regression test)

* `split_ranges` could return a range of more tokens than the limit for multi-byte text, because
  a slice re-tokenises differently. Every range is now verified with a real count.
* A one-row table chunk with a repeated header could exceed `max_tokens`. The header is now
  dropped in that case.
* Both workers inserted the new current run before superseding the old one, which the
  one-current-run index rejects. The old run is now superseded first.
* Settings did not check the overlap ratio that `ChunkingConfig` enforces, so a bad value only
  failed when a job started. Start-up now refuses it.
