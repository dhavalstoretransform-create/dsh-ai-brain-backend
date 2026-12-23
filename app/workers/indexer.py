"""Qdrant indexing worker process: ``python -m app.workers.indexer [--once]``.

Runs outside the API process and is the only process that writes to Qdrant. It serves three
job types from the shared PostgreSQL queue, each with its own leased worker loop:

* ``indexing``: load verified embeddings into the space's collection and verify every point;
* ``deletion``: cleanup of an indexing run's points, when ``policy.cleanup_refusal`` allows it;
* ``reindex`` (mode ``reconcile``): compare PostgreSQL with a collection, optionally repair.

Several processes may run at once (SKIP LOCKED claims, leases, fenced commits). Qdrant is
reached through ``QDRANT_URL`` / ``QDRANT_API_KEY`` from the environment only; nothing about the
connection is logged. Stop with Ctrl+C / SIGTERM.
"""

import argparse
import asyncio
import contextlib
import signal

from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.database.session import Database
from app.integrations.qdrant.client import QdrantConnection
from app.integrations.qdrant.index import QdrantVectorIndex
from app.modules.indexing.worker import CleanupWorker, IndexingLimits, IndexingWorker, ReconcileWorker


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    database = Database(settings)
    connection = QdrantConnection(settings)
    index = QdrantVectorIndex(connection.client, timeout_seconds=settings.INDEXING_QDRANT_TIMEOUT_SECONDS)
    limits = IndexingLimits(
        batch_size=settings.INDEXING_BATCH_SIZE,
        max_attempts=settings.INDEXING_MAX_ATTEMPTS,
        max_points_per_job=settings.INDEXING_MAX_POINTS_PER_JOB,
        collection_prefix=settings.QDRANT_COLLECTION_PREFIX,
    )
    workers = [
        cls(database.session_factory, index, limits=limits, lease_seconds=settings.INDEXING_LEASE_SECONDS)
        for cls in (IndexingWorker, CleanupWorker, ReconcileWorker)
    ]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            loop.add_signal_handler(sig, stop.set)
    try:
        if once:
            for worker in workers:
                if await worker.run_once() is not None:
                    break
        else:
            await asyncio.gather(
                *(w.run_forever(poll_seconds=settings.INDEXING_POLL_SECONDS, stop=stop) for w in workers)
            )
    finally:
        await connection.close()
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH AI Brain Qdrant indexing worker")
    parser.add_argument("--once", action="store_true", help="claim and run at most one job, then exit")
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    main()
