"""SSRF-safe fetcher: IP pinning, per-request DNS, redirects, proxies, pools, timeouts, sizes."""

import inspect
import zlib

import httpx
import pytest

from app.modules.crawling import fetcher as fetcher_module
from app.modules.crawling.fetcher import BoundedDecoder, FetchError, gunzip_bounded, pinned_request_url
from tests.crawl_helpers import (
    PUBLIC_IP,
    PUBLIC_IP_2,
    PUBLIC_IPV6,
    FakeDns,
    FakeWeb,
    gzipped,
    make_fetcher,
    raw,
    redirect,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def dns() -> FakeDns:
    return FakeDns({"example.com": [PUBLIC_IP], "www.example.com": [PUBLIC_IP_2]})


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


# --- DNS rebinding / IP pinning ------------------------------------------------------------------


async def test_connects_to_validated_ip_keeping_host_and_sni(dns: FakeDns, web: FakeWeb) -> None:
    web.page("example.com", "/a?b=1", "<p>x</p>")
    result = await make_fetcher(dns, web).fetch("https://example.com/a?b=1")
    assert result.status == 200
    seen = web.seen[0]
    assert seen.url_host == PUBLIC_IP  # the connection target is the validated address
    assert seen.host_header == "example.com"  # Host header keeps the name
    assert seen.sni == "example.com"  # TLS SNI / certificate check use the name
    assert seen.path == "/a?b=1"


async def test_ipv6_answer_is_pinned_in_brackets(web: FakeWeb) -> None:
    dns = FakeDns({"example.com": [PUBLIC_IPV6]})
    web.page("example.com", "/", "ok")
    await make_fetcher(dns, web).fetch("https://example.com/")
    assert web.seen[0].url_host == PUBLIC_IPV6
    assert (
        pinned_request_url("https://example.com:443/p?q=1", PUBLIC_IPV6)
        == f"https://[{PUBLIC_IPV6}]:443/p?q=1"
    )


async def test_http_requests_have_no_sni(dns: FakeDns, web: FakeWeb) -> None:
    web.page("example.com", "/", "ok")
    await make_fetcher(dns, web).fetch("http://example.com/")
    assert web.seen[0].sni is None and web.seen[0].host_header == "example.com"


async def test_dns_is_resolved_again_for_every_request(dns: FakeDns, web: FakeWeb) -> None:
    web.page("example.com", "/", "ok")
    fetcher = make_fetcher(dns, web)
    await fetcher.fetch("https://example.com/")
    await fetcher.fetch("https://example.com/")
    assert dns.calls == ["example.com", "example.com"]


async def test_rebinding_to_private_address_is_refused_on_next_request(web: FakeWeb) -> None:
    answers = iter([[PUBLIC_IP], ["127.0.0.1"]])
    dns = FakeDns({"example.com": lambda: next(answers)})
    web.page("example.com", "/", "ok")
    fetcher = make_fetcher(dns, web)
    await fetcher.fetch("https://example.com/")
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch("https://example.com/")
    assert caught.value.code == "dns_rejected"
    assert len(web.seen) == 1  # no connection was made the second time


@pytest.mark.parametrize(
    "answer", [["10.0.0.5"], ["169.254.169.254"], [PUBLIC_IP, "192.168.1.1"], ["::1"], ["::ffff:127.0.0.1"]]
)
async def test_private_or_mixed_answers_are_refused(web: FakeWeb, answer: list[str]) -> None:
    with pytest.raises(FetchError) as caught:
        await make_fetcher(FakeDns({"example.com": answer}), web).fetch("https://example.com/")
    assert caught.value.code == "dns_rejected"
    assert web.seen == []


async def test_unresolvable_host(web: FakeWeb) -> None:
    with pytest.raises(FetchError) as caught:
        await make_fetcher(FakeDns({}), web).fetch("https://example.com/")
    assert caught.value.code == "dns_failed"


async def test_error_codes_never_contain_addresses(web: FakeWeb) -> None:
    with pytest.raises(FetchError) as caught:
        await make_fetcher(FakeDns({"example.com": ["10.1.2.3"]}), web).fetch("https://example.com/")
    assert "10.1.2.3" not in str(caught.value) and "10.1.2.3" not in repr(caught.value.args)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com/",
        "https://evil-example.com/",
        "https://example.com.attacker.com/",
        "https://attacker-example.com/",
        "https://www.example.com/",  # subdomain not listed
        "https://127.0.0.1/",
        "file:///etc/passwd",
        "https://example.com:8080/",
        "https://user:pw@example.com/",
    ],
)
async def test_refuses_urls_outside_allowlist_before_dns(dns: FakeDns, web: FakeWeb, url: str) -> None:
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch(url)
    assert caught.value.code in {"domain_not_allowed", "invalid_url"}
    assert dns.calls == [] and web.seen == []


# --- Redirects ------------------------------------------------------------------------------------


async def test_redirect_is_revalidated_and_repinned(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/old", redirect("https://www.example.com/new"))
    web.page("www.example.com", "/new", "ok")
    result = await make_fetcher(dns, web, {"example.com", "www.example.com"}).fetch("https://example.com/old")
    assert result.url == "https://www.example.com/new" and result.redirects == ["https://www.example.com/new"]
    assert [s.url_host for s in web.seen] == [PUBLIC_IP, PUBLIC_IP_2]
    assert web.seen[1].sni == "www.example.com"
    assert dns.calls == ["example.com", "www.example.com"]


async def test_relative_redirect(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/a/b", redirect("../c", 301))
    web.page("example.com", "/c", "ok")
    result = await make_fetcher(dns, web).fetch("https://example.com/a/b")
    assert result.url == "https://example.com/c"


@pytest.mark.parametrize(
    ("location", "code"),
    [
        ("https://evil.com/", "domain_not_allowed"),
        ("https://example.com.attacker.com/", "domain_not_allowed"),
        ("http://127.0.0.1/admin", "invalid_url"),
        ("http://169.254.169.254/latest/meta-data/", "invalid_url"),
        ("http://[::1]/", "invalid_url"),
        ("file:///etc/passwd", "invalid_url"),
        ("https://example.com:22/", "invalid_url"),
        ("https://example.com/?token=abc", "invalid_url"),
    ],
)
async def test_unsafe_redirect_targets_are_refused(
    dns: FakeDns, web: FakeWeb, location: str, code: str
) -> None:
    web.add("example.com", "/", redirect(location))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/")
    assert caught.value.code == code
    assert len(web.seen) == 1  # the unsafe target was never contacted


async def test_redirect_to_host_that_rebinds_to_private_is_refused(web: FakeWeb) -> None:
    dns = FakeDns({"example.com": [PUBLIC_IP], "www.example.com": ["10.0.0.1"]})
    web.add("example.com", "/", redirect("https://www.example.com/"))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web, {"example.com", "www.example.com"}).fetch("https://example.com/")
    assert caught.value.code == "dns_rejected" and len(web.seen) == 1


async def test_redirect_loop_stops_after_limit(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/loop", redirect("/loop"))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/loop")
    assert caught.value.code == "too_many_redirects"
    assert len(web.seen) == 4  # first request + MAX_REDIRECTS (3) hops


async def test_redirect_without_location(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/", httpx.Response(302))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/")
    assert caught.value.code == "redirect_invalid"


# --- Client configuration: proxies, pools, retries -----------------------------------------------


async def test_new_transport_per_request_no_pool_reuse(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/r", redirect("/x"))
    web.page("example.com", "/x", "ok")
    fetcher = make_fetcher(dns, web)
    await fetcher.fetch("https://example.com/r")
    await fetcher.fetch("https://example.com/x")
    assert web.transports == 3  # one per hop and per request


def test_default_transport_ignores_env_disables_keepalive_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    transport = fetcher_module._default_transport()
    pool = transport._pool
    assert pool._max_keepalive_connections == 0
    assert pool._retries == 0
    assert getattr(pool, "_proxy", None) is None and type(pool).__name__ == "AsyncConnectionPool"


def test_default_transport_verifies_tls_certificate_and_hostname() -> None:
    import ssl

    context = fetcher_module._default_transport()._pool._ssl_context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    # httpcore passes the ``sni_hostname`` extension as server_hostname, so the certificate is
    # checked against the real host name even though the socket connects to the pinned IP.
    import httpcore._async.connection as connection

    assert '"server_hostname": sni_hostname' in inspect.getsource(connection).replace("\n", "")


def test_fetch_client_disables_env_and_redirects() -> None:
    source = inspect.getsource(fetcher_module.SafeFetcher._one_hop)
    assert "trust_env=False" in source and "follow_redirects=False" in source


async def test_timeout_maps_to_code(dns: FakeDns, web: FakeWeb) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    web.add("example.com", "/", slow)
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/")
    assert caught.value.code == "timeout"


async def test_connect_error_maps_to_code(dns: FakeDns, web: FakeWeb) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    web.add("example.com", "/", refuse)
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/")
    assert caught.value.code == "connect_error"


# --- Size limits ------------------------------------------------------------------------------------


async def test_declared_length_over_limit_is_refused(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/", httpx.Response(200, headers={"content-length": "999999999"}, content=b""))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web, max_bytes=1024).fetch("https://example.com/")
    assert caught.value.code == "too_large"


async def test_streamed_body_over_limit_is_refused(dns: FakeDns, web: FakeWeb) -> None:
    async def stream():
        for _ in range(100):
            yield b"x" * 1024

    web.add("example.com", "/", lambda r: httpx.Response(200, content=stream()))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web, max_bytes=10 * 1024).fetch("https://example.com/")
    assert caught.value.code == "too_large"


async def test_gzip_bomb_stops_at_decompressed_limit(dns: FakeDns, web: FakeWeb) -> None:
    bomb = gzipped(b"\0" * (20 * 1024 * 1024))  # ~20 KiB compressed, 20 MiB inflated
    web.add("example.com", "/", raw(200, bomb, content_encoding="gzip"))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web, max_bytes=64 * 1024).fetch("https://example.com/")
    assert caught.value.code == "too_large"


async def test_compressed_wire_limit(dns: FakeDns, web: FakeWeb) -> None:
    import os

    noise = gzipped(os.urandom(50 * 1024))  # incompressible: wire bytes exceed the wire limit
    web.add("example.com", "/", raw(200, noise, content_encoding="gzip"))
    fetcher = make_fetcher(dns, web, max_bytes=1024 * 1024, max_compressed_bytes=10 * 1024)
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch("https://example.com/")
    assert caught.value.code == "too_large"


async def test_gzip_within_limits_is_decoded(dns: FakeDns, web: FakeWeb) -> None:
    web.add("example.com", "/", raw(200, gzipped(b"hello"), content_encoding="gzip"))
    result = await make_fetcher(dns, web).fetch("https://example.com/")
    assert result.body == b"hello"


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, gzip", "compress"])
async def test_unsupported_encodings_are_refused(dns: FakeDns, web: FakeWeb, encoding: str) -> None:
    web.add("example.com", "/", raw(200, b"xx", content_encoding=encoding))
    with pytest.raises(FetchError) as caught:
        await make_fetcher(dns, web).fetch("https://example.com/")
    assert caught.value.code == "unsupported_encoding"


async def test_body_not_read_when_not_wanted(dns: FakeDns, web: FakeWeb) -> None:
    web.add(
        "example.com",
        "/f.pdf",
        httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
    )
    result = await make_fetcher(dns, web).fetch("https://example.com/f.pdf", read_body=lambda ct: False)
    assert result.body is None and result.content_type == "application/pdf"


def test_bounded_decoder_deflate_and_errors() -> None:
    data = zlib.compress(b"a" * 1000)
    decoder = BoundedDecoder("deflate", 2000)
    assert decoder.feed(data) + decoder.finish() == b"a" * 1000
    with pytest.raises(FetchError, match="too_large"):
        BoundedDecoder("deflate", 100).feed(data)
    with pytest.raises(FetchError, match="invalid_encoding"):
        BoundedDecoder("gzip", 100).feed(b"not gzip at all")


def test_gunzip_bounded() -> None:
    assert gunzip_bounded(gzipped(b"abc"), 10) == b"abc"
    with pytest.raises(FetchError, match="too_large"):
        gunzip_bounded(gzipped(b"a" * 100_000), 1000)
