"""Translate a DATABASE_URL into what SQLAlchemy's asyncpg dialect accepts.

Hosted providers such as Neon hand out libpq-style URLs
(``?sslmode=require&channel_binding=require``). asyncpg does not take those query
parameters as keyword arguments, so they are removed from the URL and turned into
asyncpg's own ``ssl`` connect argument:

* ``sslmode`` maps to asyncpg's ``ssl`` argument. ``verify-ca``/``verify-full`` use the
  operating system's trusted certificates; ``verify-full`` also checks the host name.
* ``channel_binding`` is dropped: asyncpg authenticates with SCRAM-SHA-256 without it.

Every other query parameter is passed through unchanged.
"""

import ssl
from typing import Any

from sqlalchemy.engine import URL, make_url

_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
_DROPPED_PARAMS = {"channel_binding"}


def split_database_url(raw_url: str) -> tuple[URL, dict[str, Any]]:
    """Return the URL without libpq-only parameters, plus the connect arguments they imply."""
    url = make_url(raw_url)
    query = dict(url.query)
    connect_args: dict[str, Any] = {}

    sslmode = query.pop("sslmode", None)
    if sslmode is not None:
        if not isinstance(sslmode, str) or sslmode not in _SSL_MODES:
            raise ValueError(f"Unsupported sslmode in DATABASE_URL; use one of {sorted(_SSL_MODES)}")
        connect_args["ssl"] = _ssl_argument(sslmode)

    for name in _DROPPED_PARAMS:
        query.pop(name, None)

    return url.set(query=query), connect_args


def _ssl_argument(sslmode: str) -> bool | str | ssl.SSLContext:
    if sslmode == "disable":
        return False
    if sslmode in {"verify-ca", "verify-full"}:
        # asyncpg's own verify modes expect a root.crt file under ~/.postgresql; the
        # operating system's trusted CA store is what hosted providers' certificates chain to.
        context = ssl.create_default_context()
        context.check_hostname = sslmode == "verify-full"
        return context
    return sslmode
