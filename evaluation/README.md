# Retrieval evaluation (Stage 3.8.6)

| Path | Contents | In Git |
|---|---|---|
| `datasets/` | Versioned benchmark datasets (JSON). `synthetic-fixture-v0.json` is a **synthetic** test fixture, not a benchmark. | yes |
| `runs/<run-id>/` | `report.json`, `summary.md` and, only with `--include-sensitive`, `details.private.json`. | no (ignored) |
| `annotation/` | `*.candidates.private.json` files written by the `candidates` command for annotators (document content). | no (ignored) |

Commands, the dataset format, annotation guidelines and metric definitions:
[docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md](../docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md).

Real (owner-validated) datasets may name internal documents in their questions: keep them in this
folder only if the knowledge owner agrees that the questions can be committed.
