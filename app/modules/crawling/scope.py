"""Crawl scope: domain allowlist, URL acceptance, include/exclude patterns and trap guards.

Domain matching compares parsed, IDNA-normalised host names *exactly*. There is no suffix
matching at run time: ``evil-example.com``, ``example.com.attacker.com`` and
``attacker-example.com`` never match ``example.com``, and ``www.example.com`` matches only when it
is listed explicitly as an approved subdomain. ``is_subdomain_of`` compares whole labels and is
used only to validate configured subdomains.

Every candidate URL first goes through ``url_validation.check_url`` (scheme, port, credentials,
IP literals, secret query parameters, normalisation), so the crawler never accepts a URL the
source registry would refuse. Patterns are shell-style globs on the path (``fnmatch``), not
regular expressions, so an operator-supplied pattern cannot cause catastrophic backtracking.
"""

import hashlib
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from urllib.parse import urljoin, urlsplit

from app.modules.crawling import constants as c
from app.modules.knowledge.url_validation import UrlRejectedError, check_url

UNSUPPORTED_SCHEMES = ("javascript:", "data:", "mailto:", "file:", "tel:", "ftp:", "vbscript:", "blob:")


class ScopeRejected(Exception):
    """A URL is outside the crawl scope. ``reason`` is a short code, safe to log and show."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def normalize_host(value: str, *, field_name: str = "allowed_domains") -> str:
    """Normalise one configured host name (IDNA, lowercase, no port/path/IP literal)."""
    raw = value.strip().rstrip(".")
    if not raw or any(ch in raw for ch in "/:@?#[]\\ ") or "*" in raw:
        raise UrlRejectedError("Domain must be a plain host name such as example.com.", field_name)
    checked = check_url(f"https://{raw}/", field_name=field_name)
    if checked.host.replace(".", "").isdigit() or ":" in checked.host:
        raise UrlRejectedError("Domain must be a host name, not an IP address.", field_name)
    return checked.host


def is_subdomain_of(host: str, domain: str) -> bool:
    """True when ``host`` is a strict subdomain of ``domain``, compared label by label."""
    host_labels, domain_labels = host.split("."), domain.split(".")
    return len(host_labels) > len(domain_labels) and host_labels[-len(domain_labels) :] == domain_labels


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class CrawlScope:
    allowed_hosts: frozenset[str]
    include_patterns: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "CrawlScope":
        hosts = frozenset([*snapshot["allowed_domains"], *snapshot.get("allowed_subdomains", [])])
        return cls(
            allowed_hosts=hosts,
            include_patterns=tuple(snapshot.get("include_patterns", [])),
            exclude_patterns=tuple(snapshot.get("exclude_patterns", [])),
        )

    def host_allowed(self, host: str) -> bool:
        return host in self.allowed_hosts

    def check(self, raw: str, *, base: str | None = None) -> str:
        """Return the normalised URL if it is in scope; raise ``ScopeRejected`` otherwise.

        ``base``: resolve a relative reference against this (already validated) URL first.
        """
        candidate = (raw or "").strip()
        if not candidate:
            raise ScopeRejected("empty")
        if candidate.lower().replace("\t", "").replace("\n", "").startswith(UNSUPPORTED_SCHEMES):
            raise ScopeRejected("unsupported_scheme")
        if base is not None:
            try:
                candidate = urljoin(base, candidate)
            except ValueError:
                raise ScopeRejected("malformed") from None
        try:
            checked = check_url(candidate)
        except UrlRejectedError:
            raise ScopeRejected("invalid_url") from None  # the reason may echo input: not kept
        if not self.host_allowed(checked.host):
            raise ScopeRejected("domain_not_allowed")
        path = urlsplit(checked.url).path
        if self.include_patterns and not any(fnmatchcase(path, p) for p in self.include_patterns):
            raise ScopeRejected("not_included")
        if any(fnmatchcase(path, p) for p in self.exclude_patterns):
            raise ScopeRejected("excluded")
        trap = trap_reason(checked.url)
        if trap:
            raise ScopeRejected(trap)
        return checked.url


def trap_reason(url: str) -> str | None:
    """Structural crawler-trap heuristics (deep paths, repeating segments, query explosions)."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) > c.MAX_PATH_SEGMENTS:
        return "path_too_deep"
    if segments and Counter(segments).most_common(1)[0][1] > c.MAX_REPEATED_SEGMENT:
        return "repeating_path"
    if parts.query and parts.query.count("&") + 1 > c.MAX_QUERY_PARAMS:
        return "too_many_query_params"
    return None


@dataclass(slots=True)
class QueryVariantGuard:
    """Caps how many query-string variants of one path a job follows (pagination, calendars)."""

    limit: int = c.MAX_QUERY_VARIANTS_PER_PATH
    _seen: Counter[str] = field(default_factory=Counter)

    def allow(self, url: str) -> bool:
        parts = urlsplit(url)
        if not parts.query:
            return True
        key = f"{parts.netloc}{parts.path}"
        if self._seen[key] >= self.limit:
            return False
        self._seen[key] += 1
        return True
