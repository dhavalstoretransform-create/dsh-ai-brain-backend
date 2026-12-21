"""Test doubles for the crawler: controlled DNS and a mock web (no network access at all).

``FakeDns`` answers from a dict (and records every lookup); ``FakeWeb`` serves responses keyed
by the *Host header* and path through ``httpx.MockTransport``, and records each request with the
URL host (the pinned IP), Host header and SNI extension, so tests can prove IP pinning.
"""

import gzip
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.modules.crawling.fetcher import FetchLimits, SafeFetcher
from app.modules.crawling.scope import CrawlScope
from app.modules.knowledge.url_validation import UrlValidator

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "151.101.1.69"
PUBLIC_IPV6 = "2606:2800:220:1:248:1893:25c8:1946"


@dataclass
class FakeDns:
    answers: dict[str, list[str] | Exception | Callable[[], list[str]]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        answer = self.answers.get(host)
        if answer is None:
            raise OSError("no such host")
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer()
        return answer


@dataclass
class Seen:
    url_host: str
    host_header: str
    path: str
    sni: str | None
    headers: dict[str, str]


Handler = Callable[[httpx.Request], httpx.Response]


@dataclass(frozen=True)
class _Stored:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def response(self) -> httpx.Response:
        return httpx.Response(self.status, headers=self.headers, stream=httpx.ByteStream(self.body))


@dataclass
class FakeWeb:
    routes: dict[tuple[str, str], "_Stored | Handler"] = field(default_factory=dict)
    seen: list[Seen] = field(default_factory=list)
    transports: int = 0

    def add(self, host: str, path: str, response: httpx.Response | Handler) -> None:
        if isinstance(response, httpx.Response):  # keep the raw parts: serve a fresh copy each time
            body = response.content if response.is_stream_consumed else b"".join(response.stream)
            response = _Stored(response.status_code, response.headers.multi_items(), body)
        self.routes[(host, path)] = response

    def page(self, host: str, path: str, html: str, status: int = 200, **headers: str) -> None:
        self.add(
            host, path, httpx.Response(status, headers={"content-type": "text/html", **headers}, text=html)
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        target = request.url.raw_path.decode()
        self.seen.append(
            Seen(
                url_host=request.url.host,
                host_header=host,
                path=target,
                sni=request.extensions.get("sni_hostname"),
                headers=dict(request.headers),
            )
        )
        route = self.routes.get((host, target)) or self.routes.get((host, target.split("?", 1)[0]))
        if route is None:
            return _Stored(404, [("content-type", "text/plain")], b"not found").response()
        if isinstance(route, _Stored):
            return route.response()
        response = route(request)
        if response.is_stream_consumed:  # fixed content: re-wrap as a stream like a real server
            response = httpx.Response(
                response.status_code, headers=response.headers, stream=httpx.ByteStream(response.content)
            )
        return response

    def transport(self) -> httpx.AsyncBaseTransport:
        self.transports += 1
        return httpx.MockTransport(self.handle)

    def paths(self, host: str | None = None) -> list[str]:
        return [s.path for s in self.seen if host is None or s.host_header == host]


def redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


def raw(status: int, content: bytes, **headers: str) -> httpx.Response:
    """A response whose body is sent exactly as given (no decoding by httpx in tests)."""
    headers = {k.replace("_", "-"): v for k, v in headers.items()}
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))


def gzipped(data: bytes) -> bytes:
    return gzip.compress(data)


def make_fetcher(
    dns: FakeDns,
    web: FakeWeb,
    hosts: set[str] | frozenset[str] = frozenset({"example.com"}),
    **limits: Any,
) -> SafeFetcher:
    return SafeFetcher(
        UrlValidator(dns),
        CrawlScope(allowed_hosts=frozenset(hosts)),
        user_agent="TestBot/1.0",
        limits=FetchLimits(**limits) if limits else FetchLimits(),
        transport_factory=web.transport,
    )
