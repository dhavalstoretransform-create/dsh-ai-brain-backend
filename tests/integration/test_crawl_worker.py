"""Crawl worker and crawl tables on the local test database, with mocked DNS and HTTP only.

Covers: a full discovery run, robots/sitemap/link scope enforcement, limits, lease fencing,
crash recovery, concurrent claims, pause/cancel while running, the frozen configuration and
the database constraints (active-job uniqueness, transitions, lease consistency, append-only
events, URL uniqueness, idempotent upserts).
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.exceptions import ConflictError
from app.database.session import Database
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.crawling import service
from app.modules.crawling.constants import JOB_TRANSITIONS, CrawlJobStatus, DiscoveryMethod
from app.modules.crawling.models import WebsiteCrawlJob, WebsiteCrawlJobEvent, WebsiteCrawlPage
from app.modules.crawling.schemas import CrawlConfigUpdate
from app.modules.crawling.worker import CrawlWorker, LeaseLost
from app.modules.knowledge.url_validation import UrlValidator
from tests.crawl_helpers import PUBLIC_IP, PUBLIC_IP_2, FakeDns, FakeWeb, gzipped, raw, redirect
from tests.integration.kms_fixtures import make_actor, make_source

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

SITEMAP_NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def urlset(*locs: str) -> str:
    return f"<urlset {SITEMAP_NS}>" + "".join(f"<url><loc>{u}</loc></url>" for u in locs) + "</urlset>"


def index(*locs: str) -> str:
    return (
        f"<sitemapindex {SITEMAP_NS}>"
        + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in locs)
        + ("</sitemapindex>")
    )


def xml(body: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/xml"}, text=body)


def robots(body: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/plain"}, text=body)


@dataclass
class Env:
    db: Database
    actor: AuthenticatedUser
    source_id: uuid.UUID
    dns: FakeDns
    web: FakeWeb
    sleeps: list[float] = field(default_factory=list)
    hooks: list[Callable[[int], Awaitable[None]]] = field(default_factory=list)
    now: float = 1000.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        for hook in self.hooks:
            await hook(len(self.sleeps))

    def worker(self, worker_id: str = "worker-a", **kwargs: Any) -> CrawlWorker:
        return CrawlWorker(
            self.db.session_factory,
            UrlValidator(self.dns),
            worker_id=worker_id,
            transport_factory=self.web.transport,
            sleep=self.sleep,
            clock=self.clock,
            **kwargs,
        )

    async def sql(self, statement: str, **params: Any) -> Any:
        async with self.db.session_factory() as session:
            result = await session.execute(text(statement), params)
            await session.commit()
            return result

    async def scalar(self, statement: str, **params: Any) -> Any:
        return (await self.sql(statement, **params)).scalar()

    async def job(self, job_id: uuid.UUID) -> WebsiteCrawlJob:
        async with self.db.session_factory() as session:
            return await session.get(WebsiteCrawlJob, job_id)

    async def pages(self) -> dict[str, WebsiteCrawlPage]:
        async with self.db.session_factory() as session:
            rows = await session.scalars(
                select(WebsiteCrawlPage).where(WebsiteCrawlPage.source_id == self.source_id)
            )
            return {p.url: p for p in rows}

    async def events(self, job_id: uuid.UUID) -> list[WebsiteCrawlJobEvent]:
        async with self.db.session_factory() as session:
            rows = await session.scalars(
                select(WebsiteCrawlJobEvent)
                .where(WebsiteCrawlJobEvent.job_id == job_id)
                .order_by(WebsiteCrawlJobEvent.created_at, WebsiteCrawlJobEvent.id)
            )
            return list(rows)

    async def create_job(self, *, start: bool = True) -> uuid.UUID:
        async with self.db.session_factory() as session:
            return (await service.create_job(session, self.actor, self.source_id, start=start)).id

    async def change(self, job_id: uuid.UUID, action: str) -> WebsiteCrawlJob:
        async with self.db.session_factory() as session:
            return await service.change_job(session, self.actor, job_id, action)

    async def configure(self, **config: Any) -> None:
        async with self.db.session_factory() as session:
            await service.put_config(session, self.actor, self.source_id, CrawlConfigUpdate(**config))


async def new_env(db: Database, base_url: str = "https://example.com/", **config: Any) -> Env:
    async with db.session_factory() as session:
        actor = await make_actor(session)
        source = await make_source(
            session, base_url=base_url, ingestion_method="web_crawl", status="pending_review"
        )
        await session.commit()
        source_id = source.id
    env = Env(
        db,
        actor,
        source_id,
        FakeDns({"example.com": [PUBLIC_IP], "www.example.com": [PUBLIC_IP_2]}),
        FakeWeb(),
    )
    await env.configure(**({"enabled": True} | config))
    # Approval happens through the Stage 3.2 status endpoint; here it is set directly.
    await env.sql("UPDATE knowledge_sources SET status = 'active' WHERE id = :id", id=source_id)
    return env


@pytest.fixture
async def env(kms_db: Database) -> Env:
    return await new_env(kms_db)


def site(env: Env) -> None:
    """A small site with robots rules, a sitemap index and in/out-of-scope links."""
    web = env.web
    web.add(
        "example.com",
        "/robots.txt",
        robots(
            "User-agent: *\nDisallow: /private\nAllow: /private/open\n"
            "Sitemap: https://example.com/sitemap-index.xml\nSitemap: https://evil.com/sitemap.xml\n"
        ),
    )
    web.add(
        "example.com",
        "/sitemap-index.xml",
        xml(index("https://example.com/sitemap-pages.xml", "https://example.com.attacker.com/sm.xml")),
    )
    web.add(
        "example.com",
        "/sitemap-pages.xml",
        xml(
            urlset(
                "https://example.com/from-sitemap",
                "https://evil.com/x",
                "https://example.com.attacker.com/y",
                "https://evil-example.com/z",
                "http://127.0.0.1/admin",
                "javascript:alert(1)",
                "https://example.com/?token=secret",
            )
        ),
    )
    web.page(
        "example.com",
        "/",
        (
            "<title>Home</title><a href='/a'>a</a><a href='/a#top'>dup</a><a href='https://evil.com/'>e</a>"
            "<a href='/private/x'>p</a><a href='/private/open'>o</a><a href='mailto:x@example.com'>m</a>"
            "<a href='//www.example.com/w'>w</a><a href='/doc.pdf'>pdf</a>"
        ),
    )
    web.page(
        "example.com", "/a", "<a href='/a/deep'>deep</a><link rel='canonical' href='https://example.com/a'>"
    )
    web.page("example.com", "/a/deep", "<a href='/a/deeper'>deeper</a>")
    web.page("example.com", "/a/deeper", "<a href='/a/deepest'>deepest</a>")
    web.page("example.com", "/private/open", "open")
    web.page("example.com", "/from-sitemap", "ok")
    web.add(
        "example.com",
        "/doc.pdf",
        httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
    )


# --- Full run --------------------------------------------------------------------------------------


async def test_full_discovery_run(env: Env) -> None:
    site(env)
    job_id = await env.create_job()
    worker = env.worker()
    assert await worker.run_once() == job_id

    job = await env.job(job_id)
    assert job.status == "completed" and job.finished_at is not None
    assert job.worker_id is None and job.lease_expires_at is None
    pages = await env.pages()
    assert set(pages) == {
        "https://example.com/",
        "https://example.com/a",
        "https://example.com/a/deep",
        "https://example.com/a/deeper",
        "https://example.com/private/x",
        "https://example.com/private/open",
        "https://example.com/from-sitemap",
        "https://example.com/doc.pdf",
    }
    assert pages["https://example.com/"].crawl_status == "fetched"
    assert pages["https://example.com/"].title == "Home"
    assert pages["https://example.com/private/x"].crawl_status == "blocked_robots"
    assert pages["https://example.com/private/open"].crawl_status == "fetched"  # longest match: Allow
    assert pages["https://example.com/from-sitemap"].discovery_method == DiscoveryMethod.SITEMAP
    assert pages["https://example.com/a"].canonical_url == "https://example.com/a"
    assert pages["https://example.com/a/deep"].depth == 2
    deeper = pages["https://example.com/a/deeper"]
    assert deeper.depth == 3 and deeper.crawl_status == "fetched"  # max_depth 3: fetched, links not followed
    assert "https://example.com/a/deepest" not in pages
    pdf = pages["https://example.com/doc.pdf"]
    assert pdf.content_type == "application/pdf" and pdf.crawl_status == "fetched"

    # Nothing outside the allowlist was contacted or stored (incl. www, not approved here).
    assert {s.host_header for s in env.web.seen} == {"example.com"}
    assert all(s.url_host == PUBLIC_IP for s in env.web.seen)
    assert "/private/x" not in env.web.paths()
    assert job.robots_blocked == 1 and job.urls_rejected >= 8
    assert job.pages_discovered == len(pages)

    events = await env.events(job_id)
    kinds = [e.event_type for e in events]
    assert kinds[:3] == ["created", "status_changed", "status_changed"]  # pending->queued->running
    assert "robots" in kinds and any(e.event_type == "sitemap" and e.message == "done" for e in events)
    assert events[-1].to_status == "completed"
    dump = repr([(e.message, e.details) for e in events])
    assert PUBLIC_IP not in dump and "secret" not in dump

    # No knowledge documents/versions were created; no content columns exist on pages.
    assert await env.scalar("SELECT count(*) FROM knowledge_documents") == 0
    assert await env.scalar("SELECT count(*) FROM knowledge_document_versions") == 0
    assert worker.metrics.counters["pages_fetched"] == job.pages_fetched


async def test_requests_are_spaced_by_rate_and_crawl_delay(kms_db: Database) -> None:
    env = await new_env(kms_db, requests_per_second=2.0, sitemap_discovery=False)
    env.web.add("example.com", "/robots.txt", robots("User-agent: *\nCrawl-delay: 3\n"))
    env.web.page("example.com", "/", "<a href='/b'>b</a>")
    env.web.page("example.com", "/b", "b")
    await env.create_job()
    await env.worker().run_once()
    assert env.sleeps and all(s == pytest.approx(3.0) for s in env.sleeps)


async def test_huge_crawl_delay_is_capped(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False)
    env.web.add("example.com", "/robots.txt", robots("User-agent: *\nCrawl-delay: 99999\n"))
    env.web.page("example.com", "/", "<a href='/b'>b</a>")
    env.web.page("example.com", "/b", "b")
    await env.create_job()
    await env.worker().run_once()
    assert max(env.sleeps) == pytest.approx(60.0)


async def test_depth_and_page_limits(kms_db: Database) -> None:
    env = await new_env(kms_db, max_depth=1, max_pages=3, sitemap_discovery=False)
    links = "".join(f"<a href='/p{i}'>x</a>" for i in range(10))
    env.web.page("example.com", "/", links)
    for i in range(10):
        env.web.page("example.com", f"/p{i}", "<a href='/deeper'>d</a>")
    job_id = await env.create_job()
    await env.worker().run_once()
    pages = await env.pages()
    assert len(pages) == 3 and "https://example.com/deeper" not in pages
    job = await env.job(job_id)
    assert job.status == "completed" and job.pages_discovered == 3


async def test_query_variant_trap_is_bounded(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False, max_depth=1)
    env.web.page("example.com", "/", "".join(f"<a href='/cal?day={i}'>d</a>" for i in range(200)))
    await env.create_job()
    await env.worker().run_once()
    assert sum(1 for u in await env.pages() if "/cal?" in u) == 50


async def test_redirect_within_scope_records_target(env: Env) -> None:
    env.web.add("example.com", "/", redirect("/home"))
    env.web.page("example.com", "/home", "<title>Home</title>")
    job_id = await env.create_job()
    await env.worker().run_once()
    pages = await env.pages()
    assert pages["https://example.com/"].crawl_status == "skipped"
    assert pages["https://example.com/"].error_code == "redirected"
    assert pages["https://example.com/home"].crawl_status == "fetched"
    assert pages["https://example.com/home"].discovery_method == "redirect"
    assert (await env.job(job_id)).status == "completed"


async def test_redirect_off_domain_is_not_followed(env: Env) -> None:
    env.web.add("example.com", "/", redirect("https://evil.com/"))
    await env.create_job()
    await env.worker().run_once()
    page = (await env.pages())["https://example.com/"]
    assert page.crawl_status == "failed" and page.error_code == "domain_not_allowed"
    assert "evil.com" not in {s.host_header for s in env.web.seen}


async def test_rate_limited_page_is_retried_then_failed(env: Env) -> None:
    env.web.add("example.com", "/", httpx.Response(429, headers={"retry-after": "7"}))
    job_id = await env.create_job()
    await env.worker().run_once()
    page = (await env.pages())["https://example.com/"]
    assert page.crawl_status == "failed" and page.error_code == "rate_limited"
    assert env.sleeps.count(7.0) == 3
    assert (await env.job(job_id)).pages_failed == 1


async def test_lease_covers_long_pauses_and_requests(env: Env) -> None:
    env.web.add("example.com", "/", httpx.Response(429, headers={"retry-after": "200"}))
    job_id = await env.create_job()
    margins: list[tuple[float, float]] = []  # (pause in progress, remaining lease)

    async def check_lease(_: int) -> None:
        remaining = await env.scalar(
            "SELECT extract(epoch FROM lease_expires_at - now()) FROM website_crawl_jobs WHERE id = :id",
            id=job_id,
        )
        margins.append((env.sleeps[-1], float(remaining)))

    env.hooks.append(check_lease)
    await env.worker(lease_seconds=30).run_once()
    assert any(pause == 200 for pause, _ in margins)
    assert all(remaining > pause for pause, remaining in margins)  # a 30 s lease never runs out mid-pause
    assert (await env.job(job_id)).status == "completed"


async def test_dns_failure_and_private_rebind_are_recorded(env: Env) -> None:
    env.dns.answers["example.com"] = ["10.0.0.7"]
    job_id = await env.create_job()
    await env.worker().run_once()
    page = (await env.pages())["https://example.com/"]
    # robots.txt could not be fetched safely -> fail closed: the page is blocked, never fetched.
    assert page.crawl_status == "blocked_robots"
    assert env.web.seen == []
    events = await env.events(job_id)
    robots_event = next(e for e in events if e.event_type == "robots")
    assert robots_event.details["reason"] == "dns_rejected"
    assert "10.0.0.7" not in repr([(e.message, e.details) for e in events])


# --- robots.txt fail-closed behaviour -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "fetched"),
    [
        (httpx.Response(404), True),
        (httpx.Response(403), False),
        (httpx.Response(503), False),
        (redirect("https://evil.com/robots.txt"), False),
        (redirect("http://127.0.0.1/robots.txt"), False),
        (raw(200, b"\x00\x01binary"), False),
    ],
)
async def test_robots_responses(kms_db: Database, response: httpx.Response, fetched: bool) -> None:
    env = await new_env(kms_db, sitemap_discovery=False)
    env.web.add("example.com", "/robots.txt", response)
    env.web.page("example.com", "/", "home")
    await env.create_job()
    await env.worker().run_once()
    page = (await env.pages())["https://example.com/"]
    assert (page.crawl_status == "fetched") is fetched
    assert ("/" in env.web.paths("example.com")) is fetched
    assert {s.host_header for s in env.web.seen} == {"example.com"}


async def test_robots_redirect_within_domain_is_followed(env: Env) -> None:
    env.web.add("example.com", "/robots.txt", redirect("/robots-real.txt"))
    env.web.add("example.com", "/robots-real.txt", robots("User-agent: *\nDisallow: /\n"))
    env.web.page("example.com", "/", "home")
    await env.create_job()
    await env.worker().run_once()
    assert (await env.pages())["https://example.com/"].crawl_status == "blocked_robots"


async def test_strict_policy_blocks_on_unusual_4xx(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False, robots_policy="strict")
    env.web.add("example.com", "/robots.txt", httpx.Response(400))
    env.web.page("example.com", "/", "home")
    await env.create_job()
    await env.worker().run_once()
    assert (await env.pages())["https://example.com/"].crawl_status == "blocked_robots"


# --- Sitemap limits -------------------------------------------------------------------------------------


async def test_sitemap_bombs_and_oversize_are_refused(env: Env) -> None:
    bomb = gzipped(b"<urlset>" + b" " * (20 * 1024 * 1024) + b"</urlset>")
    env.web.add(
        "example.com",
        "/robots.txt",
        robots(
            "User-agent: *\nAllow: /\nSitemap: https://example.com/bomb.xml.gz\nSitemap: https://example.com/enc.xml\n"
            "Sitemap: https://example.com/xxe.xml\n"
        ),
    )
    env.web.add("example.com", "/bomb.xml.gz", raw(200, bomb, content_type="application/gzip"))
    env.web.add("example.com", "/enc.xml", raw(200, bomb, content_encoding="gzip"))
    env.web.add(
        "example.com",
        "/xxe.xml",
        xml(
            '<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x SYSTEM "file:///etc/passwd">]><urlset><url><loc>&x;</loc>'
            "</url></urlset>"
        ),
    )
    env.web.page("example.com", "/", "home")
    job_id = await env.create_job()
    await env.worker().run_once()
    codes = {e.message for e in await env.events(job_id) if e.event_type == "sitemap"}
    assert {"too_large", "fetch_too_large", "doctype_not_allowed"} <= codes
    assert set(await env.pages()) == {"https://example.com/"}
    assert (await env.job(job_id)).status == "completed"


async def test_sitemap_index_recursion_is_limited(env: Env) -> None:
    env.web.add("example.com", "/robots.txt", robots("User-agent: *\nAllow: /\n"))
    env.web.add("example.com", "/sitemap.xml", xml(index("https://example.com/l1.xml")))
    env.web.add("example.com", "/l1.xml", xml(index("https://example.com/l2.xml")))
    env.web.add("example.com", "/l2.xml", xml(index("https://example.com/l3.xml")))
    env.web.add("example.com", "/l3.xml", xml(urlset("https://example.com/too-deep")))
    env.web.page("example.com", "/", "home")
    await env.create_job()
    await env.worker().run_once()
    assert "/l3.xml" not in env.web.paths()
    assert "https://example.com/too-deep" not in await env.pages()


async def test_sitemap_entries_cannot_widen_allowlist_even_with_live_config_change(env: Env) -> None:
    job_id = await env.create_job()
    # Bypass the API (which would force a new review) and widen the live config directly:
    await env.sql(
        "UPDATE website_crawl_configs SET allowed_domains = ARRAY['example.com','evil.com'] "
        "WHERE source_id = :id",
        id=env.source_id,
    )
    env.dns.answers["evil.com"] = [PUBLIC_IP_2]
    env.web.add("example.com", "/robots.txt", robots("User-agent: *\nAllow: /\n"))
    env.web.add("example.com", "/sitemap.xml", xml(urlset("https://evil.com/a", "https://example.com/ok")))
    env.web.page("example.com", "/", "<a href='https://evil.com/b'>b</a>")
    env.web.page("example.com", "/ok", "ok")
    await env.worker().run_once()
    assert set(await env.pages()) == {"https://example.com/", "https://example.com/ok"}
    assert "evil.com" not in {s.host_header for s in env.web.seen}
    assert (await env.job(job_id)).config_snapshot["allowed_domains"] == ["example.com"]


async def test_worker_uses_frozen_user_agent_and_limits(env: Env) -> None:
    job_id = await env.create_job()
    await env.configure(enabled=True, user_agent="ChangedBot/2.0", max_response_bytes=10 * 1024 * 1024)
    assert (
        await env.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=env.source_id) == "active"
    )
    env.web.page("example.com", "/", "home")
    await env.worker().run_once()
    assert {s.headers["user-agent"] for s in env.web.seen} == {"DSH-AI-Brain-Crawler/0.1"}
    assert (await env.job(job_id)).config_snapshot["max_response_bytes"] == 2 * 1024 * 1024


# --- Lease fencing, crashes, concurrency, pause and cancel ----------------------------------------


async def test_only_one_worker_claims_a_job(env: Env) -> None:
    job_id = await env.create_job()
    first, second = await asyncio.gather(env.worker("a").claim(), env.worker("b").claim())
    assert sorted([first, second], key=str) == sorted([job_id, None], key=str)
    assert await env.worker("c").claim() is None  # lease still valid


async def test_expired_lease_is_recovered_and_old_worker_is_fenced(env: Env) -> None:
    env.web.page("example.com", "/", "home")
    job_id = await env.create_job()
    crashed = env.worker("crashed")
    assert await crashed.claim() == job_id
    await env.sql(
        "UPDATE website_crawl_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id",
        id=job_id,
    )
    rescuer = env.worker("rescuer")
    assert await rescuer.claim() == job_id
    assert (await env.job(job_id)).worker_id == "rescuer"
    assert any(e.event_type == "lease_recovered" for e in await env.events(job_id))

    # The crashed worker wakes up: it can no longer write anything.
    async with env.db.session_factory() as session:
        with pytest.raises(LeaseLost):
            await crashed._checkpoint(session, job_id)
    await crashed.run_job(job_id)  # stops at the first checkpoint, writes nothing
    assert await env.scalar("SELECT count(*) FROM website_crawl_pages") == 0
    await rescuer.run_job(job_id)
    assert (await env.job(job_id)).status == "completed"


async def test_page_results_are_not_committed_after_lease_loss(env: Env) -> None:
    env.web.page("example.com", "/", "<a href='/a'>a</a>")
    job_id = await env.create_job()
    worker = env.worker()
    await worker.claim()
    run = worker._prepare(await env.job(job_id))
    await worker._seed(run)
    page_id = await env.scalar("SELECT id FROM website_crawl_pages WHERE last_job_id = :id", id=job_id)
    await env.sql("UPDATE website_crawl_jobs SET worker_id = 'intruder' WHERE id = :id", id=job_id)
    from app.modules.crawling.constants import PageStatus

    with pytest.raises(LeaseLost):
        await worker._record(run, page_id, status=PageStatus.FETCHED, links=[("https://example.com/a", "/a")])
    assert (
        await env.scalar("SELECT crawl_status FROM website_crawl_pages WHERE id = :id", id=page_id)
        == "pending"
    )
    assert await env.scalar("SELECT count(*) FROM website_crawl_pages") == 1


async def test_pause_while_running_then_resume(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False)
    env.web.page("example.com", "/", "".join(f"<a href='/p{i}'>x</a>" for i in range(6)))
    for i in range(6):
        env.web.page("example.com", f"/p{i}", "x")
    job_id = await env.create_job()

    async def pause_on_third_request(count: int) -> None:
        if count == 3:
            await env.change(job_id, "pause")

    env.hooks.append(pause_on_third_request)
    await env.worker("a").run_once()
    job = await env.job(job_id)
    assert job.status == "paused" and job.worker_id is None and job.finished_at is None
    statuses = [p.crawl_status for p in (await env.pages()).values()]
    assert "pending" in statuses
    paused_events = len(await env.events(job_id))

    env.hooks.clear()
    await env.change(job_id, "resume")
    assert await env.worker("b").run_once() == job_id
    job = await env.job(job_id)
    assert job.status == "completed"
    pages = await env.pages()
    assert len(pages) == 7 and all(p.crawl_status == "fetched" for p in pages.values())
    assert len(await env.events(job_id)) > paused_events
    # Each page appears once in the registry even though one fetch was repeated after the pause.
    assert await env.scalar("SELECT count(DISTINCT url_hash) FROM website_crawl_pages") == 7


async def test_cancel_while_running_is_final(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False)
    env.web.page("example.com", "/", "".join(f"<a href='/p{i}'>x</a>" for i in range(5)))
    job_id = await env.create_job()

    async def cancel(count: int) -> None:
        if count == 2:
            await env.change(job_id, "cancel")

    env.hooks.append(cancel)
    await env.worker().run_once()
    job = await env.job(job_id)
    assert job.status == "cancelled" and job.finished_at is not None and job.worker_id is None
    with pytest.raises(ConflictError):
        await env.change(job_id, "resume")
    assert await env.worker().claim() is None


async def test_source_deactivated_mid_run_fails_job(kms_db: Database) -> None:
    env = await new_env(kms_db, sitemap_discovery=False)
    env.web.page("example.com", "/", "".join(f"<a href='/p{i}'>x</a>" for i in range(5)))
    job_id = await env.create_job()

    async def deactivate(count: int) -> None:
        if count == 2:
            await env.sql("UPDATE knowledge_sources SET status = 'paused' WHERE id = :id", id=env.source_id)

    env.hooks.append(deactivate)
    await env.worker().run_once()
    job = await env.job(job_id)
    assert job.status == "failed" and job.error_code == "source_not_crawlable"


async def test_disabled_config_stops_job(env: Env) -> None:
    job_id = await env.create_job()
    await env.sql("UPDATE website_crawl_configs SET enabled = false WHERE source_id = :id", id=env.source_id)
    await env.worker().run_once()
    job = await env.job(job_id)
    assert job.status == "failed" and job.error_code == "crawl_disabled"
    assert env.web.seen == []


# --- Database constraints -------------------------------------------------------------------------------


async def test_partial_unique_index_allows_one_active_job(env: Env) -> None:
    job_id = await env.create_job(start=False)
    with pytest.raises(ConflictError):
        await env.create_job()
    with pytest.raises(IntegrityError):
        await env.sql(
            "INSERT INTO website_crawl_jobs (id, source_id, status) VALUES (:id, :s, 'queued')",
            id=uuid.uuid4(),
            s=env.source_id,
        )
    await env.change(job_id, "cancel")
    second = await env.create_job()  # a finished job does not block a new one
    assert second != job_id


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE website_crawl_jobs SET status = 'running', started_at = now() WHERE id = :id",  # no lease
        # queued with a lease:
        "UPDATE website_crawl_jobs SET worker_id = 'w', lease_expires_at = now() WHERE id = :id",
        # failed without an error code:
        "UPDATE website_crawl_jobs SET status = 'failed', finished_at = now() WHERE id = :id",
        "UPDATE website_crawl_jobs SET status = 'completed' WHERE id = :id",  # no finished_at
        "UPDATE website_crawl_jobs SET status = 'bogus' WHERE id = :id",
        "UPDATE website_crawl_jobs SET pages_fetched = -1 WHERE id = :id",
    ],
)
async def test_job_check_constraints(env: Env, statement: str) -> None:
    job_id = await env.create_job()
    with pytest.raises(IntegrityError):
        await env.sql(statement, id=job_id)


async def test_job_events_are_append_only(env: Env) -> None:
    job_id = await env.create_job()
    for statement in (
        "UPDATE website_crawl_job_events SET message = 'x' WHERE job_id = :id",
        "DELETE FROM website_crawl_job_events WHERE job_id = :id",
    ):
        with pytest.raises((IntegrityError, DBAPIError)):
            await env.sql(statement, id=job_id)
    assert len(await env.events(job_id)) == 2


async def test_page_url_is_unique_per_source_and_upsert_is_idempotent(env: Env) -> None:
    job_id = await env.create_job()
    worker = env.worker()
    await worker.claim()
    run = worker._prepare(await env.job(job_id))
    async with env.db.session_factory() as session, session.begin():
        job = await worker._checkpoint(session, job_id)
        url = "https://example.com/x"
        kwargs = {"original": url, "parent": None, "method": DiscoveryMethod.LINK, "depth": 1}
        assert await worker._upsert(session, run, job, url, **kwargs) is True
        assert await worker._upsert(session, run, job, url, **kwargs) is False
        assert job.pages_discovered == 1
    with pytest.raises(IntegrityError):
        await env.sql(
            "INSERT INTO website_crawl_pages "
            "(id, source_id, url, url_hash, original_url, discovery_method, depth) "
            "SELECT gen_random_uuid(), source_id, url, url_hash, url, 'link', 1 "
            "FROM website_crawl_pages LIMIT 1"
        )
    with pytest.raises(IntegrityError):
        await env.sql(
            "UPDATE website_crawl_pages SET url_hash = 'not-a-hash' WHERE source_id = :id", id=env.source_id
        )


async def test_rediscovery_by_a_new_job_requeues_the_page(env: Env) -> None:
    env.web.page("example.com", "/", "home")
    first = await env.create_job()
    await env.worker().run_once()
    second = await env.create_job()
    await env.worker().run_once()
    page = (await env.pages())["https://example.com/"]
    assert page.last_job_id == second != first and page.crawl_status == "fetched"
    assert await env.scalar("SELECT count(*) FROM website_crawl_pages") == 1


def test_transition_table_is_closed() -> None:
    reachable = {target for targets in JOB_TRANSITIONS.values() for target in targets}
    assert CrawlJobStatus.PENDING not in reachable  # only via creation
    for terminal in (CrawlJobStatus.COMPLETED, CrawlJobStatus.FAILED, CrawlJobStatus.CANCELLED):
        assert JOB_TRANSITIONS[terminal] == frozenset()
    assert CrawlJobStatus.RUNNING not in JOB_TRANSITIONS[CrawlJobStatus.PAUSED]  # resume goes via queued
    assert CrawlJobStatus.COMPLETED not in JOB_TRANSITIONS[CrawlJobStatus.QUEUED]


@pytest.mark.parametrize(
    ("start_status", "action", "allowed"),
    [
        ("pending", "start", True),
        ("pending", "pause", False),
        ("pending", "resume", False),
        ("queued", "pause", True),
        ("queued", "start", False),
        ("paused", "resume", True),
        ("paused", "pause", False),
        ("queued", "cancel", True),
        ("paused", "cancel", True),
    ],
)
async def test_job_actions(env: Env, start_status: str, action: str, allowed: bool) -> None:
    job_id = await env.create_job(start=False)
    if start_status in ("queued", "paused"):
        await env.change(job_id, "start")
    if start_status == "paused":
        await env.change(job_id, "pause")
    if allowed:
        await env.change(job_id, action)
    else:
        with pytest.raises(ConflictError):
            await env.change(job_id, action)
