"""Delete retrieval audit events older than the retention period (Stage 3.8.2, D6).

Usage (from the backend folder, virtual environment active):

    python -m scripts.purge_retrieval_events            # counts only, deletes nothing
    python -m scripts.purge_retrieval_events --delete   # deletes and audits the purge

Uses ``RETRIEVAL_AUDIT_RETENTION_DAYS`` (default 90, at least 30) and the database named by
``DATABASE_URL``. Rows inside the retention period cannot be deleted: the database trigger
refuses them whatever this script does. Prints counts only, never row contents.
"""

import argparse
import asyncio
import sys
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.database.session import Database
from app.modules.retrieval.audit import count_expired, purge_expired


async def _run(delete: bool) -> int:
    settings = get_settings()
    days = settings.RETRIEVAL_AUDIT_RETENTION_DAYS
    target = urlsplit(settings.DATABASE_URL.get_secret_value())
    print(f"database: {target.hostname}{target.path}  retention: {days} days")
    database = Database(settings)
    try:
        async with database.session_factory() as session, session.begin():
            expired = await count_expired(session, days)
            print(f"expired events: {expired}")
            if not delete:
                print("dry run: nothing deleted (use --delete)")
                return 0
            result = await purge_expired(session, days)
        print(f"deleted: {result.deleted} (older than {result.cutoff.isoformat()})")
    finally:
        await database.dispose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--delete", action="store_true", help="delete the expired events (default: count only)"
    )
    return asyncio.run(_run(parser.parse_args().delete))


if __name__ == "__main__":
    sys.exit(main())
