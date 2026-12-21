"""Central mapping of database errors to safe API responses.

Clients get a generic message in the standard error shape; the server log gets
the error type (and, at DEBUG, the traceback). SQL text, parameters and
connection details never reach the client.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import exc as sa_exc

from app.core.exceptions import (
    ConflictError,
    ServiceUnavailableError,
    error_response,
    internal_error_response,
)

logger = logging.getLogger(__name__)

# Database unreachable, connection dropped, pool exhausted, or connect/statement timeout.
CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    sa_exc.OperationalError,
    sa_exc.InterfaceError,
    sa_exc.TimeoutError,
    ConnectionError,
    TimeoutError,
)


async def _handle_unavailable(_: Request, exc: Exception) -> JSONResponse:
    logger.warning("Database unavailable: %s", type(exc).__name__)
    logger.debug("Database unavailable (details)", exc_info=exc)
    error = ServiceUnavailableError()
    return error_response(error.status_code, error.code, error.message, headers={"Retry-After": "5"})


async def _handle_integrity_error(_: Request, exc: Exception) -> JSONResponse:
    logger.info("Integrity constraint violated: %s", type(exc).__name__)
    error = ConflictError()
    return error_response(error.status_code, error.code, error.message)


async def _handle_other_database_error(_: Request, exc: Exception) -> JSONResponse:
    return internal_error_response(exc)


def register_database_exception_handlers(app: FastAPI) -> None:
    for error_type in CONNECTION_ERRORS:
        app.add_exception_handler(error_type, _handle_unavailable)
    app.add_exception_handler(sa_exc.IntegrityError, _handle_integrity_error)
    app.add_exception_handler(sa_exc.SQLAlchemyError, _handle_other_database_error)
