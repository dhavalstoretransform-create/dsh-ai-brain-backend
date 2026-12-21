"""robots.txt: RFC 9309 matching, response policy table and cache expiry."""

import pytest

from app.modules.crawling.constants import RobotsPolicy
from app.modules.crawling.robots import (
    RobotsCache,
    RobotsOutcome,
    RobotsRules,
    _wildcard_match,
    canonical_path,
    parse_robots,
    product_token,
    rules_from_response,
    select_rules,
)

UA = "DSH-AI-Brain-Crawler/0.1"


def rules(text: str, ua: str = UA) -> RobotsRules:
    return select_rules(parse_robots(text), ua)


def allowed(text: str, path: str, ua: str = UA) -> bool:
    return rules(text, ua).allowed(f"https://example.com{path}")


# --- User-agent selection -------------------------------------------------------------------------


def test_product_token() -> None:
    assert product_token("DSH-AI-Brain-Crawler/0.1 (+info)") == "dsh-ai-brain-crawler"
    assert product_token("Googlebot") == "googlebot"


def test_specific_group_overrides_star() -> None:
    text = "User-agent: *\nDisallow: /\n\nUser-agent: dsh-ai-brain-crawler\nAllow: /\n"
    assert allowed(text, "/page")
    assert not allowed(text, "/page", ua="OtherBot/1.0")


def test_ua_matching_is_case_insensitive_and_ignores_version() -> None:
    text = "User-agent: DSH-AI-Brain-Crawler/9.9\nDisallow: /private\n"
    assert not allowed(text, "/private/x")


def test_ua_does_not_match_by_substring() -> None:
    text = "User-agent: dsh\nDisallow: /\n"
    assert allowed(text, "/anything")


def test_multiple_matching_groups_are_merged() -> None:
    text = (
        "User-agent: dsh-ai-brain-crawler\nDisallow: /a\n\nUser-agent: dsh-ai-brain-crawler\nDisallow: /b\n"
    )
    assert not allowed(text, "/a") and not allowed(text, "/b") and allowed(text, "/c")


def test_group_with_several_agents() -> None:
    text = "User-agent: otherbot\nUser-agent: dsh-ai-brain-crawler\nDisallow: /x\n"
    assert not allowed(text, "/x")


def test_no_matching_group_allows_everything() -> None:
    assert allowed("User-agent: otherbot\nDisallow: /\n", "/x")


def test_rules_before_any_user_agent_are_ignored() -> None:
    assert allowed("Disallow: /\nUser-agent: *\nAllow: /\n", "/x")


# --- Rule precedence -------------------------------------------------------------------------------


def test_longest_match_wins() -> None:
    text = "User-agent: *\nDisallow: /docs\nAllow: /docs/public\n"
    assert allowed(text, "/docs/public/a")
    assert not allowed(text, "/docs/private")


def test_longer_disallow_beats_shorter_allow() -> None:
    text = "User-agent: *\nAllow: /a\nDisallow: /a/b\n"
    assert not allowed(text, "/a/b/c") and allowed(text, "/a/c")


def test_allow_wins_a_tie() -> None:
    text = "User-agent: *\nDisallow: /page\nAllow: /page\n"
    assert allowed(text, "/page")


def test_empty_disallow_matches_nothing() -> None:
    assert allowed("User-agent: *\nDisallow:\n", "/anything")


def test_robots_txt_itself_is_always_allowed() -> None:
    assert allowed("User-agent: *\nDisallow: /\n", "/robots.txt")


# --- Wildcards and end anchors ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "path", "match"),
    [
        ("/*.pdf$", "/files/a.pdf", True),
        ("/*.pdf$", "/files/a.pdf?x=1", False),
        ("/*.pdf$", "/files/a.pdfx", False),
        ("/*.pdf", "/files/a.pdfx", True),
        ("/private*/", "/private-area/x", True),
        ("/fish$", "/fish", True),
        ("/fish$", "/fish/", False),
        ("/*?sessionid=", "/a?sessionid=1", True),
        ("/a*b*c", "/aXXbYYc/zz", True),
        ("/a*b*c", "/aXXcYYb", False),
    ],
)
def test_wildcards_and_anchor(pattern: str, path: str, match: bool) -> None:
    assert allowed(f"User-agent: *\nDisallow: {pattern}\n", path) is not match


def test_wildcard_matching_is_linear_on_adversarial_input() -> None:
    pattern = "*a" * 200 + "b"
    assert not _wildcard_match(pattern, "a" * 2000)  # returns quickly (no regex backtracking)


# --- Percent-encoding ---------------------------------------------------------------------------------


def test_canonical_path_encodes_unicode_and_uppercases_escapes() -> None:
    assert canonical_path("/café") == "/caf%C3%A9"
    assert canonical_path("/caf%c3%a9") == "/caf%C3%A9"
    assert canonical_path("/%7Euser") == "/~user"  # unreserved escape decoded
    assert canonical_path("/a%2Fb") == "/a%2Fb"  # reserved escape kept
    assert canonical_path("/100%") == "/100%25"


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("/café", "/caf%C3%A9/x"),
        ("/caf%C3%A9", "/caf%C3%A9"),
        ("/caf%c3%a9", "/caf%C3%A9"),
        ("/%7Ejoe", "/~joe"),
    ],
)
def test_percent_encoded_patterns_match_equivalent_paths(pattern: str, path: str) -> None:
    assert not allowed(f"User-agent: *\nDisallow: {pattern}\n", path)


def test_encoded_slash_is_not_a_slash() -> None:
    assert allowed("User-agent: *\nDisallow: /a/b\n", "/a%2Fb")


# --- Parsing details --------------------------------------------------------------------------------


def test_comments_case_and_whitespace() -> None:
    text = "# comment\nUSER-AGENT : *  # inline\n  disallow :  /x # why\n"
    assert not allowed(text, "/x/y")


def test_crawl_delay_and_sitemaps() -> None:
    text = "Sitemap: https://example.com/s.xml\nUser-agent: *\nCrawl-delay: 2.5\nDisallow: /x\n"
    result = rules(text)
    assert result.crawl_delay == 2.5 and result.sitemaps == ("https://example.com/s.xml",)


@pytest.mark.parametrize("value", ["abc", "-1", "nan"])
def test_invalid_crawl_delay_is_ignored(value: str) -> None:
    assert rules(f"User-agent: *\nCrawl-delay: {value}\n").crawl_delay is None


def test_malformed_lines_are_ignored() -> None:
    text = "this is not robots\n<html><body>Not found</body></html>\nUser-agent: *\nDisallow: /x\n"
    assert not allowed(text, "/x") and allowed(text, "/y")


# --- Response policy (fail-closed table) ------------------------------------------------------------


def outcome(status: int | None, body: bytes | None = b"", policy: RobotsPolicy = RobotsPolicy.RESPECT, **kw):
    return rules_from_response(status, body, policy=policy, user_agent=UA, **kw).outcome


@pytest.mark.parametrize(
    ("status", "respect", "strict"),
    [
        (404, RobotsOutcome.ALLOW_ALL, RobotsOutcome.ALLOW_ALL),
        (410, RobotsOutcome.ALLOW_ALL, RobotsOutcome.ALLOW_ALL),
        (401, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (403, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (400, RobotsOutcome.ALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (451, RobotsOutcome.ALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (429, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (500, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (503, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (204, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
        (304, RobotsOutcome.DISALLOW_ALL, RobotsOutcome.DISALLOW_ALL),
    ],
)
def test_status_table(status: int, respect: RobotsOutcome, strict: RobotsOutcome) -> None:
    assert outcome(status) is respect
    assert outcome(status, policy=RobotsPolicy.STRICT) is strict


@pytest.mark.parametrize(
    "code",
    ["timeout", "dns_failed", "connect_error", "domain_not_allowed", "too_many_redirects", "too_large"],
)
def test_fetch_failures_disallow_everything(code: str) -> None:
    result = rules_from_response(None, None, policy=RobotsPolicy.RESPECT, user_agent=UA, error_code=code)
    assert result.outcome is RobotsOutcome.DISALLOW_ALL and result.reason == code
    assert not result.allowed("https://example.com/")


def test_binary_body_disallows_everything() -> None:
    assert outcome(200, b"\x00\x01\x02binary") is RobotsOutcome.DISALLOW_ALL


def test_200_applies_rules_and_bom_is_stripped() -> None:
    result = rules_from_response(
        200, b"\xef\xbb\xbfUser-agent: *\nDisallow: /x\n", policy=RobotsPolicy.STRICT, user_agent=UA
    )
    assert result.outcome is RobotsOutcome.RULES and not result.allowed("https://example.com/x")


# --- Cache --------------------------------------------------------------------------------------------


def test_cache_expiry() -> None:
    now = [0.0]
    cache = RobotsCache(clock=lambda: now[0])
    ok = rules_from_response(
        200, b"User-agent: *\nDisallow: /x\n", policy=RobotsPolicy.RESPECT, user_agent=UA
    )
    failed = rules_from_response(None, None, policy=RobotsPolicy.RESPECT, user_agent=UA, error_code="timeout")
    server_error = rules_from_response(503, b"", policy=RobotsPolicy.RESPECT, user_agent=UA)
    cache.put("a", ok)
    cache.put("b", failed)
    cache.put("c", server_error)
    now[0] = 601
    assert cache.get("a") is ok and cache.get("b") is None and cache.get("c") is None
    now[0] = 24 * 3600 + 1
    assert cache.get("a") is None
