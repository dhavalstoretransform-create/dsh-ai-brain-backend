"""Crawl worker: claims queued jobs from PostgreSQL and discovers page URLs.

Queue: the ``website_crawl_jobs`` table itself (no Redis/Celery). A worker claims one job with
``SELECT … FOR UPDATE SKIP LOCKED`` (queued jobs, or running jobs whose lease expired after a
crash) and owns it through a lease (``worker_id`` + ``lease_expires_at``).

Lease fencing: every transaction that writes page results first runs ``_checkpoint``, which
locks the job row and requires ``status = 'running'``, ``worker_id = me`` and an unexpired lease
(compared with the database clock), then extends the lease. If an operator paused or cancelled
the job (which clears the lease), or another worker took over an expired lease, the
checkpoint fails, the transaction is rolled back and the worker stops: a stale worker never
commits results. Page processing is idempotent (upserts keyed on ``(source_id, url_hash)``), so
a page whose result was rolled back is simply fetched again.

Execution uses only ``config_snapshot`` (frozen when the job was created). Live state is read
only to *stop*: the source must still be ``active`` and its configuration enabled.

Pages are processed sequentially per job (effective concurrency 1); ``concurrency`` in the
configuration is an upper bound reserved for later. Requests are spaced by
``max(1 / requests_per_second, robots Crawl-delay)``. Before every request and every pause the
worker heartbeats and extends its lease to cover the worst-case duration, so a lease never
expires while the owner is still working (and a crashed worker's job is recovered once the
last extension runs out).
"""

import asyncio
import logging
import os
import socket
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.crawling import constants as c
from app.modules.crawling.constants import (
    CrawlEventType,
    CrawlJobStatus,
    DiscoveryMethod,
    PageStatus,
    RobotsPolicy,
)
from app.modules.crawling.fetcher import (
    FetchError,
    FetchLimits,
    FetchResult,
    SafeFetcher,
    TransportFactory,
    _default_transport,
    gunzip_bounded,
)
from app.modules.crawling.links import extract_links, is_html
from app.modules.crawling.models import WebsiteCrawlConfig, WebsiteCrawlJob, WebsiteCrawlPage
from app.modules.crawling.robots import RobotsCache, RobotsRules, origin_of, rules_from_response
from app.modules.crawling.scope import CrawlScope, QueryVariantGuard, ScopeRejected, url_hash
from app.modules.crawling.service import add_event, move
from app.modules.crawling.sitemaps import SitemapError, SitemapKind, parse_sitemap
from app.modules.knowledge.constants import SourceStatus
from app.modules.knowledge.models import KnowledgeSource
from app.modules.knowledge.url_validation import MAX_REDIRECTS, UrlValidator

logger = logging.getLogger("app.crawler")

DEFAULT_LEASE_SECONDS = 120
MAX_RATE_LIMIT_RETRIES = 3
LEASE_MARGIN_SECONDS = 30.0


class LeaseLost(Exception):
    pass


class StopCrawl(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(code)
        self.code = code
        self.message = message


def default_worker_id() -> str:
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@dataclass(slots=True)
class CrawlMetrics:
    """In-process counters, logged as structured fields (no metrics backend exists yet)."""

    counters: Counter[str] = field(default_factory=Counter)

    def inc(self, name: str, amount: int = 1) -> None:
        self.counters[name] += amount


def log_event(event: str, **fields: Any) -> None:
    """Structured operational log line. Never pass URLs with queries, content or addresses."""
    logger.info(event, extra={"crawl_event": event, **fields})


@dataclass(slots=True)
class _JobRun:
    job_id: uuid.UUID
    source_id: uuid.UUID
    snapshot: dict[str, Any]
    scope: CrawlScope
    fetcher: SafeFetcher
    user_agent: str
    policy: RobotsPolicy
    min_interval: float
    max_depth: int
    max_pages: int
    sitemap_discovery: bool
    fetch_budget: float  # worst-case duration of one fetch (every redirect hop at its deadline)
    guard: QueryVariantGuard = field(default_factory=QueryVariantGuard)
    rejections: Counter[str] = field(default_factory=Counter)
    robots: dict[str, RobotsRules] = field(default_factory=dict)
    last_request: float = 0.0
    rate_limit_retries: Counter[str] = field(default_factory=Counter)


class CrawlWorker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        validator: UrlValidator,
        *,
        worker_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        transport_factory: TransportFactory = _default_transport,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        robots_cache: RobotsCache | None = None,
    ):
        self._sessions = session_factory
        self._validator = validator
        self.worker_id = (worker_id or default_worker_id())[:100]
        self._lease = timedelta(seconds=lease_seconds)
        self._transport_factory = transport_factory
        self._sleep = sleep
        self._clock = clock
        self._robots_cache = robots_cache or RobotsCache(clock=clock)
        self.metrics = CrawlMetrics()

    # --- Claiming and fencing -------------------------------------------------------------

    async def claim(self) -> uuid.UUID | None:
        """Claim the oldest queued job, or a running job whose lease expired (crash recovery)."""
        async with self._sessions() as session, session.begin():
            job = (
                await session.execute(
                    select(WebsiteCrawlJob)
                    .where(
                        (WebsiteCrawlJob.status == CrawlJobStatus.QUEUED.value)
                        | (
                            (WebsiteCrawlJob.status == CrawlJobStatus.RUNNING.value)
                            & (
                                WebsiteCrawlJob.lease_expires_at.is_(None)
                                | (WebsiteCrawlJob.lease_expires_at < func.now())
                            )
                        )
                    )
                    .order_by(WebsiteCrawlJob.created_at, WebsiteCrawlJob.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if job is None:
                return None
            if job.status == CrawlJobStatus.RUNNING:
                add_event(
                    session,
                    job,
                    CrawlEventType.LEASE_RECOVERED,
                    message="lease expired; job taken over",
                    details={"previous_worker": job.worker_id},
                )
                self.metrics.inc("lease_recovered")
            else:
                job.started_at = job.started_at or datetime.now(UTC)
                move(session, job, CrawlJobStatus.RUNNING, message="claimed")
            job.worker_id = self.worker_id
            job.lease_expires_at = await session.scalar(select(func.now() + self._lease))
            job.heartbeat_at = await session.scalar(select(func.now()))
            return job.id

    async def _checkpoint(
        self, session: AsyncSession, job_id: uuid.UUID, *, hold_seconds: float = 0.0
    ) -> WebsiteCrawlJob:
        """Lock the job and prove ownership before any write. Raises LeaseLost / StopCrawl.

        ``hold_seconds``: extend the lease at least this far (to cover an upcoming wait or request).
        """
        job = (
            await session.execute(
                select(WebsiteCrawlJob)
                .where(WebsiteCrawlJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        owns = await session.scalar(
            select(
                (WebsiteCrawlJob.status == CrawlJobStatus.RUNNING.value)
                & (WebsiteCrawlJob.worker_id == self.worker_id)
                & (WebsiteCrawlJob.lease_expires_at > func.now())
            ).where(WebsiteCrawlJob.id == job_id)
        )
        if job is None or not owns:
            raise LeaseLost()
        source_status = await session.scalar(
            select(KnowledgeSource.status).where(KnowledgeSource.id == job.source_id)
        )
        enabled = await session.scalar(
            select(WebsiteCrawlConfig.enabled).where(WebsiteCrawlConfig.source_id == job.source_id)
        )
        if source_status != SourceStatus.ACTIVE:
            raise StopCrawl("source_not_crawlable", "The source is no longer active.")
        if not enabled:
            raise StopCrawl("crawl_disabled", "Crawling was disabled for the source.")
        lease = max(self._lease, timedelta(seconds=hold_seconds))
        job.lease_expires_at = await session.scalar(select(func.now() + lease))
        job.heartbeat_at = await session.scalar(select(func.now()))
        return job

    async def _hold(self, run: "_JobRun", seconds: float) -> None:
        """Heartbeat: prove ownership and extend the lease to cover ``seconds`` (+ a margin).

        Called before every request and every sleep, so a slow request, a Crawl-delay or a
        Retry-After pause never outlasts the lease (no second worker takes over mid-request).
        """
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, run.job_id, hold_seconds=seconds + LEASE_MARGIN_SECONDS)

    # --- Entry points ---------------------------------------------------------------------

    async def run_once(self) -> uuid.UUID | None:
        job_id = await self.claim()
        if job_id is not None:
            await self.run_job(job_id)
        return job_id

    async def run_forever(self, *, poll_seconds: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                job_id = await self.run_once()
            except Exception:
                logger.exception("crawler.loop_error")
                job_id = None
            if job_id is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except TimeoutError:
                    pass

    async def run_job(self, job_id: uuid.UUID) -> None:
        async with self._sessions() as session:
            job = await session.get(WebsiteCrawlJob, job_id)
            if job is None:
                return
            run = self._prepare(job)
        log_event("crawl.job_started", job_id=str(job_id), source_id=str(run.source_id))
        self.metrics.inc("jobs_started")
        try:
            await self._seed(run)
            if run.sitemap_discovery:
                await self._discover_sitemaps(run)
            while await self._process_next(run):
                pass
            await self._finish(run, CrawlJobStatus.COMPLETED)
            self.metrics.inc("jobs_completed")
            log_event("crawl.job_completed", job_id=str(job_id))
        except LeaseLost:
            self.metrics.inc("lease_lost")
            log_event("crawl.lease_lost", job_id=str(job_id))
        except StopCrawl as stop:
            await self._finish(run, CrawlJobStatus.FAILED, code=stop.code, message=stop.message)
            self.metrics.inc("jobs_failed")
            log_event("crawl.job_failed", job_id=str(job_id), code=stop.code)
        except Exception:
            logger.exception("crawl.worker_error", extra={"job_id": str(job_id)})
            await self._finish(
                run, CrawlJobStatus.FAILED, code="worker_error", message="Unexpected worker error."
            )
            self.metrics.inc("jobs_failed")

    # --- Setup ----------------------------------------------------------------------------

    def _prepare(self, job: WebsiteCrawlJob) -> _JobRun:
        snap = dict(job.config_snapshot)
        scope = CrawlScope.from_snapshot(snap)
        limits = FetchLimits(
            connect_timeout=float(snap["connect_timeout_seconds"]),
            read_timeout=float(snap["read_timeout_seconds"]),
            max_bytes=int(snap["max_response_bytes"]),
        )
        fetcher = SafeFetcher(
            self._validator,
            scope,
            user_agent=snap["user_agent"],
            limits=limits,
            transport_factory=self._transport_factory,
        )
        return _JobRun(
            job_id=job.id,
            source_id=job.source_id,
            snapshot=snap,
            scope=scope,
            fetcher=fetcher,
            user_agent=snap["user_agent"],
            policy=RobotsPolicy(snap["robots_policy"]),
            min_interval=1.0 / float(snap["requests_per_second"]),
            max_depth=int(snap["max_depth"]),
            max_pages=int(snap["max_pages"]),
            sitemap_discovery=bool(snap["sitemap_discovery"]),
            fetch_budget=limits.total_timeout * (MAX_REDIRECTS + 1),
        )

    # --- Persistence helpers --------------------------------------------------------------

    async def _upsert(
        self,
        session: AsyncSession,
        run: _JobRun,
        job: WebsiteCrawlJob,
        url: str,
        *,
        original: str,
        parent: str | None,
        method: DiscoveryMethod,
        depth: int,
    ) -> bool:
        """Add ``url`` to this job's frontier. Returns False if already in it or the page cap is hit."""
        if job.pages_discovered >= run.max_pages:
            run.rejections["max_pages"] += 1
            return False
        stmt = (
            insert(WebsiteCrawlPage)
            .values(
                id=uuid.uuid4(),
                source_id=run.source_id,
                last_job_id=run.job_id,
                url=url,
                url_hash=url_hash(url),
                original_url=original[:2048],
                parent_url=parent,
                discovery_method=method.value,
                depth=depth,
                crawl_status=PageStatus.PENDING.value,
            )
            .on_conflict_do_update(
                index_elements=["source_id", "url_hash"],
                set_={
                    "last_job_id": run.job_id,
                    "crawl_status": PageStatus.PENDING.value,
                    "depth": depth,
                    "parent_url": parent,
                    "discovery_method": method.value,
                    "error_code": None,
                    "last_discovered_at": func.now(),
                    "updated_at": func.now(),
                },
                # Already in this job's frontier: nothing to do (idempotent re-discovery).
                where=WebsiteCrawlPage.last_job_id.is_distinct_from(run.job_id),
            )
            .returning(WebsiteCrawlPage.id)
        )
        added = (await session.execute(stmt)).scalar_one_or_none() is not None
        if added:
            job.pages_discovered += 1
            self.metrics.inc("pages_discovered")
        return added

    def _reject(self, run: _JobRun, job: WebsiteCrawlJob | None, reason: str) -> None:
        run.rejections[reason] += 1
        self.metrics.inc(f"rejected.{reason}")
        if job is not None:
            job.urls_rejected += 1

    async def _seed(self, run: _JobRun) -> None:
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            existing = await session.scalar(
                select(func.count())
                .select_from(WebsiteCrawlPage)
                .where(WebsiteCrawlPage.last_job_id == run.job_id)
            )
            if existing:
                return  # resumed or recovered job: the frontier is already there
            try:
                seed = run.scope.check(run.snapshot["seed_url"])
            except ScopeRejected as exc:
                raise StopCrawl(
                    "seed_out_of_scope", f"The seed URL is not in scope ({exc.reason})."
                ) from None
            await self._upsert(
                session, run, job, seed, original=seed, parent=None, method=DiscoveryMethod.SEED, depth=0
            )

    async def _finish(
        self, run: _JobRun, status: CrawlJobStatus, *, code: str | None = None, message: str = ""
    ) -> None:
        try:
            async with self._sessions() as session, session.begin():
                try:
                    job = await self._checkpoint(session, run.job_id)
                except StopCrawl:
                    job = await self._owned_job(session, run.job_id)
                if code:
                    job.error_code = code[:64]
                    job.error_message = message[:1000] or None
                    add_event(session, job, CrawlEventType.ERROR, message=code, details={"error_code": code})
                add_event(
                    session,
                    job,
                    CrawlEventType.PROGRESS,
                    message="summary",
                    details={
                        "rejections": dict(run.rejections),
                        "robots": {o: r.reason for o, r in run.robots.items()},
                    },
                )
                move(session, job, status, message=code or "done")
        except LeaseLost:
            self.metrics.inc("lease_lost")

    async def _owned_job(self, session: AsyncSession, job_id: uuid.UUID) -> WebsiteCrawlJob:
        job = (
            await session.execute(
                select(WebsiteCrawlJob)
                .where(WebsiteCrawlJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if job is None or job.status != CrawlJobStatus.RUNNING or job.worker_id != self.worker_id:
            raise LeaseLost()
        return job

    # --- Network --------------------------------------------------------------------------

    def _wait_for(self, run: _JobRun, origin: str) -> float:
        rules = run.robots.get(origin)
        delay = run.min_interval
        if rules is not None and rules.crawl_delay:
            delay = max(delay, min(rules.crawl_delay, c.MAX_CRAWL_DELAY_SECONDS))
        return max(0.0, run.last_request + delay - self._clock())

    async def _fetch(self, run: _JobRun, url: str, **kwargs: Any) -> FetchResult:
        wait = self._wait_for(run, origin_of(url))
        await self._hold(run, wait + run.fetch_budget)
        if wait > 0:
            await self._sleep(wait)
        run.last_request = self._clock()
        try:
            return await run.fetcher.fetch(url, **kwargs)
        except FetchError as exc:
            self.metrics.inc(f"fetch_error.{exc.code}")
            log_event(
                "crawl.fetch_failed", job_id=str(run.job_id), code=exc.code, url_hash=url_hash(url)[:16]
            )
            raise

    async def _robots_for(self, run: _JobRun, url: str) -> RobotsRules:
        origin = origin_of(url)
        if origin in run.robots:
            return run.robots[origin]
        key = f"{origin}|{run.user_agent}|{run.policy.value}"
        rules = self._robots_cache.get(key)
        if rules is None:
            try:
                result = await self._fetch(
                    run, f"{origin}/robots.txt", accept="text/plain", max_bytes=c.ROBOTS_MAX_BYTES
                )
                rules = rules_from_response(
                    result.status, result.body, policy=run.policy, user_agent=run.user_agent
                )
            except FetchError as exc:
                rules = rules_from_response(
                    None, None, policy=run.policy, user_agent=run.user_agent, error_code=exc.code
                )
            self._robots_cache.put(key, rules)
        run.robots[origin] = rules
        log_event("crawl.robots", job_id=str(run.job_id), outcome=rules.outcome.value, reason=rules.reason)
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            add_event(
                session,
                job,
                CrawlEventType.ROBOTS,
                message=rules.outcome.value,
                details={
                    "host": origin.split("://", 1)[1],
                    "outcome": rules.outcome.value,
                    "reason": rules.reason,
                },
            )
        return rules

    # --- Sitemaps -------------------------------------------------------------------------

    async def _discover_sitemaps(self, run: _JobRun) -> None:
        async with self._sessions() as session:
            done = await session.scalar(
                text(
                    "SELECT 1 FROM website_crawl_job_events WHERE job_id = :id AND event_type = 'sitemap' "
                    "AND message = 'done' LIMIT 1"
                ),
                {"id": run.job_id},
            )
        if done:
            return  # idempotent: already done before a pause or crash
        seed = run.scope.check(run.snapshot["seed_url"])
        origin = origin_of(seed)
        rules = await self._robots_for(run, seed)
        queue: list[tuple[str, int]] = [(u, 0) for u in rules.sitemaps]
        queue.append((f"{origin}/sitemap.xml", 0))
        seen: set[str] = set()
        files = 0
        found = 0
        while queue and files < c.SITEMAP_MAX_FILES:
            location, nesting = queue.pop(0)
            if location in seen:
                continue
            seen.add(location)
            files += 1
            sitemap_children, page_urls = await self._read_sitemap(run, location)
            if sitemap_children and nesting + 1 <= c.SITEMAP_MAX_NESTING:
                queue.extend((child, nesting + 1) for child in sitemap_children)
            elif sitemap_children:
                run.rejections["sitemap_nesting"] += len(sitemap_children)
            if page_urls:
                found += await self._add_sitemap_pages(run, location, page_urls)
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            add_event(
                session,
                job,
                CrawlEventType.SITEMAP,
                message="done",
                details={"files": files, "pages_added": found, "unvisited": len(queue)},
            )

    async def _read_sitemap(self, run: _JobRun, location: str) -> tuple[list[str], list[str]]:
        try:
            # Both the bytes on the wire and the decompressed body are capped.
            result = await self._fetch(
                run, location, accept="application/xml, text/xml", max_bytes=c.SITEMAP_MAX_BYTES
            )
        except FetchError as exc:
            await self._sitemap_event(run, location, f"fetch_{exc.code}")
            return [], []
        if result.status != 200 or result.body is None:
            await self._sitemap_event(run, location, f"http_{result.status}")
            return [], []
        if not run.scope.host_allowed(_host(result.url)):
            return [], []  # (already enforced per hop by the fetcher)
        body = result.body
        try:
            if body[:2] == b"\x1f\x8b":  # a .xml.gz file served without Content-Encoding
                body = gunzip_bounded(body, c.SITEMAP_MAX_BYTES)
            sitemap = parse_sitemap(body)
        except FetchError as exc:
            await self._sitemap_event(run, location, exc.code)
            return [], []
        except SitemapError as exc:
            self.metrics.inc(f"sitemap_error.{exc.code}")
            await self._sitemap_event(run, location, exc.code)
            return [], []
        if sitemap.truncated:
            run.rejections["sitemap_entries_truncated"] += 1
        if sitemap.kind is SitemapKind.INDEX:
            return sitemap.locations, []
        return [], sitemap.locations

    async def _sitemap_event(self, run: _JobRun, location: str, code: str) -> None:
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            add_event(
                session,
                job,
                CrawlEventType.SITEMAP,
                message=code,
                details={"sitemap_hash": url_hash(location)[:16], "code": code},
            )

    async def _add_sitemap_pages(self, run: _JobRun, location: str, urls: list[str]) -> int:
        added = 0
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            for raw in urls:
                try:
                    url = run.scope.check(raw)  # sitemaps cannot widen the allowlist
                except ScopeRejected as exc:
                    self._reject(run, job, exc.reason)
                    continue
                depth = min(1, run.max_depth)
                if await self._upsert(
                    session,
                    run,
                    job,
                    url,
                    original=url,
                    parent=None,
                    method=DiscoveryMethod.SITEMAP,
                    depth=depth,
                ):
                    added += 1
                elif job.pages_discovered >= run.max_pages:
                    break
        return added

    # --- Frontier -------------------------------------------------------------------------

    async def _next_page(self, run: _JobRun) -> tuple[uuid.UUID, str, int] | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(WebsiteCrawlPage.id, WebsiteCrawlPage.url, WebsiteCrawlPage.depth)
                    .where(
                        WebsiteCrawlPage.last_job_id == run.job_id,
                        WebsiteCrawlPage.crawl_status == PageStatus.PENDING.value,
                    )
                    .order_by(
                        WebsiteCrawlPage.depth, WebsiteCrawlPage.first_discovered_at, WebsiteCrawlPage.id
                    )
                    .limit(1)
                )
            ).first()
        return (row[0], row[1], row[2]) if row else None

    async def _process_next(self, run: _JobRun) -> bool:
        # Control check first: a paused/cancelled job or a disabled source stops here.
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, run.job_id)
        nxt = await self._next_page(run)
        if nxt is None:
            return False
        page_id, url, depth = nxt
        rules = await self._robots_for(run, url)
        if not rules.allowed(url):
            self.metrics.inc("robots_blocked")
            await self._record(
                run, page_id, status=PageStatus.BLOCKED_ROBOTS, error="robots_disallowed", robots=True
            )
            return True
        try:
            result = await self._fetch(
                run, url, read_body=is_html, accept="text/html, application/xhtml+xml, */*;q=0.5"
            )
        except FetchError as exc:
            await self._record(run, page_id, status=PageStatus.FAILED, error=exc.code, failed=True)
            return True

        if result.status in (429, 503) and "retry-after" in result.headers:
            run.rate_limit_retries[url] += 1
            self.metrics.inc("rate_limited")
            if run.rate_limit_retries[url] <= MAX_RATE_LIMIT_RETRIES:
                pause = _retry_after(result.headers["retry-after"])
                await self._hold(run, pause)
                await self._sleep(pause)
                return True  # page stays pending
            await self._record(
                run, page_id, status=PageStatus.FAILED, error="rate_limited", failed=True, result=result
            )
            return True

        final_url = result.url
        if result.redirects:
            try:
                final_url = run.scope.check(result.url)  # the fetcher checked the host; patterns too
            except ScopeRejected as exc:
                await self._record(
                    run, page_id, status=PageStatus.FAILED, error=f"redirect_{exc.reason}", failed=True
                )
                return True

        links_found: list[tuple[str, str]] = []
        canonical = title = None
        if result.body is not None and result.status == 200 and is_html(result.content_type):
            page = extract_links(result.body, result.content_type)
            title = page.title
            base = final_url
            if page.base:
                try:
                    base = run.scope.check(page.base, base=final_url)
                except ScopeRejected:
                    base = final_url  # an off-scope <base> is ignored
            if page.canonical:
                try:
                    canonical = run.scope.check(page.canonical, base=base)
                except ScopeRejected:
                    canonical = None
            nofollow = page.nofollow or "nofollow" in result.headers.get("x-robots-tag", "").lower()
            if depth < run.max_depth and not nofollow:
                seen: set[str] = set()
                for href in page.links:
                    try:
                        link = run.scope.check(href, base=base)
                    except ScopeRejected as exc:
                        if exc.reason not in ("empty",):
                            links_found.append(("", exc.reason))
                        continue
                    if link in seen or link == final_url:
                        continue
                    seen.add(link)
                    if not run.guard.allow(link):
                        links_found.append(("", "query_variant_limit"))
                        continue
                    links_found.append((link, href))
        await self._record(
            run,
            page_id,
            status=PageStatus.FETCHED,
            result=result,
            final_url=final_url if result.redirects else None,
            parent=url,
            depth=depth,
            links=links_found,
            canonical=canonical,
            title=title,
        )
        return True

    async def _record(
        self,
        run: _JobRun,
        page_id: uuid.UUID,
        *,
        status: PageStatus,
        error: str | None = None,
        result: FetchResult | None = None,
        final_url: str | None = None,
        parent: str | None = None,
        depth: int = 0,
        links: list[tuple[str, str]] | None = None,
        canonical: str | None = None,
        title: str | None = None,
        robots: bool = False,
        failed: bool = False,
    ) -> None:
        """Write one page result atomically, only while this worker still owns the job."""
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, run.job_id)
            values: dict[str, Any] = {
                "crawl_status": status.value,
                "error_code": error,
                "updated_at": func.now(),
            }
            if result is not None:
                values.update(
                    http_status=result.status if 100 <= result.status <= 599 else None,
                    content_type=result.content_type,
                    content_length=result.content_length
                    if result.content_length is not None
                    else (len(result.body) if result.body is not None else None),
                    last_fetched_at=func.now(),
                )
                job.bytes_downloaded += result.wire_bytes
            if final_url is not None:
                # Redirected: the original URL is recorded as such; the target holds the response.
                await session.execute(
                    update(WebsiteCrawlPage)
                    .where(WebsiteCrawlPage.id == page_id)
                    .values(
                        crawl_status=PageStatus.SKIPPED.value, error_code="redirected", updated_at=func.now()
                    )
                )
                await self._upsert(
                    session,
                    run,
                    job,
                    final_url,
                    original=final_url,
                    parent=parent,
                    method=DiscoveryMethod.REDIRECT,
                    depth=depth,
                )
                target = await session.scalar(
                    select(WebsiteCrawlPage.id).where(
                        WebsiteCrawlPage.source_id == run.source_id,
                        WebsiteCrawlPage.url_hash == url_hash(final_url),
                    )
                )
                page_id = target or page_id
            values.update(canonical_url=canonical, title=title)
            await session.execute(
                update(WebsiteCrawlPage).where(WebsiteCrawlPage.id == page_id).values(**values)
            )
            if status is PageStatus.FETCHED:
                job.pages_fetched += 1
                self.metrics.inc("pages_fetched")
            if failed:
                job.pages_failed += 1
            if robots:
                job.robots_blocked += 1
            for link, original in links or []:
                if not link:
                    self._reject(run, job, original)
                    continue
                await self._upsert(
                    session,
                    run,
                    job,
                    link,
                    original=original if len(original) <= 2048 else link,
                    parent=final_url or parent,
                    method=DiscoveryMethod.LINK,
                    depth=depth + 1,
                )


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _retry_after(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 30.0  # HTTP-date or garbage: a fixed, bounded pause
    return max(1.0, min(seconds, c.MAX_RETRY_AFTER_SECONDS))
