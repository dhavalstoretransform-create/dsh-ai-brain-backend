"""Qdrant vector indexing and synchronisation (Stage 3.7).

Loads the verified embeddings of a chunking run (Stage 3.6, PostgreSQL) into the Qdrant
collection of their embedding space, verifies every point, and keeps PostgreSQL and Qdrant
consistent (reconciliation, cleanup of superseded points). PostgreSQL stays the source of
truth; Qdrant can be rebuilt from it. Nothing here searches, ranks or activates anything.
"""
