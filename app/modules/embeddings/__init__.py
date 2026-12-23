"""Embedding generation for chunks (Stage 3.6).

Turns the embeddable chunks of a chunking run into vectors through a provider-neutral
``EmbeddingProvider`` (``app.integrations.llm``), with batching, rate limiting, retries, vector
validation, cost limits and per-model versioning. Vectors are stored privately in PostgreSQL
for Stage 3.7 to load into Qdrant; nothing here writes to Qdrant, searches or indexes.
"""
