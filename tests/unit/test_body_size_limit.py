"""BodySizeLimitMiddleware: refuses oversized request bodies before the route, leaves exempt routes alone."""

import asyncio
import json
import re
from typing import Any

from app.core.middleware import BodySizeLimitMiddleware

LIMIT = 1024
EXEMPT = re.compile(r"^/api/v1/knowledge/documents/[^/]+/upload$")
LOGIN = "/api/v1/auth/login"


def _run(path: str, chunks: list[bytes], content_length: int | None) -> dict[str, Any]:
    """Returns what the app read (``read``) or the response the middleware sent (``status``, ``body``)."""
    headers = [] if content_length is None else [(b"content-length", str(content_length).encode())]
    scope: dict[str, Any] = {"type": "http", "path": path, "headers": headers}
    pending = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)
    ]
    result: dict[str, Any] = {}

    async def receive() -> dict:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            result["status"] = message["status"]
        elif message["type"] == "http.response.body":
            result["body"] = json.loads(message["body"])

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        result["read"] = body

    asyncio.run(BodySizeLimitMiddleware(app, max_bytes=LIMIT, exempt=EXEMPT)(scope, receive, send))
    return result


def test_a_body_within_the_limit_reaches_the_app_unchanged() -> None:
    assert _run(LOGIN, [b"a" * 500, b"b" * 524], LIMIT)["read"] == b"a" * 500 + b"b" * 524


def test_a_declared_length_over_the_limit_is_refused_before_reading() -> None:
    result = _run(LOGIN, [b"x"], LIMIT + 1)
    assert result["status"] == 413 and "read" not in result
    assert result["body"]["error"]["code"] == "payload_too_large"


def test_a_chunked_body_is_refused_once_it_passes_the_limit() -> None:
    result = _run(LOGIN, [b"x" * 600, b"x" * 600], None)
    assert result["status"] == 413 and "read" not in result


def test_an_understated_content_length_does_not_bypass_the_limit() -> None:
    assert _run(LOGIN, [b"x" * 600, b"x" * 600], 10)["status"] == 413


def test_the_streaming_upload_route_is_exempt() -> None:
    path = "/api/v1/knowledge/documents/0b9f4c1e-0000-4000-8000-000000000000/upload"
    assert _run(path, [b"x" * (3 * LIMIT)], 3 * LIMIT)["read"] == b"x" * (3 * LIMIT)


def test_only_the_upload_route_itself_is_exempt() -> None:
    assert (
        _run("/api/v1/knowledge/documents/x/upload/extra", [b"x" * (2 * LIMIT)], 2 * LIMIT)["status"] == 413
    )
