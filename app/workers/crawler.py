"""Website crawl worker process: ``python -m app.workers.crawler [--once]``.

Runs outside the API process (no background tasks in request handlers). Several workers may
run at once: jobs are claimed with ``FOR UPDATE SKIP LOCKED`` and owned through a lease.
Stop with Ctrl+C / SIGTERM; the current page result is either committed or rolled back, and
the job is picked up again after its lease expires.

Deploy behind an egress firewall that blocks private, loopback and link-local ranges as
defence in depth (the worker validates every address itself as well).
"""

import argparse
import asyncio
import contextlib
import signal

import app.database.registry  # noqa: F401
from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.database.session import Database
from app.modules.crawling.worker import CrawlWorker
from app.modules.knowledge.url_validation import UrlValidator


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    database = Database(settings)
    worker = CrawlWorker(
        database.session_factory, UrlValidator(), lease_seconds=settings.CRAWLER_LEASE_SECONDS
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
            await worker.run_forever(poll_seconds=settings.CRAWLER_POLL_SECONDS, stop=stop)
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH AI Brain website crawl worker")
    parser.add_argument("--once", action="store_true", help="claim and run at most one job, then exit")
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    main()
