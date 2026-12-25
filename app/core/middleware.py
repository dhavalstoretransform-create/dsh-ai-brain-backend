"""HTTP middleware: request ids, baseline security headers and a request body size limit."""

import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request, Response, status

from app.core.exceptions import AppError, error_response, internal_error_response
from app.core.logging import request_id_ctx

ASGIApp = Callable[
    [dict[str, Any], Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]
]

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def register_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Accept a caller-supplied id only if it is well-formed (prevents log injection).
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_ctx.set(request_id)
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - last-resort handler, keeps CORS + request id
            response = internal_error_response(exc)
        finally:
            request_id_ctx.reset(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response


class RequestTooLargeError(AppError):
    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    code = "payload_too_large"
    message = "The request body is larger than the allowed maximum."

    def __init__(self, max_bytes: int) -> None:
        super().__init__(details=[{"field": "body", "message": f"Maximum size is {max_bytes} bytes."}])


def _content_length(scope: dict[str, Any]) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimitMiddleware:
    """Refuse request bodies over ``max_bytes`` with 413 before the route runs.

    Pure ASGI. A declared ``Content-Length`` over the limit is refused without reading; otherwise the
    body is read here (at most ``max_bytes + 1`` bytes, so memory stays bounded) and replayed to the
    route unchanged. The check cannot live inside the route: FastAPI turns any error raised while it
    parses a body into a generic 400. Registered inside the request-id middleware and CORS, so the 413
    carries the standard error envelope, the request id and CORS headers. Paths matching ``exempt``
    (the streaming upload route, which enforces its own larger limit) pass through untouched.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int, exempt: re.Pattern[str]) -> None:
        self._app = app
        self._max_bytes = max_bytes
        self._exempt = exempt

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict]],
        send: Callable[[dict], Awaitable[None]],
    ) -> None:
        if scope["type"] != "http" or self._exempt.match(scope.get("path", "")):
            await self._app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self._max_bytes:
            await self._refuse(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # client went away: let the app see it
                replay = [message]
                break
            body = message.get("body", b"")
            size += len(body)
            if size > self._max_bytes:
                await self._refuse(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                replay = [{"type": "http.request", "body": b"".join(chunks), "more_body": False}]
                break

        async def replayed() -> dict:
            return replay.pop(0) if replay else await receive()

        await self._app(scope, replayed, send)

    async def _refuse(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict]],
        send: Callable[[dict], Awaitable[None]],
    ) -> None:
        error = RequestTooLargeError(self._max_bytes)
        response = error_response(error.status_code, error.code, error.message, error.details)
        response.headers["Connection"] = "close"  # the unread rest of the body is not drained
        await response(scope, receive, send)
