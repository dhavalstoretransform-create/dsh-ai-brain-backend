"""SSRF-safe HTTP fetcher for the crawler.

Implements the checklist in ``app.modules.knowledge.url_validation`` for every single request
(page, robots.txt, sitemap and each redirect hop):

1. ``check_url`` (structure, scheme, port, credentials, secret parameters) and the crawl
   domain allowlist (exact host match) immediately before connecting.
2. ``UrlValidator.resolve_public``: DNS is resolved *here*, and every answer must be public.
3. The TCP connection goes to the validated IP: the request URL carries the IP literal, so
   neither httpx nor the OS resolves the name again. The original host name is kept for the
   ``Host`` header and, for https, as TLS SNI (``sni_hostname``), so certificate verification
   still checks the real name.
4. Redirects are never followed automatically (``follow_redirects=False``). Each ``Location`` is
   resolved, revalidated and re-pinned as a new hop; at most ``MAX_REDIRECTS`` hops.
5. ``trust_env=False``: HTTP(S)_PROXY, NO_PROXY, SSL_CERT_FILE and .netrc are ignored.
6. A fresh client and transport per request with keep-alive disabled, so a pooled connection
   opened for one host/IP/SNI can never be reused for another.
7. Connect, read, write and pool timeouts plus a total deadline per request.
8. The body is read raw and decompressed here with explicit limits on both the compressed bytes
   received and the decompressed bytes produced (gzip/deflate bombs stop at the limit).

Errors carry a short ``code`` only; httpx's own request logging is raised to WARNING so full
URLs and pinned addresses are not written to logs. Resolved addresses never appear in errors or results that
reach API clients.
"""

import asyncio
import ipaddress
import logging
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from app.modules.crawling.scope import CrawlScope
from app.modules.knowledge.url_validation import (
    MAX_REDIRECTS,
    UrlRejectedError,
    UrlValidator,
    check_url,
)

# httpx logs every request line (full URL with query, pinned IP) at INFO: keep that out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
TransportFactory = Callable[[], httpx.AsyncBaseTransport]


class FetchError(Exception):
    """A request was refused or failed. ``code`` is safe to store, log and show."""

    def __init__(self, code: str, *, redirects: list[str] | None = None):
        super().__init__(code)
        self.code = code
        self.redirects = redirects or []


@dataclass(frozen=True, slots=True)
class FetchLimits:
    connect_timeout: float = 5.0
    read_timeout: float = 15.0
    max_bytes: int = 2 * 1024 * 1024  # decompressed body
    max_compressed_bytes: int | None = None  # bytes on the wire; defaults to max_bytes

    @property
    def total_timeout(self) -> float:
        return self.connect_timeout + self.read_timeout * 2


@dataclass(slots=True)
class FetchResult:
    url: str  # final URL (after redirects), normalised
    status: int
    content_type: str | None
    content_length: int | None  # declared by the server
    headers: dict[str, str]
    body: bytes | None = None  # None when the body was not requested
    redirects: list[str] = field(default_factory=list)
    wire_bytes: int = 0


class BoundedDecoder:
    """Decode a Content-Encoding with a hard cap on the decompressed size."""

    def __init__(self, encoding: str | None, limit: int):
        codings = [e.strip().lower() for e in (encoding or "").split(",") if e.strip()]
        codings = [e for e in codings if e != "identity"]
        if len(codings) > 1:
            raise FetchError("unsupported_encoding")
        coding = codings[0] if codings else None
        if coding in ("gzip", "x-gzip"):
            self._inflater: zlib._Decompress | None = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif coding == "deflate":
            self._inflater = zlib.decompressobj(32 + zlib.MAX_WBITS)  # zlib or gzip header
        elif coding is None:
            self._inflater = None
        else:
            raise FetchError("unsupported_encoding")  # br, zstd, compress …: not decoded
        self._limit = limit
        self._size = 0

    def _account(self, piece: bytes) -> bytes:
        self._size += len(piece)
        if self._size > self._limit:
            raise FetchError("too_large")
        return piece

    def feed(self, data: bytes) -> bytes:
        if self._inflater is None:
            return self._account(data)
        out = bytearray()
        try:
            while data:
                out += self._account(self._inflater.decompress(data, self._limit - self._size + 1))
                data = self._inflater.unconsumed_tail
        except zlib.error:
            raise FetchError("invalid_encoding") from None
        return bytes(out)

    def finish(self) -> bytes:
        if self._inflater is None:
            return b""
        try:
            return self._account(self._inflater.flush())
        except zlib.error:
            raise FetchError("invalid_encoding") from None


def gunzip_bounded(data: bytes, limit: int) -> bytes:
    """Decompress a gzip file body (e.g. ``sitemap.xml.gz``) with a decompressed-size cap."""
    decoder = BoundedDecoder("gzip", limit)
    return decoder.feed(data) + decoder.finish()


def _default_transport() -> httpx.AsyncBaseTransport:
    # retries=0: a retry would reconnect outside our validation. No keep-alive: no reuse.
    return httpx.AsyncHTTPTransport(
        retries=0, trust_env=False, limits=httpx.Limits(max_connections=1, max_keepalive_connections=0)
    )


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def pinned_request_url(url: str, address: str) -> str:
    """Replace the host of ``url`` by the validated IP literal (port, path and query kept)."""
    parts = urlsplit(url)
    host = f"[{address}]" if ":" in address else address
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


class SafeFetcher:
    def __init__(
        self,
        validator: UrlValidator,
        scope: CrawlScope,
        *,
        user_agent: str,
        limits: FetchLimits,
        transport_factory: TransportFactory = _default_transport,
    ):
        self._validator = validator
        self._scope = scope
        self._user_agent = user_agent
        self._limits = limits
        self._transport_factory = transport_factory

    async def _resolve(self, url: str) -> tuple[str, str, str]:
        """Validate one hop: returns (normalised URL, host header value, pinned address)."""
        try:
            checked = check_url(url)
        except UrlRejectedError:
            raise FetchError("invalid_url") from None
        if not self._scope.host_allowed(checked.host):
            raise FetchError("domain_not_allowed")
        try:
            addresses = await self._validator.resolve_public(checked)
        except UrlRejectedError as exc:
            reason = exc.reason.lower()
            code = "dns_failed" if ("could not" in reason or "timed out" in reason) else "dns_rejected"
            raise FetchError(code) from None
        netloc = urlsplit(checked.url).netloc
        return checked.url, netloc, addresses[0]

    async def fetch(
        self,
        url: str,
        *,
        read_body: bool | Callable[[str | None], bool] = True,
        accept: str = "*/*",
        max_bytes: int | None = None,
    ) -> FetchResult:
        """GET ``url`` safely. ``read_body`` may decide from the Content-Type whether to read it."""
        redirects: list[str] = []
        current = url
        hop = 0
        while True:
            try:
                return await self._one_hop(current, redirects, read_body, accept, max_bytes)
            except _Redirect as redirect:
                hop += 1
                if hop > MAX_REDIRECTS:
                    raise FetchError("too_many_redirects", redirects=redirects) from None
                current = redirect.target
                redirects.append(current)
            except FetchError as exc:
                exc.redirects = redirects
                raise

    async def _one_hop(
        self,
        url: str,
        redirects: list[str],
        read_body: bool | Callable[[str | None], bool],
        accept: str,
        max_bytes: int | None,
    ) -> FetchResult:
        normalized, host_header, address = await self._resolve(url)
        limits = self._limits
        body_limit = max_bytes or limits.max_bytes
        headers = {
            "Host": host_header,
            "User-Agent": self._user_agent,
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate",
        }
        extensions: dict[str, object] = {}
        parts = urlsplit(normalized)
        if parts.scheme == "https" and parts.hostname and not _is_ip_literal(parts.hostname):
            extensions["sni_hostname"] = parts.hostname  # TLS verifies the real name
        timeout = httpx.Timeout(
            connect=limits.connect_timeout, read=limits.read_timeout, write=limits.read_timeout, pool=1.0
        )
        try:
            async with (
                asyncio.timeout(limits.total_timeout),
                httpx.AsyncClient(
                    transport=self._transport_factory(),
                    trust_env=False,
                    follow_redirects=False,
                    timeout=timeout,
                ) as client,
            ):
                request = client.build_request(
                    "GET", pinned_request_url(normalized, address), headers=headers, extensions=extensions
                )
                response = await client.send(request, stream=True)
                try:
                    return await self._handle(response, normalized, redirects, read_body, body_limit)
                finally:
                    await response.aclose()
        except (FetchError, _Redirect):
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise FetchError("timeout") from None
        except httpx.ConnectError:
            raise FetchError("connect_error") from None
        except httpx.HTTPError:
            raise FetchError("http_error") from None

    async def _handle(
        self,
        response: httpx.Response,
        url: str,
        redirects: list[str],
        read_body: bool | Callable[[str | None], bool],
        body_limit: int,
    ) -> FetchResult:
        if response.status_code in REDIRECT_STATUSES:
            location = response.headers.get("location")
            if not location:
                raise FetchError("redirect_invalid")
            try:
                target = urljoin(url, location.strip())
            except ValueError:
                raise FetchError("redirect_invalid") from None
            raise _Redirect(target)
        content_type = response.headers.get("content-type")
        declared = response.headers.get("content-length")
        try:
            content_length = int(declared) if declared is not None else None
        except ValueError:
            content_length = None
        result = FetchResult(
            url=url,
            status=response.status_code,
            content_type=content_type[:100] if content_type else None,
            content_length=content_length,
            headers={k.lower(): v for k, v in response.headers.items() if k.lower() in _KEPT_HEADERS},
            redirects=list(redirects),
        )
        wants_body = read_body(content_type) if callable(read_body) else read_body
        if not wants_body:
            return result
        wire_limit = self._limits.max_compressed_bytes or body_limit
        if content_length is not None and content_length > wire_limit:
            raise FetchError("too_large")
        decoder = BoundedDecoder(response.headers.get("content-encoding"), body_limit)
        body = bytearray()
        async for chunk in response.aiter_raw():
            result.wire_bytes += len(chunk)
            if result.wire_bytes > wire_limit:
                raise FetchError("too_large")
            body += decoder.feed(chunk)
        body += decoder.finish()
        result.body = bytes(body)
        return result


_KEPT_HEADERS = frozenset(
    {
        "retry-after",
        "content-type",
        "content-length",
        "x-robots-tag",
        # Stage 3.5: provenance metadata recorded with page extractions
        "last-modified",
        "etag",
        "content-language",
    }
)


class _Redirect(Exception):
    def __init__(self, target: str):
        super().__init__("redirect")
        self.target = target
