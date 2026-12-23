"""Stage 3.8.3 query embedding service: a separate process that owns the embedding model.

``service.create_query_embedding_app`` builds its HTTP app; ``app.workers.query_embedder`` runs
it. The main API never imports this package's model code: it talks to the service through
``app.integrations.query_embedding.QueryEmbeddingClient``.
"""
