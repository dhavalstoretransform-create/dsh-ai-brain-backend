# Retrieval evaluation (Stage 3.8.6)

| Path | Contents | In Git |
|---|---|---|
| `datasets/synthetic-fixture-v0.json` | A **synthetic** test fixture, not a benchmark. | yes |
| `datasets/` (everything else) | Real benchmark datasets and review manifests (JSON). Kept here locally so the commands find them. | no (ignored) |
| `runs/<run-id>/` | `report.json`, `summary.md` and, only with `--include-sensitive`, `details.private.json`. | no (ignored) |
| `annotation/` | `*.candidates.private.json` files written by the `candidates` command for annotators (document content). | no (ignored) |

Commands, the dataset format, annotation guidelines and metric definitions:
[docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md](../docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md).

This repository is public. Real datasets and review manifests contain query text and quotes from
internal documents, so they are never committed: `.gitignore` excludes everything in `datasets/`
except the synthetic fixture. Do not override it with `git add -f`. Back real datasets up somewhere
private.
