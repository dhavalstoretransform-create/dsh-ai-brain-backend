"""URL normalisation and SSRF protection (no network: DNS is a fake resolver)."""

import asyncio

import pytest

from app.modules.knowledge.url_validation import (
    MAX_REDIRECTS,
    UrlRejectedError,
    UrlValidator,
    check_url,
    is_secret_param,
    normalize_url,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- Normalisation ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://DoctorSarahHensley.com", "https://doctorsarahhensley.com/"),
        ("https://doctorsarahhensley.com:443/", "https://doctorsarahhensley.com/"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("  https://example.com/a#section  ", "https://example.com/a"),
        ("https://example.com/p?utm_source=x&b=2&a=1&fbclid=y", "https://example.com/p?a=1&b=2"),
        ("https://www.youtube.com/@Dr.SarahHensley", "https://www.youtube.com/@Dr.SarahHensley"),
        ("https://castbox.fm/channel/6340800?country=us", "https://castbox.fm/channel/6340800?country=us"),
        ("https://bücher.example/", "https://xn--bcher-kva.example/"),
        ("https://example.com/Path/Case/", "https://example.com/Path/Case/"),  # path case is kept
        ("https://example.com/a/../b/./c", "https://example.com/b/c"),  # dot segments removed
        ("https://example.com/a/..", "https://example.com/"),
        ("https://example.com/%2e%2e/x", "https://example.com/x"),  # encoded dots too
        ("https://example.com/%7euser/%2f", "https://example.com/~user/%2F"),  # escapes canonical
        ("https://example.com/?b=&a=1", "https://example.com/?a=1&b="),
        ("http://example.com:080/", "http://example.com/"),
        ("HTTP://[2606:4700:4700:0:0:0:0:1111]/", "http://[2606:4700:4700::1111]/"),
        ("https://Bücher.Example./x", "https://xn--bcher-kva.example/x"),
        ("https://xn--bcher-kva.example/", "https://xn--bcher-kva.example/"),
    ],
)
def test_normalization(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


def test_normalization_is_idempotent() -> None:
    once = normalize_url("HTTPS://Example.com:443/a?b=1&a=2&utm_medium=z#f")
    assert normalize_url(once) == once


# --- Structural rejection (no DNS) --------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://example.com/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "gopher://example.com",
        "example.com/no-scheme",
        "https://user:secret@example.com/",
        "https://user@example.com/",
        "https://example.com:8080/",
        "https://example.com:22/",
        "https://example.com:99999/",
        "https://exa mple.com/",
        "https://example.com/a\\b",
        "https://",
        "https://[::1",
        "",
        "http://example.com:0/",  # port 0 is not "no port"
        "http://example.com:+80/",
        "https://example.com:-1/",
        "//example.com/",  # scheme-relative
        "https:example.com",
        "https://example.com@evil.example/",  # credentials-style confusion
        "https://evil.example\\@example.com/",
        "https://" + "a" * 2050 + ".com/",
        "https://example.com/" + "a" * 2048,
        "http://exa\tmple.com/",
        "http://example.com/\x00",
    ],
)
def test_structurally_invalid_urls(raw: str) -> None:
    with pytest.raises(UrlRejectedError):
        check_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "http://localhost/",
        "http://LOCALHOST./admin",
        "http://app.localhost/",
        "http://printer.local/",
        "http://db.internal/",
        "http://intranet/",  # single label
        "http://127.0.0.1/",
        "http://127.1/",  # short numeric form
        "http://2130706433/",  # decimal form of 127.0.0.1
        "http://0x7f.0.0.1/",
        "http://0.0.0.0/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.10/",
        "http://100.64.0.1/",  # carrier-grade NAT
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata (link-local)
        "http://[::1]/",
        "http://[fe80::1]/",  # IPv6 link-local
        "http://[fc00::1]/",  # IPv6 unique local (private)
        "http://[::ffff:127.0.0.1]/",  # IPv4-mapped loopback
        "http://[::ffff:10.0.0.1]/",
        "http://224.0.0.1/",  # multicast
        "http://240.0.0.1/",  # reserved
    ],
)
def test_internal_destinations_are_rejected_without_dns(raw: str) -> None:
    with pytest.raises(UrlRejectedError):
        check_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "http://%31%32%37.0.0.1/",  # percent-encoded 127 (some clients decode hosts)
        "http://exa%2Emple.com/",
        "http://127%E3%80%820.0.1/",  # percent-encoded ideographic full stop
        "http://[2606:4700::1%25eth0]/",  # IPv6 zone identifier
        "http://[fe80::1%25eth0]/",
        "http://[8.8.8.8]/",  # IPv4 in brackets
        "http://[example.com]/",
        "http://foo_bar.example.com/",  # not an RFC 1123 name
        "http://-bad.example.com/",
        "http://bad-.example.com/",
        "http://a..b.example.com/",
        "http://" + "a" * 64 + ".example.com/",  # label over 63 characters
        "http://" + ".".join(["abcdefghi"] * 26) + ".com/",  # name over 253 characters
        "http://example.123/",  # numeric last label
        "http://xn--.example.com/",  # invalid punycode
        "https://stra\u00dfe.de/",  # IDNA 2003 and 2008 disagree
        "http://exam\u200bple.com/",  # zero-width space
        "http://\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45.com/",  # fullwidth letters
        "http://\uff11\uff12\uff17.0.0.1/",  # fullwidth digits
        "http://127\u30020\u30020\u30021/",  # ideographic full stops
        "http://0177.0.0.1/",  # octal
        "http://0x7f000001/",  # hex
        "http://017700000001/",  # octal integer
        "http://127.0.1/",
        "http://010.0.0.1/",  # leading zeros
    ],
)
def test_ambiguous_host_forms_are_rejected(raw: str) -> None:
    with pytest.raises(UrlRejectedError):
        check_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "http://[::]/",  # unspecified
        "http://[::7f00:1]/",  # IPv4-compatible loopback (deprecated form)
        "http://[::ffff:7f00:1]/",  # IPv4-mapped, hex notation
        "http://[::ffff:169.254.169.254]/",
        "http://[64:ff9b::7f00:1]/",  # NAT64 of 127.0.0.1
        "http://[64:ff9b::a00:1]/",  # NAT64 of 10.0.0.1
        "http://[2002:7f00:1::]/",  # 6to4 of 127.0.0.1
        "http://[2002:c0a8:101::]/",  # 6to4 of 192.168.1.1
        "http://[2001::1]/",  # Teredo
        "http://[2001:db8::1]/",  # documentation range
        "http://[ff02::1]/",  # IPv6 multicast
        "http://[fec0::1]/",  # deprecated site-local
        "http://[100::1]/",  # discard prefix
        "http://192.0.2.1/",  # TEST-NET-1
        "http://198.18.0.1/",  # benchmarking
        "http://192.0.0.1/",  # IETF protocol assignments
        "http://255.255.255.255/",  # broadcast
        "http://127.255.255.254/",
        "http://172.31.255.255/",
    ],
)
def test_more_non_public_ip_literals_are_rejected(raw: str) -> None:
    with pytest.raises(UrlRejectedError):
        check_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "https://8.8.8.8/",
        "https://[2606:4700:4700::1111]/",
        "https://[64:ff9b::808:808]/",  # NAT64 of a public address
        "https://[::ffff:8.8.8.8]/",
        "https://1.1.1.1.example.com/",  # digits inside a real domain are fine
        "https://0x7f.example.com/",
    ],
)
def test_public_literals_and_hosts_are_allowed(raw: str) -> None:
    assert check_url(raw).url


def test_public_ip_literal_is_allowed() -> None:
    assert check_url("https://93.184.216.34/").host == "93.184.216.34"


def test_rejection_reason_is_reported_on_the_field() -> None:
    with pytest.raises(UrlRejectedError) as info:
        check_url("http://10.0.0.1/", field_name="base_url")
    assert info.value.details == [{"field": "base_url", "message": info.value.reason}]


# --- DNS validation -----------------------------------------------------------------------------


def resolver_for(answers: dict[str, list[str]], calls: list[str] | None = None):
    async def resolve(host: str, port: int) -> list[str]:
        if calls is not None:
            calls.append(host)
        if host not in answers:
            raise OSError("NXDOMAIN")
        return answers[host]

    return resolve


async def test_public_host_is_valid_and_no_fetch_happens() -> None:
    validator = UrlValidator(resolver_for({"doctorsarahhensley.com": ["93.184.216.34"]}))
    result = await validator.validate("https://DoctorSarahHensley.com")
    assert result.valid and result.normalized_url == "https://doctorsarahhensley.com/"
    assert result.resolved_addresses == ["93.184.216.34"]
    assert result.fetch_performed is False
    assert [c["check"] for c in result.checks] == ["structure", "dns"]


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["192.168.0.7"],
        ["169.254.169.254"],
        ["::1"],
        ["fd12:3456::1"],
        ["fe80::abcd"],
        ["::ffff:192.168.0.1"],
        ["93.184.216.34", "10.0.0.1"],  # mixed answer: a rebinding attacker picks which is used
    ],
)
async def test_hosts_resolving_to_internal_addresses_are_invalid(addresses: list[str]) -> None:
    validator = UrlValidator(resolver_for({"evil.example.com": addresses}))
    result = await validator.validate("https://evil.example.com/")
    assert not result.valid
    assert result.checks[-1]["check"] == "dns" and result.checks[-1]["passed"] is False
    assert result.resolved_addresses == []  # internal addresses are never echoed back


@pytest.mark.parametrize(
    "addresses",
    [
        [],  # empty answer
        ["not-an-ip"],
        ["fe80::1%eth0"],  # zone-scoped answer
        ["64:ff9b::a9fe:a9fe"],  # NAT64 of the cloud metadata address
        ["::ffff:127.0.0.1"],
        ["0.0.0.0"],  # noqa: S104 - a hostile DNS answer, not a bind address
    ],
)
async def test_suspicious_dns_answers_are_invalid(addresses: list[str]) -> None:
    validator = UrlValidator(resolver_for({"odd.example.com": addresses}))
    result = await validator.validate("https://odd.example.com/")
    assert not result.valid and result.resolved_addresses == []


async def test_resolver_errors_are_reported_not_raised() -> None:
    for error in (OSError("boom"), UnicodeError("bad"), ValueError("bad")):

        async def failing(host: str, port: int, error: Exception = error) -> list[str]:
            raise error

        result = await UrlValidator(failing).validate("https://example.com/")
        assert not result.valid and result.checks[-1]["check"] == "dns"


async def test_resolved_addresses_are_deduplicated_and_normalized() -> None:
    validator = UrlValidator(
        resolver_for({"dual.example.com": ["2606:4700:4700:0:0:0:0:1111", "8.8.8.8", "8.8.8.8"]})
    )
    result = await validator.validate("https://dual.example.com/")
    assert result.valid and result.resolved_addresses == ["2606:4700:4700::1111", "8.8.8.8"]


async def test_resolver_receives_the_ascii_host_and_port() -> None:
    seen: list[tuple[str, int]] = []

    async def resolve(host: str, port: int) -> list[str]:
        seen.append((host, port))
        return ["93.184.216.34"]

    assert (await UrlValidator(resolve).validate("http://Bücher.example/")).valid
    assert seen == [("xn--bcher-kva.example", 80)]


async def test_ip_literal_skips_dns() -> None:
    calls: list[str] = []
    result = await UrlValidator(resolver_for({}, calls)).validate("https://93.184.216.34/")
    assert result.valid and calls == []


def test_structural_check_needs_no_event_loop_or_network() -> None:
    """check_url is synchronous and pure: usable in schemas, workers and tests alike."""
    assert check_url("https://example.com").port == 443


async def test_unresolvable_and_slow_dns_are_invalid() -> None:
    assert not (await UrlValidator(resolver_for({})).validate("https://nowhere.example.com/")).valid

    async def slow(host: str, port: int) -> list[str]:
        await asyncio.sleep(1)
        return ["93.184.216.34"]

    assert not (await UrlValidator(slow, timeout=0.05).validate("https://slow.example.com/")).valid


async def test_structural_failure_skips_dns() -> None:
    calls: list[str] = []
    result = await UrlValidator(resolver_for({}, calls)).validate("http://169.254.169.254/")
    assert not result.valid and calls == []


async def test_dns_rebinding_each_validation_resolves_again() -> None:
    """A name that was public at registration is re-checked on every validation."""
    answers = {"rebind.example.com": ["93.184.216.34"]}
    validator = UrlValidator(resolver_for(answers))
    assert (await validator.validate("https://rebind.example.com/")).valid
    answers["rebind.example.com"] = ["127.0.0.1"]
    assert not (await validator.validate("https://rebind.example.com/")).valid


async def test_redirect_hops_are_validated_like_any_url() -> None:
    validator = UrlValidator(resolver_for({"good.example.com": ["93.184.216.34"]}))
    ok = await validator.validate_redirect("https://good.example.com/a", "/b", hop=1)
    assert ok.valid and ok.normalized_url == "https://good.example.com/b"
    internal = await validator.validate_redirect(
        "https://good.example.com/a", "http://127.0.0.1/admin", hop=1
    )
    assert not internal.valid
    metadata = await validator.validate_redirect(
        "https://good.example.com/", "http://169.254.169.254/", hop=1
    )
    assert not metadata.valid
    too_many = await validator.validate_redirect("https://good.example.com/", "/c", hop=MAX_REDIRECTS + 1)
    assert not too_many.valid and too_many.checks[0]["check"] == "redirects"


async def test_url_pointing_at_internal_target_in_query_is_not_followed() -> None:
    """An open-redirect style URL is only metadata: the validator never requests it."""
    calls: list[str] = []
    validator = UrlValidator(resolver_for({"public.example.com": ["93.184.216.34"]}, calls))
    result = await validator.validate("https://public.example.com/go?to=http://127.0.0.1/")
    assert result.valid and result.fetch_performed is False
    assert calls == ["public.example.com"]  # only the URL's own host was resolved


# --- Secret-style query parameters --------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "token",
        "TOKEN",
        "Token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "oauth_token",
        "session_token",
        "api_key",
        "apikey",
        "API-Key",
        "Api.Key",
        "x-api-key",
        "key",
        "KEY",
        "auth",
        "Authorization",
        "signature",
        "Signature",
        "sig",
        "X-Amz-Signature",
        "x-amz-credential",
        "X-Amz-Security-Token",
        "X-Amz-Date",  # the whole SigV4 family is refused
        "X-Goog-Signature",
        "X-Goog-Credential",
        "AWSAccessKeyId",
        "access_key",
        "secret_key",
        "private_key",
        "client_secret",
        "secret",
        "password",
        "passwd",
        "pwd",
        "credential",
        "credentials",
        "jwt",
        "bearer",
        "hmac",
        "jsessionid",
        "PHPSESSID",
        "token[]",
        "%74oken",  # percent-encoded
        "%2574oken",  # double-encoded
        "api%5Fkey",
        "api+key",
        "\uff54\uff4f\uff4b\uff45\uff4e",  # fullwidth "token"
    ],
)
def test_secret_parameter_names_are_detected(name: str) -> None:
    assert is_secret_param(name)


@pytest.mark.parametrize(
    "name",
    [
        "country",
        "q",
        "page",
        "page_size",
        "pageToken",  # pagination cursor
        "nextPageToken",
        "v",
        "list",
        "t",
        "id",
        "episode",
        "lang",
        "format",
        "author",
        "authuser",
        "keyword",
        "keys_only",
        "monkey",
        "signin",
        "design",
        "sid",
        "code",
        "ref",
        "hash",
        "",
    ],
)
def test_ordinary_parameter_names_are_not_flagged(name: str) -> None:
    assert not is_secret_param(name)


@pytest.mark.parametrize(
    "raw",
    [
        "https://feeds.example.com/p.xml?token=SECRETVALUE",
        "https://feeds.example.com/p.xml?country=us&Token=SECRETVALUE",
        "https://feeds.example.com/p.xml?ACCESS_TOKEN=SECRETVALUE",
        "https://feeds.example.com/p.xml?%61ccess_token=SECRETVALUE",
        "https://feeds.example.com/p.xml?api%2Dkey=SECRETVALUE",
        "https://feeds.example.com/p.xml?token",  # no value is still refused
        "https://feeds.example.com/p.xml?token=",
        "https://feeds.example.com/p.xml?a=1;key=SECRETVALUE",  # ';' separator
        "https://feeds.example.com/p.xml?a=1&&sig=SECRETVALUE",
        "https://b.s3.amazonaws.com/o?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=SECRETVALUE",
        "https://storage.googleapis.com/b/o?X-Goog-Signature=SECRETVALUE",
        "https://example.com/?utm_source=x&password=SECRETVALUE",
    ],
)
def test_urls_with_secret_parameters_are_rejected_without_echo(raw: str) -> None:
    with pytest.raises(UrlRejectedError) as info:
        check_url(raw, field_name="base_url")
    error = info.value
    assert "credential" in error.reason
    assert "SECRETVALUE" not in error.reason and "SECRETVALUE" not in str(error.details)
    # One fixed message whatever the input: neither the parameter name nor its value is echoed.
    with pytest.raises(UrlRejectedError) as reference:
        check_url("https://example.com/?x-api-key=OTHER")
    assert error.reason == reference.value.reason


@pytest.mark.parametrize(
    "raw",
    [
        "https://castbox.fm/channel/6340800?country=us",
        "https://www.youtube.com/watch?v=abc123&list=PL1&t=42",
        "https://example.com/search?q=api+key+rotation",  # secret words in a *value* are fine
        "https://example.com/p?keyword=token&author=sig",
        "https://www.googleapis.com/youtube/v3/x?pageToken=CAUQAA",
        "https://example.com/#access_token=dropped",  # fragments are removed, never stored
    ],
)
def test_ordinary_query_strings_are_accepted(raw: str) -> None:
    assert check_url(raw).url


def test_fragment_secrets_are_never_kept() -> None:
    assert normalize_url("https://example.com/cb#access_token=SECRETVALUE") == "https://example.com/cb"


async def test_validator_reports_secret_parameters_as_structure_failure() -> None:
    calls: list[str] = []
    result = await UrlValidator(resolver_for({}, calls)).validate("https://example.com/?token=SECRETVALUE")
    assert not result.valid and result.checks[0]["check"] == "structure"
    assert result.normalized_url is None and calls == []
    assert "SECRETVALUE" not in str(result.checks)
