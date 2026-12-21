"""robots.txt (RFC 9309): parsing, matching, response policy and a per-origin cache.

robots.txt is a courtesy protocol, *not* a security boundary: the SSRF checks and the domain
allowlist in ``fetcher``/``scope`` are what keep the crawler on authorised hosts. robots.txt is
only ever fetched through ``SafeFetcher``, so a redirect cannot lead it off the allowlist.

Matching (RFC 9309 section 2.2):
* Groups are selected by the crawler's product token (the User-Agent up to the first ``/``),
  compared case-insensitively. All groups naming the token are merged; otherwise all ``*``
  groups are merged; otherwise everything is allowed.
* The most specific (longest) matching rule wins; on a tie ``Allow`` wins. ``*`` matches any
  sequence, ``$`` at the end anchors the end of the path. An empty ``Disallow`` matches nothing.
* Paths and patterns are compared in one canonical percent-encoding (UTF-8, uppercase hex,
  unreserved characters decoded), so ``/caf%C3%A9`` and ``/café`` are the same path.
* Matching is a linear wildcard scan, never a regular expression (no backtracking blow-up).

Response handling (``rules_from_response``; "strict" is the stricter configured policy):

====================  ==========================  ==========================
Response              respect                     strict
====================  ==========================  ==========================
200, parsable         rules apply                 rules apply
200, binary/invalid   disallow all                disallow all
404, 410              allow all (no robots.txt)   allow all
401, 403              disallow all *              disallow all
other 4xx             allow all (RFC 9309)        disallow all
429, 5xx              disallow all (retry later)  disallow all
other status          disallow all                disallow all
timeout, DNS, network disallow all                disallow all
redirect off-domain,  disallow all                disallow all
too many redirects
larger than 500 KiB   disallow all *              disallow all
====================  ==========================  ==========================

\\* stricter than RFC 9309, which allows crawling after 401/403 and asks to parse the first
500 KiB of an oversized file. Failures are cached for a short time only and recorded as job
events; applicable disallows are never silently ignored.
"""

import re
import string
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit

from app.modules.crawling import constants as c
from app.modules.crawling.constants import RobotsPolicy

_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
# Characters left as they are in a path (RFC 3986 pchar, "/" and "?"); everything else is encoded.
_SAFE = frozenset(string.ascii_letters + string.digits + "-._~!$&'()*+,;=:@/?%")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_TOKEN = re.compile(r"^[A-Za-z_-]+")
FAILURE_CACHE_SECONDS = 600.0


class RobotsOutcome(StrEnum):
    RULES = "rules"
    ALLOW_ALL = "allow_all"
    DISALLOW_ALL = "disallow_all"


def canonical_path(value: str) -> str:
    """Canonical percent-encoding used for both paths and patterns."""

    def unescape(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    encoded = []
    for char in value:
        if char in _SAFE:
            encoded.append(char)
        else:
            encoded.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
    out = _ESCAPE.sub(unescape, "".join(encoded))
    # A "%" not followed by two hex digits is literal: encode it so it cannot start an escape.
    return re.sub(r"%(?![0-9A-F]{2})", "%25", out)


def _wildcard_match(pattern: str, text: str) -> bool:
    """Full match of ``pattern`` ('*' = any sequence) against ``text``, without backtracking."""
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pattern) and pattern[p] != "*" and pattern[p] == text[t]:
            p += 1
            t += 1
        elif p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif star != -1:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


@dataclass(frozen=True, slots=True)
class Rule:
    allow: bool
    pattern: str  # canonical; may end with "$"

    def matches(self, path: str) -> bool:
        if self.pattern.endswith("$"):
            return _wildcard_match(self.pattern[:-1], path)
        return _wildcard_match(self.pattern + "*", path)

    @property
    def specificity(self) -> int:
        return len(self.pattern)


@dataclass(slots=True)
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


@dataclass(slots=True)
class RobotsFile:
    groups: list[_Group] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)


def parse_robots(text: str) -> RobotsFile:
    """Lenient line parser: unknown or malformed lines are ignored, as RFC 9309 asks."""
    robots = RobotsFile()
    current: _Group | None = None
    last_was_agent = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if current is None or not last_was_agent:
                current = _Group()
                robots.groups.append(current)
            current.agents.append(value.lower())
            last_was_agent = True
            continue
        if key == "sitemap":
            if value and len(robots.sitemaps) < c.SITEMAP_MAX_FILES:
                robots.sitemaps.append(value)
            continue  # not part of any group
        last_was_agent = False
        if current is None:
            continue  # rules before any user-agent line belong to no group
        if key in ("allow", "disallow"):
            if value and len(value) <= 2048:
                current.rules.append(Rule(allow=key == "allow", pattern=canonical_path(value)))
        elif key == "crawl-delay":
            try:
                delay = float(value)
            except ValueError:
                continue
            if delay >= 0 and delay == delay:  # not NaN
                current.crawl_delay = delay
    return robots


def product_token(user_agent: str) -> str:
    match = _TOKEN.match(user_agent.strip())
    return match.group(0).lower() if match else ""


@dataclass(frozen=True, slots=True)
class RobotsRules:
    outcome: RobotsOutcome
    rules: tuple[Rule, ...] = ()
    crawl_delay: float | None = None
    sitemaps: tuple[str, ...] = ()
    reason: str = ""  # status code or error code, for job events

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        path = parts.path or "/"
        if path == "/robots.txt":
            return True  # always implicitly allowed
        if self.outcome is RobotsOutcome.ALLOW_ALL:
            return True
        if self.outcome is RobotsOutcome.DISALLOW_ALL:
            return False
        target = canonical_path(path + (f"?{parts.query}" if parts.query else ""))
        best: Rule | None = None
        for rule in self.rules:
            if not rule.matches(target):
                continue
            if (
                best is None
                or rule.specificity > best.specificity
                or (rule.specificity == best.specificity and rule.allow and not best.allow)
            ):
                best = rule
        return best is None or best.allow


def select_rules(robots: RobotsFile, user_agent: str) -> RobotsRules:
    token = product_token(user_agent)
    named = [g for g in robots.groups if token and any(product_token(a) == token for a in g.agents)]
    groups = named or [g for g in robots.groups if "*" in g.agents]
    rules = tuple(rule for g in groups for rule in g.rules)
    delays = [g.crawl_delay for g in groups if g.crawl_delay is not None]
    return RobotsRules(
        outcome=RobotsOutcome.RULES,
        rules=rules,
        crawl_delay=max(delays) if delays else None,
        sitemaps=tuple(robots.sitemaps),
        reason="200",
    )


def rules_from_response(
    status: int | None,
    body: bytes | None,
    *,
    policy: RobotsPolicy,
    user_agent: str,
    error_code: str | None = None,
) -> RobotsRules:
    """Apply the response table above. ``error_code`` is set when no response was received."""
    strict = policy is RobotsPolicy.STRICT
    if error_code is not None or status is None:
        return RobotsRules(RobotsOutcome.DISALLOW_ALL, reason=error_code or "no_response")
    if status == 200:
        data = body or b""
        if b"\x00" in data[:4096]:
            return RobotsRules(RobotsOutcome.DISALLOW_ALL, reason="invalid_body")
        text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
        return select_rules(parse_robots(text), user_agent)
    if status in (404, 410):
        return RobotsRules(RobotsOutcome.ALLOW_ALL, reason=str(status))
    if status in (401, 403):
        return RobotsRules(RobotsOutcome.DISALLOW_ALL, reason=str(status))
    if 400 <= status < 500 and status != 429:
        outcome = RobotsOutcome.DISALLOW_ALL if strict else RobotsOutcome.ALLOW_ALL
        return RobotsRules(outcome, reason=str(status))
    return RobotsRules(RobotsOutcome.DISALLOW_ALL, reason=str(status))  # 429, 5xx, anything else


@dataclass(slots=True)
class RobotsCache:
    """Per-origin cache with expiry: 24 h for a received file, 10 min for failures."""

    clock: Callable[[], float] = time.monotonic
    _entries: dict[str, tuple[float, RobotsRules]] = field(default_factory=dict)

    def get(self, origin: str) -> RobotsRules | None:
        entry = self._entries.get(origin)
        if entry is None:
            return None
        if entry[0] <= self.clock():
            del self._entries[origin]
            return None
        return entry[1]

    def put(self, origin: str, rules: RobotsRules) -> None:
        failed = rules.outcome is RobotsOutcome.DISALLOW_ALL and not rules.reason.isdigit()
        ttl = (
            FAILURE_CACHE_SECONDS
            if failed or rules.reason in {"429"} or rules.reason.startswith("5")
            else (c.ROBOTS_CACHE_SECONDS)
        )
        self._entries[origin] = (self.clock() + ttl, rules)


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
