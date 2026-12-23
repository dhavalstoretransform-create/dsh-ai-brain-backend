"""Content extraction and processing (Stage 3.5).

Turns approved document versions (PDF, DOCX, TXT) and discovered website pages (HTML) into raw
text, normalised text and structured metadata, stored privately with full provenance.

Untrusted input is parsed only inside a separate, time- and memory-limited subprocess
(``sandbox``). Nothing here approves or activates content, creates chunks or embeddings, or
writes to Qdrant. The modules ``types``, ``extractors``, ``normalize``, ``quality`` and
``sandbox`` import neither settings nor the database, so the sandbox process never sees
credentials.
"""
