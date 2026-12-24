"""Chunking worker process: ``python -m app.workers.chunker [--once]``.

Runs outside the API process. Several workers may run at once: jobs are claimed with
``FOR UPDATE SKIP LOCKED`` and owned through a lease. Stop with Ctrl+C / SIGTERM; an
interrupted job is picked up again after its lease expires. No network access is needed.
"""

import argparse
import asyncio
import contextlib
import functools
import signal

import app.database.registry  # noqa: F401
from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.database.session import Database
from app.integrations.storage import create_storage
from app.modules.chunking.tokenizer import load_tokenizer
from app.modules.chunking.worker import ChunkingWorker


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    database = Database(settings)
    worker = ChunkingWorker(
        database.session_factory,
        create_storage(settings),
        tokenizer_loader=functools.partial(
            load_tokenizer,
            cache_dir=settings.EMBEDDING_CACHE_DIR,
            allow_download=settings.EMBEDDING_ALLOW_DOWNLOAD,
        ),
        lease_seconds=settings.CHUNKING_LEASE_SECONDS,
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
            await worker.run_forever(poll_seconds=settings.CHUNKING_POLL_SECONDS, stop=stop)
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH AI Brain chunking worker")
    parser.add_argument("--once", action="store_true", help="claim and run at most one job, then exit")
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    main()
