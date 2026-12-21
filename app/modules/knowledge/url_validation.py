"""URL normalisation and SSRF-safe validation for knowledge sources and references.

Two independent levels:

* ``check_url`` (structural, no network): syntax, scheme, credentials, port, host name and
  IP-literal rules, plus normalisation. Applied on every write, so an internal address can
  never be stored.
* ``UrlValidator.validate`` (DNS): ``check_url`` first, then every address the host resolves to
  must be publicly routable. The resolver is injected, so tests never touch real DNS.

Nothing here makes an HTTP request: no content is downloaded and no redirect is followed.

URLs carrying secret-style query parameters (``token``, ``api_key``, ``X-Amz-Signature`` …) are
rejected, so a credential is never stored, audited or returned. The error never echoes them.

Host names are accepted only in one unambiguous form: RFC 1123 letters, digits and hyphens,
no percent-encoding, no zone identifiers, no numeric forms other than a standard dotted IPv4 or
bracketed IPv6 literal, and Unicode only where IDNA maps it without loss (``straße`` or
zero-width characters are rejected, because different clients would resolve them differently).

DNS rebinding and IP pinning: requirements for future ingestion workers
------------------------------------------------------------------------
A successful ``validate`` only says the name was public *when it was checked*. An attacker
who controls DNS can answer with a public address now and ``127.0.0.1`` a second later (DNS
rebinding). A worker that fetches content (crawler, RSS reader, transcript importer) MUST:

1. Re-validate at fetch time. Call ``check_url`` and then ``UrlValidator.resolve_public``
   immediately before connecting. Never reuse an earlier ``/validate`` result.
2. Pin the address. Open the TCP connection to one of the addresses ``resolve_public``
   returned, and never let the HTTP client or OS resolve the name a second time. Keep the
   original host name for the ``Host`` header and TLS SNI/certificate verification, so TLS
   still proves the identity of the server.
3. Disable automatic redirects. Check each ``Location`` with ``validate_redirect`` (full
   validation, DNS included), pin the new address, and stop after ``MAX_REDIRECTS`` hops.
4. Ignore proxy environment variables (``trust_env=False`` in httpx) unless an egress proxy
   is deliberately configured that enforces the same rules.
5. Enforce connect/read timeouts and a response size limit. Fetch only ``active`` sources
   whose ingestion method allows fetching.
6. Prefer an egress firewall that blocks private ranges as well, as defence in depth.
"""

import asyncio
import ipaddress
import re
import socket
import string
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote_plus, urlencode, urljoin, urlsplit, urlunsplit

from app.core.exceptions import InvalidInputError

ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
MAX_URL_LENGTH = 2048
MAX_REDIRECTS = 3
DNS_TIMEOUT_SECONDS = 3.0

# Query parameters that only track the visitor; dropped so the same page normalises once.
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "yclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmkt",
        "mkt_tok",
    }
)
TRACKING_PREFIXES = ("utm_",)

# Secret-style query parameter names, compared after decoding, NFKC, casefolding and removing
# everything but letters and digits (so ``API-Key``, ``api_key``, ``%61pi%4Bey`` all become
# ``apikey``). Exact names are short or generic; suffixes catch ``auth_token``, ``client_secret``,
# ``X-Goog-Signature`` and similar; prefixes catch signed-URL families.
SECRET_PARAM_NAMES = frozenset(
    {
        "token",
        "key",
        "auth",
        "authorization",
        "sig",
        "hmac",
        "jwt",
        "bearer",
        "pwd",
        "pass",
        "sessionid",
        "jsessionid",
        "phpsessid",
        "aspsessionid",
        "otp",
    }
)
SECRET_PARAM_SUFFIXES = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "accesskey",
    "accesskeyid",
    "secretkey",
    "privatekey",
    "signature",
    "credential",
    "credentials",
)
SECRET_PARAM_PREFIXES = ("xamz", "xgoog")  # AWS SigV4 and Google signed URLs
# Ordinary pagination cursors that only look like tokens.
NON_SECRET_PARAM_NAMES = frozenset({"pagetoken", "nextpagetoken", "prevpagetoken", "continuationtoken"})

_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".lan", ".home.arpa", ".corp")

# RFC 1123 label: letters, digits, inner hyphens; 1-63 characters (checked after lowercasing).
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
# NAT64 prefixes embed an IPv4 address in the last 32 bits (RFC 6052, RFC 8215).
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))

Resolver = Callable[[str, int], Awaitable[list[str]]]


class UrlRejectedError(InvalidInputError):
    def __init__(self, reason: str, field_name: str = "url"):
        self.reason = reason
        super().__init__(field_name, reason)


@dataclass(frozen=True, slots=True)
class CheckedUrl:
    url: str  # normalised
    scheme: str
    host: str
    port: int


@dataclass(slots=True)
class ValidationResult:
    url: str
    normalized_url: str | None = None
    valid: bool = False
    checks: list[dict[str, object]] = field(default_factory=list)
    resolved_addresses: list[str] = field(default_factory=list)
    fetch_performed: bool = False  # always False: validation never downloads content

    def add(self, name: str, passed: bool, message: str) -> bool:
        self.checks.append({"check": name, "passed": passed, "message": message})
        return passed


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id:
            return False  # zone-scoped addresses are link-local by definition
        mapped = address.ipv4_mapped or address.sixtofour
        if mapped is None and any(address in net for net in _NAT64):
            mapped = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if mapped is not None:
            return _is_public_ip(mapped)
        if address.teredo is not None or address.is_site_local:
            return False  # Teredo tunnels anywhere; fec0::/10 is deprecated site-local
    return address.is_global and not (address.is_multicast or address.is_reserved or address.is_unspecified)


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Strict parse (standard dotted IPv4 or IPv6). A zone suffix is kept in ``scope_id``."""
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _looks_numeric(host: str) -> bool:
    """Hosts such as ``2130706433``, ``0x7f.1`` or ``127.1``: resolvers turn them into IPs."""
    labels = host.split(".")
    return all(label and (label.isdigit() or label.lower().startswith("0x")) for label in labels)


def _param_key(name: str) -> str:
    """Canonical form of a query parameter name for the secret check."""
    for _ in range(3):  # also catch double-encoded names such as %2574oken
        decoded = unquote_plus(name)
        if decoded == name:
            break
        name = decoded
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", name).casefold())


def is_secret_param(name: str) -> bool:
    key = _param_key(name)
    if not key or key in NON_SECRET_PARAM_NAMES:
        return False
    return (
        key in SECRET_PARAM_NAMES
        or key.endswith(SECRET_PARAM_SUFFIXES)
        or key.startswith(SECRET_PARAM_PREFIXES)
    )


def _has_secret_param(query: str) -> bool:
    # Split on ";" as well as "&": some servers still treat ";" as a separator.
    return any(is_secret_param(piece.split("=", 1)[0]) for piece in re.split(r"[&;]", query) if piece)


def _ascii_host(host: str, field_name: str) -> str:
    """Return the lowercase ASCII (punycode) host, or reject an ambiguous or invalid name."""
    try:
        if host.isascii():
            ascii_host = host.lower()
            for label in ascii_host.split("."):
                if label.startswith("xn--"):
                    label.encode("ascii").decode("idna")  # the punycode must be valid
        else:
            ascii_host = host.encode("idna").decode("ascii").lower()
            # Lossless round trip only: rejects ß/ς (mapped differently by IDNA 2003 and 2008),
            # zero-width and fullwidth characters, and non-ASCII dots.
            if ascii_host.encode("ascii").decode("idna") != unicodedata.normalize("NFC", host).lower():
                raise UrlRejectedError("URL host name contains ambiguous Unicode characters.", field_name)
    except UnicodeError:
        raise UrlRejectedError("URL host name is invalid.", field_name) from None
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or not all(_LABEL.match(label) for label in labels):
        raise UrlRejectedError("URL host name is invalid.", field_name)
    return ascii_host


def _normalize_path(path: str) -> str:
    """Uppercase percent-escapes, decode unreserved characters, remove dot segments (RFC 3986)."""

    def escape(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    segments = _PERCENT_ESCAPE.sub(escape, path or "/").split("/")
    output: list[str] = []
    for segment in segments[1:]:
        if segment == "..":
            if output:
                output.pop()
        elif segment != ".":
            output.append(segment)
    normalized = "/" + "/".join(output)
    if segments[-1] in (".", "..") and not normalized.endswith("/"):
        normalized += "/"
    return normalized


def check_url(raw: str, *, field_name: str = "url") -> CheckedUrl:
    """Validate structure and normalise. Raises ``UrlRejectedError`` (422) with a reason."""
    if not isinstance(raw, str) or not raw.strip():
        raise UrlRejectedError("URL is required.", field_name)
    value = raw.strip()
    if len(value) > MAX_URL_LENGTH:
        raise UrlRejectedError(f"URL is longer than {MAX_URL_LENGTH} characters.", field_name)
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in value) or "\\" in value:
        raise UrlRejectedError("URL contains spaces, control characters or backslashes.", field_name)
    try:
        parts = urlsplit(value)
    except ValueError:  # e.g. an unbalanced IPv6 bracket
        raise UrlRejectedError("URL is malformed.", field_name) from None
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlRejectedError("Only http and https URLs are allowed.", field_name)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UrlRejectedError("URLs must not contain credentials.", field_name)
    try:
        port = parts.port
    except ValueError:
        raise UrlRejectedError("URL port is invalid.", field_name) from None
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UrlRejectedError("URL has no host.", field_name)
    if "%" in host:
        raise UrlRejectedError("URL host contains percent-encoding or a zone identifier.", field_name)
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port not in ALLOWED_PORTS:
        raise UrlRejectedError("Only the standard ports 80 and 443 are allowed.", field_name)

    bracketed = parts.netloc.startswith("[")
    ip = _parse_ip(host)
    if ip is not None:
        if bracketed != (ip.version == 6):
            raise UrlRejectedError("URL is malformed.", field_name)
        if not _is_public_ip(ip):
            raise UrlRejectedError("URL points to a private, loopback or reserved address.", field_name)
        host_out = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    else:
        if bracketed:
            raise UrlRejectedError("URL is malformed.", field_name)
        ascii_host = _ascii_host(host, field_name)
        if ascii_host in _BLOCKED_HOSTS or ascii_host.endswith(_BLOCKED_SUFFIXES):
            raise UrlRejectedError("URL points to a local or internal host name.", field_name)
        if "." not in ascii_host:
            raise UrlRejectedError("URL host must be a fully qualified domain name.", field_name)
        if _looks_numeric(ascii_host) or ascii_host.rsplit(".", 1)[-1].isdigit():
            raise UrlRejectedError("URL host is a numeric address in a non-standard form.", field_name)
        host_out = ascii_host

    if _has_secret_param(parts.query):
        raise UrlRejectedError(
            "URL contains a query parameter that looks like a credential (for example a token, key "
            "or signature). Remove it before registering the URL.",
            field_name,
        )

    default_port = 80 if scheme == "http" else 443
    netloc = host_out if effective_port == default_port else f"{host_out}:{effective_port}"
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
        )
    )
    normalized = urlunsplit((scheme, netloc, _normalize_path(parts.path), query, ""))
    if len(normalized) > MAX_URL_LENGTH:
        raise UrlRejectedError(f"URL is longer than {MAX_URL_LENGTH} characters.", field_name)
    return CheckedUrl(url=normalized, scheme=scheme, host=host_out.strip("[]"), port=effective_port)


def normalize_url(raw: str, *, field_name: str = "url") -> str:
    return check_url(raw, field_name=field_name).url


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


class UrlValidator:
    """Full validation with DNS. The resolver is injectable (tests never touch real DNS)."""

    def __init__(self, resolver: Resolver = system_resolver, timeout: float = DNS_TIMEOUT_SECONDS):
        self._resolver = resolver
        self._timeout = timeout

    async def resolve_public(self, checked: CheckedUrl) -> list[str]:
        """Resolve and return the addresses only if *every* one is public; raise otherwise."""
        ip = _parse_ip(checked.host)
        if ip is not None:
            return [ip.compressed]
        try:
            async with asyncio.timeout(self._timeout):
                addresses = await self._resolver(checked.host, checked.port)
        except TimeoutError:
            raise UrlRejectedError("Host name resolution timed out.") from None
        except (OSError, UnicodeError, ValueError):
            raise UrlRejectedError("Host name could not be resolved.") from None
        if not addresses:
            raise UrlRejectedError("Host name could not be resolved.")
        public: set[str] = set()
        for address in addresses:
            parsed = _parse_ip(str(address))
            if parsed is None or not _is_public_ip(parsed):
                # Mixed answers are rejected too: a rebinding attacker controls which one is used.
                raise UrlRejectedError("Host name resolves to a private, loopback or reserved address.")
            public.add(parsed.compressed)
        return sorted(public)

    async def validate(self, raw: str) -> ValidationResult:
        result = ValidationResult(url=raw)
        try:
            checked = check_url(raw)
        except UrlRejectedError as exc:
            result.add("structure", False, exc.reason)
            return result
        result.normalized_url = checked.url
        result.add("structure", True, "Scheme, host, port and format are acceptable.")
        try:
            result.resolved_addresses = await self.resolve_public(checked)
        except UrlRejectedError as exc:
            result.add("dns", False, exc.reason)
            return result
        result.add("dns", True, "Every resolved address is publicly routable.")
        result.valid = True
        return result

    async def validate_redirect(self, current_url: str, location: str, hop: int) -> ValidationResult:
        """For future fetchers: check one redirect hop before following it."""
        target = urljoin(current_url, location)
        if hop > MAX_REDIRECTS:
            result = ValidationResult(url=target)
            result.add("redirects", False, f"More than {MAX_REDIRECTS} redirects.")
            return result
        return await self.validate(target)


def get_url_validator() -> UrlValidator:
    """FastAPI dependency (overridden in tests)."""
    return UrlValidator()
