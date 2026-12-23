"""Embedding worker process: ``python -m app.workers.embedder [--once]``.

Runs outside the API process and is the only process that calls the embedding provider.
The provider is built from ``EMBEDDING_PROVIDER`` (credentials from the environment only);
when none is configured, embedding jobs fail with ``embedding_not_configured`` and nothing is
called. The provider is built once per process; a local model (``huggingface_local``) is
downloaded and loaded lazily inside the first embedding job, never at start-up, and then reused
for every later job. Several workers may run at once (SKIP LOCKED claims, leases); the rate limits apply per
worker process, so divide them by the number of workers. Stop with Ctrl+C / SIGTERM.
"""

import argparse
import asyncio
import contextlib
import signal

from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.database.session import Database
from app.integrations.llm import create_embedding_provider
from app.modules.embeddings.generation import GenerationLimits
from app.modules.embeddings.worker import EmbeddingBudget, EmbeddingWorker


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    database = Database(settings)
    worker = EmbeddingWorker(
        database.session_factory,
        lambda: create_embedding_provider(settings),
        limits=GenerationLimits(
            batch_size=settings.EMBEDDING_BATCH_SIZE,
            batch_max_tokens=settings.EMBEDDING_BATCH_MAX_TOKENS,
            requests_per_minute=settings.EMBEDDING_REQUESTS_PER_MINUTE,
            tokens_per_minute=settings.EMBEDDING_TOKENS_PER_MINUTE,
            timeout_seconds=settings.EMBEDDING_REQUEST_TIMEOUT_SECONDS,
            max_attempts=settings.EMBEDDING_MAX_ATTEMPTS,
        ),
        budget=EmbeddingBudget(
            max_tokens_per_job=settings.EMBEDDING_MAX_TOKENS_PER_JOB,
            max_cost_per_job=settings.EMBEDDING_MAX_COST_PER_JOB,
            price_per_million_tokens=settings.EMBEDDING_PRICE_PER_MILLION_TOKENS,
        ),
        lease_seconds=settings.EMBEDDING_LEASE_SECONDS,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            loop.add_signal_handler(sig, stop.set)
    try:
        if once:
            await worker.run_once()
        else:
            await worker.run_forever(poll_seconds=settings.EMBEDDING_POLL_SECONDS, stop=stop)
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH AI Brain embedding worker")
    parser.add_argument("--once", action="store_true", help="claim and run at most one job, then exit")
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    main()
