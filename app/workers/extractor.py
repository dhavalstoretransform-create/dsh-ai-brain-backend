"""Content extraction worker process: ``python -m app.workers.extractor [--once]``.

Runs outside the API process (no extraction in request handlers). Several workers may run at
once: jobs are claimed with ``FOR UPDATE SKIP LOCKED`` and owned through a lease. Each input is
parsed in its own child process (``app.modules.extraction.sandbox``) with a hard timeout, and on
POSIX with memory/CPU/file-size limits. Stop with Ctrl+C / SIGTERM; an interrupted job is picked
up again after its lease expires.

Page extractions fetch over the network with the Stage 3.4 SafeFetcher: deploy behind an egress
firewall that blocks private, loopback and link-local ranges as defence in depth.
"""

import argparse
import asyncio
import contextlib
import signal

import app.database.registry  # noqa: F401
from app.core.config import Environment, get_settings
from app.core.logging import configure_logging
from app.database.session import Database
from app.integrations.storage import create_storage
from app.modules.extraction.runner import SandboxLimits
from app.modules.extraction.types import ExtractionLimits
from app.modules.extraction.worker import ExtractionWorker
from app.modules.knowledge.url_validation import UrlValidator


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )
    database = Database(settings)
    worker = ExtractionWorker(
        database.session_factory,
        create_storage(settings),
        UrlValidator(),
        lease_seconds=settings.EXTRACTION_LEASE_SECONDS,
        sandbox=SandboxLimits(
            timeout_seconds=float(settings.EXTRACTION_TIMEOUT_SECONDS),
            memory_mb=settings.EXTRACTION_MEMORY_LIMIT_MB,
            cpu_seconds=settings.EXTRACTION_TIMEOUT_SECONDS,
        ),
        limits=ExtractionLimits(
            max_text_chars=settings.EXTRACTION_MAX_TEXT_CHARS,
            max_pdf_pages=settings.EXTRACTION_MAX_PDF_PAGES,
        ),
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
            await worker.run_forever(poll_seconds=settings.EXTRACTION_POLL_SECONDS, stop=stop)
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH AI Brain content extraction worker")
    parser.add_argument("--once", action="store_true", help="claim and run at most one job, then exit")
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    main()
