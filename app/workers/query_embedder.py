"""Query embedding service process: ``python -m app.workers.query_embedder``.

The only process that loads the embedding model for queries (the API never does). It reads the
same ``EMBEDDING_*`` settings as the embedding worker, so queries and documents share one model,
revision and dimension. It needs ``requirements-embeddings-local.txt`` for ``huggingface_local``.

It refuses to start without ``QUERY_EMBEDDING_SERVICE_TOKEN``, or, for a local model, without
a pinned ``EMBEDDING_MODEL_REVISION``. It binds to ``QUERY_EMBEDDING_HOST`` (a loopback address;
settings refuse any other) on ``QUERY_EMBEDDING_PORT``, as one process (the model is loaded
once). Proxy headers are ignored, so a forwarded-for header cannot make a remote peer look local.
Stop with Ctrl+C / SIGTERM: the server stops accepting requests, lets running ones finish
(at most the query timeout plus 5 seconds), and exits.
"""

import logging
import sys

from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.modules.query_embedding.service import ServiceConfigError, create_query_embedding_app

logger = logging.getLogger("app.query_embedding")


def main() -> int:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    try:
        app = create_query_embedding_app(settings)
    except ServiceConfigError as exc:
        logger.error("query_embedding.not_started %s", exc)
        return 2
    import uvicorn

    config = uvicorn.Config(
        app,
        host=settings.QUERY_EMBEDDING_HOST,
        port=settings.QUERY_EMBEDDING_PORT,
        workers=1,
        log_config=None,  # keep the application's structured logging
        access_log=False,  # the service logs one line per query itself (no query text)
        proxy_headers=False,
        server_header=False,
        date_header=False,
        limit_concurrency=settings.QUERY_EMBEDDING_MAX_PENDING * 2 + 8,
        timeout_graceful_shutdown=int(settings.QUERY_EMBEDDING_TIMEOUT_SECONDS) + 5,
        h11_max_incomplete_event_size=16_384,
    )
    logger.info(
        "query_embedding.listening host=%s port=%s",
        settings.QUERY_EMBEDDING_HOST,
        settings.QUERY_EMBEDDING_PORT,
    )
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
