# scripts

Operational one-off scripts (seed data, re-index a collection, rotate keys). Each script must
load settings through `app.core.config` and must never hard-code credentials.

| Script | Purpose |
|---|---|
| `create_super_admin.py` | Create the first super_admin user. |
| `measure_hyphenation.py` | Stage 3.8.2: measure PDF line-end hyphenation in extracted text (read-only). |
| `purge_retrieval_events.py` | Stage 3.8.2: remove retrieval audit events older than `RETRIEVAL_AUDIT_RETENTION_DAYS` (dry run by default; `--delete` to purge). The database refuses rows inside the retention period. |
| `evaluate_retrieval.py` | Stage 3.8.6: validate evaluation datasets, run retrieval evaluations through the production search path, compare runs against thresholds, and write annotation candidates (local database only; one retrieval audit row per query). |
| `try_context_assembly.py` | Stage 3.8.5: run a real search as a user and print the assembled context (local database only; writes one retrieval audit row). |
