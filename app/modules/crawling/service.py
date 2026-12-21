"""Crawl configuration and crawl job administration (API side).

Rules:
* Every function checks ``knowledge.manage`` itself (the endpoints check too). Source approval
  stays with the Stage 3.2 status endpoint (``knowledge.approve``); nothing here approves,
  activates or bypasses review.
* Crawl settings live in ``website_crawl_configs`` (1:1 with a website source). Changing the
  crawl *scope* (domains, subdomains, patterns, depth, page limit, robots policy, sitemap
  discovery) of an approved/active/paused source sends the source back to ``pending_review``,
  like the Stage 3.2 ``REVIEW_FIELDS``.
* A job can be created or (re)started only for an ``active`` website source with ingestion
  method ``web_crawl`` and an enabled configuration. Archived, rejected, pending, approved-but-
  inactive and paused sources cannot be crawled.
* One active job per source (also enforced by a partial unique index). Jobs freeze the
  configuration at creation (``config_snapshot``); the worker reads only the snapshot.
* Admin changes are audited (``knowledge_audit_logs``, entity ``source``); the operational job
  history goes to ``website_crawl_job_events``.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.crawling.constants import (
    ACTIVE_JOB_STATUSES,
    JOB_TRANSITIONS,
    TERMINAL_JOB_STATUSES,
    CrawlEventType,
    CrawlJobStatus,
)
from app.modules.crawling.models import (
    WebsiteCrawlConfig,
    WebsiteCrawlJob,
    WebsiteCrawlJobEvent,
    WebsiteCrawlPage,
)
from app.modules.crawling.schemas import (
    CrawlConfigResponse,
    CrawlConfigUpdate,
    CrawlJobEventResponse,
    CrawlJobPage,
    CrawlJobResponse,
    CrawlPageList,
    CrawlPageResponse,
)
from app.modules.crawling.scope import CrawlScope, ScopeRejected, is_subdomain_of, normalize_host
from app.modules.knowledge import sources
from app.modules.knowledge.audit import record_knowledge_event, redact
from app.modules.knowledge.constants import (
    REVIEWED_SOURCE_STATUSES,
    AuditEntity,
    IngestionMethod,
    SourceStatus,
    SourceType,
)
from app.modules.knowledge.models import KnowledgeSource
from app.modules.knowledge.url_validation import check_url
from app.modules.users.permissions import Permissions

SCOPE_FIELDS = frozenset(
    {
        "allowed_domains",
        "allowed_subdomains",
        "include_patterns",
        "exclude_patterns",
        "max_depth",
        "max_pages",
        "robots_policy",
        "sitemap_discovery",
    }
)
CONFIG_FIELDS = (
    "enabled",
    "allowed_domains",
    "allowed_subdomains",
    "max_depth",
    "max_pages",
    "requests_per_second",
    "concurrency",
    "connect_timeout_seconds",
    "read_timeout_seconds",
    "max_response_bytes",
    "user_agent",
    "sitemap_discovery",
    "robots_policy",
    "include_patterns",
    "exclude_patterns",
)
_MAX_MESSAGE = 1000


def _require_manage(actor: AuthenticatedUser) -> None:
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()


def config_etag(config: WebsiteCrawlConfig) -> str:
    digest = hashlib.sha256(f"{config.source_id}:{config.updated_at.isoformat()}".encode()).hexdigest()[:32]
    return f'"{digest}"'


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def to_config_response(config: WebsiteCrawlConfig, source: KnowledgeSource) -> CrawlConfigResponse:
    return CrawlConfigResponse(
        source_id=config.source_id,
        **{name: getattr(config, name) for name in CONFIG_FIELDS},
        created_by_id=config.created_by_id,
        updated_by_id=config.updated_by_id,
        created_at=config.created_at,
        updated_at=config.updated_at,
        source_status=source.status,
    )


def _validated_values(source: KnowledgeSource, data: CrawlConfigUpdate) -> dict[str, Any]:
    if source.base_url is None:
        raise ConflictError("The website source has no base URL.")
    base_host = check_url(source.base_url, field_name="base_url").host
    # normalize_host raises UrlRejectedError: a 422 naming the field, without echoing the input.
    domains = _dedupe([normalize_host(d) for d in data.allowed_domains]) or [base_host]
    subdomains = _dedupe(
        [normalize_host(d, field_name="allowed_subdomains") for d in data.allowed_subdomains]
    )
    if base_host not in domains and not any(is_subdomain_of(base_host, d) for d in domains):
        raise InvalidInputError("allowed_domains", "The source's own host must be an allowed domain.")
    if base_host not in domains and base_host not in subdomains:
        raise InvalidInputError(
            "allowed_subdomains", "The source's host is a subdomain: list it in allowed_subdomains."
        )
    for host in subdomains:
        if host in domains or not any(is_subdomain_of(host, d) for d in domains):
            raise InvalidInputError(
                "allowed_subdomains", "Each subdomain must belong to (and differ from) an allowed domain."
            )
    for name in ("include_patterns", "exclude_patterns"):
        for pattern in getattr(data, name):
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in pattern):
                raise InvalidInputError(name, "Patterns must not contain control characters.")
    scope = CrawlScope(
        allowed_hosts=frozenset([*domains, *subdomains]),
        include_patterns=tuple(data.include_patterns),
        exclude_patterns=tuple(data.exclude_patterns),
    )
    try:
        scope.check(source.base_url)
    except ScopeRejected as exc:
        raise InvalidInputError(
            "include_patterns", f"The source URL itself would not be crawled ({exc.reason})."
        ) from None
    values = data.model_dump()
    values.update(
        allowed_domains=domains,
        allowed_subdomains=subdomains,
        robots_policy=data.robots_policy.value,
        include_patterns=_dedupe(data.include_patterns),
        exclude_patterns=_dedupe(data.exclude_patterns),
    )
    return values


async def _source(session: AsyncSession, source_id: uuid.UUID, *, lock: bool = False) -> KnowledgeSource:
    return await sources._get(session, source_id, lock=lock)


async def get_config(
    session: AsyncSession, actor: AuthenticatedUser, source_id: uuid.UUID
) -> tuple[WebsiteCrawlConfig, KnowledgeSource]:
    _require_manage(actor)
    source = await _source(session, source_id)
    config = await session.get(WebsiteCrawlConfig, source_id)
    if config is None:
        raise NotFoundError("This source has no crawl configuration.")
    return config, source


async def put_config(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    data: CrawlConfigUpdate,
    *,
    if_match: str | None = None,
    client: ClientInfo | None = None,
) -> tuple[WebsiteCrawlConfig, KnowledgeSource]:
    """Create or replace the crawl configuration of a website source."""
    _require_manage(actor)
    source = await _source(session, source_id, lock=True)
    if source.source_type != SourceType.WEBSITE:
        raise ConflictError("Crawl settings exist only for website sources.")
    if source.status in {SourceStatus.ARCHIVED, SourceStatus.REJECTED}:
        raise ConflictError("An archived or rejected source cannot be configured for crawling.")
    values = _validated_values(source, data)
    config = (
        await session.execute(
            select(WebsiteCrawlConfig)
            .where(WebsiteCrawlConfig.source_id == source_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if config is not None and if_match is not None and if_match.strip() not in ("", "*"):
        if config_etag(config) not in {t.strip().removeprefix("W/") for t in if_match.split(",")}:
            raise sources.PreconditionFailedError("The crawl configuration was changed by someone else.")

    old: dict[str, Any] = {}
    new: dict[str, Any] = {}
    if config is None:
        config = WebsiteCrawlConfig(source_id=source_id, created_by_id=actor.id, **values)
        session.add(config)
        new = dict(values)
        changed_scope = True
        action = "crawl_config.created"
    else:
        for name, value in values.items():
            if getattr(config, name) != value:
                old[name], new[name] = getattr(config, name), value
                setattr(config, name, value)
        if not new:
            return config, source
        changed_scope = bool(SCOPE_FIELDS & new.keys())
        action = "crawl_config.updated"
    config.updated_by_id = actor.id
    if changed_scope and source.status in REVIEWED_SOURCE_STATUSES:
        # The approver reviewed a different crawl scope: review again before crawling.
        old["source_status"], new["source_status"] = source.status, SourceStatus.PENDING_REVIEW.value
        source.status = SourceStatus.PENDING_REVIEW.value
        source.updated_by_id = actor.id
    record_knowledge_event(
        session,
        action,
        AuditEntity.SOURCE,
        source.id,
        actor_id=actor.id,
        client=client,
        old_values=old or None,
        new_values=new,
    )
    await session.commit()
    await session.refresh(config)
    return config, source


# --- Jobs ---------------------------------------------------------------------------------------


def to_job_response(job: WebsiteCrawlJob) -> CrawlJobResponse:
    return CrawlJobResponse.model_validate(job, from_attributes=True)


def add_event(
    session: AsyncSession,
    job: WebsiteCrawlJob,
    event_type: CrawlEventType,
    *,
    from_status: str | None = None,
    to_status: str | None = None,
    message: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        WebsiteCrawlJobEvent(
            job_id=job.id,
            event_type=event_type.value,
            from_status=from_status,
            to_status=to_status,
            message=message[:_MAX_MESSAGE],
            details=redact(details) or {},
        )
    )


def move(session: AsyncSession, job: WebsiteCrawlJob, target: CrawlJobStatus, message: str = "") -> None:
    """Apply one transition from ``JOB_TRANSITIONS`` (409 otherwise) and record the event."""
    current = CrawlJobStatus(job.status)
    if target not in JOB_TRANSITIONS[current]:
        raise ConflictError(f"A crawl job cannot move from '{current.value}' to '{target.value}'.")
    job.status = target.value
    if target is not CrawlJobStatus.RUNNING:
        job.worker_id = None  # releasing the lease fences out the worker at its next checkpoint
        job.lease_expires_at = None
    if target in TERMINAL_JOB_STATUSES:
        job.finished_at = datetime.now(UTC)
    add_event(
        session,
        job,
        CrawlEventType.STATUS_CHANGED,
        from_status=current.value,
        to_status=target.value,
        message=message,
    )


async def ensure_crawlable(session: AsyncSession, source: KnowledgeSource) -> WebsiteCrawlConfig:
    if source.source_type != SourceType.WEBSITE or source.ingestion_method != IngestionMethod.WEB_CRAWL:
        raise ConflictError("Only website sources with ingestion method 'web_crawl' can be crawled.")
    if source.status != SourceStatus.ACTIVE:
        raise ConflictError("Only an approved, active source can be crawled.")
    config = await session.get(WebsiteCrawlConfig, source.id)
    if config is None:
        raise ConflictError("Configure crawling for this source first.")
    if not config.enabled:
        raise ConflictError("Crawling is disabled for this source.")
    return config


def snapshot(source: KnowledgeSource, config: WebsiteCrawlConfig) -> dict[str, Any]:
    data = {name: getattr(config, name) for name in CONFIG_FIELDS if name != "enabled"}
    data["seed_url"] = source.base_url
    return data


def _audit_job(
    session: AsyncSession,
    action: str,
    job: WebsiteCrawlJob,
    actor: AuthenticatedUser,
    client: ClientInfo | None,
    old_status: str | None,
) -> None:
    record_knowledge_event(
        session,
        action,
        AuditEntity.SOURCE,
        job.source_id,
        actor_id=actor.id,
        client=client,
        old_values={"job_status": old_status} if old_status else None,
        new_values={"job_id": job.id, "job_status": job.status},
    )


async def create_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    *,
    start: bool = False,
    client: ClientInfo | None = None,
) -> WebsiteCrawlJob:
    _require_manage(actor)
    source = await _source(session, source_id, lock=True)  # serialises job creation per source
    config = await ensure_crawlable(session, source)
    active = await session.scalar(
        select(WebsiteCrawlJob.id).where(
            WebsiteCrawlJob.source_id == source_id,
            WebsiteCrawlJob.status.in_([s.value for s in ACTIVE_JOB_STATUSES]),
        )
    )
    if active is not None:
        raise ConflictError("This source already has an active crawl job.")
    job = WebsiteCrawlJob(
        id=uuid.uuid4(),
        source_id=source_id,
        status=CrawlJobStatus.PENDING.value,
        config_snapshot=snapshot(source, config),
        requested_by_id=actor.id,
    )
    session.add(job)
    add_event(session, job, CrawlEventType.CREATED, to_status=CrawlJobStatus.PENDING.value)
    if start:
        move(session, job, CrawlJobStatus.QUEUED)
    _audit_job(session, "crawl_job.created", job, actor, client, None)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError("This source already has an active crawl job.") from None
    await session.refresh(job)
    return job


async def _locked_job(session: AsyncSession, job_id: uuid.UUID) -> WebsiteCrawlJob:
    job = (
        await session.execute(
            select(WebsiteCrawlJob)
            .where(WebsiteCrawlJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError("Crawl job not found.")
    return job


_ACTIONS = {
    "start": (CrawlJobStatus.QUEUED, {CrawlJobStatus.PENDING}),
    "resume": (CrawlJobStatus.QUEUED, {CrawlJobStatus.PAUSED}),
    "pause": (CrawlJobStatus.PAUSED, {CrawlJobStatus.QUEUED, CrawlJobStatus.RUNNING}),
    "cancel": (CrawlJobStatus.CANCELLED, set(ACTIVE_JOB_STATUSES)),
}


_PAST = {"start": "started", "resume": "resumed", "pause": "paused", "cancel": "cancelled"}


async def change_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    job_id: uuid.UUID,
    action: str,
    *,
    client: ClientInfo | None = None,
) -> WebsiteCrawlJob:
    """start / pause / resume / cancel. Start and resume re-check that the source is crawlable."""
    _require_manage(actor)
    target, allowed_from = _ACTIONS[action]
    job = await _locked_job(session, job_id)
    current = CrawlJobStatus(job.status)
    if current not in allowed_from:
        raise ConflictError(f"A crawl job in status '{current.value}' cannot be {_PAST[action]}.")
    if action in ("start", "resume"):
        await ensure_crawlable(session, await _source(session, job.source_id))
    move(session, job, target, message=action)
    _audit_job(session, f"crawl_job.{action}", job, actor, client, current.value)
    await session.commit()
    await session.refresh(job)
    return job


async def get_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> WebsiteCrawlJob:
    _require_manage(actor)
    job = await session.get(WebsiteCrawlJob, job_id)
    if job is None:
        raise NotFoundError("Crawl job not found.")
    return job


async def list_jobs(
    session: AsyncSession, actor: AuthenticatedUser, source_id: uuid.UUID, *, page: int, page_size: int
) -> CrawlJobPage:
    _require_manage(actor)
    await _source(session, source_id)
    where = WebsiteCrawlJob.source_id == source_id
    total = await session.scalar(select(func.count()).select_from(WebsiteCrawlJob).where(where))
    rows = await session.scalars(
        select(WebsiteCrawlJob)
        .where(where)
        .order_by(WebsiteCrawlJob.created_at.desc(), WebsiteCrawlJob.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return CrawlJobPage(
        items=[to_job_response(j) for j in rows], total=total or 0, page=page, page_size=page_size
    )


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID
) -> list[CrawlJobEventResponse]:
    await get_job(session, actor, job_id)
    rows = await session.scalars(
        select(WebsiteCrawlJobEvent)
        .where(WebsiteCrawlJobEvent.job_id == job_id)
        .order_by(WebsiteCrawlJobEvent.created_at, WebsiteCrawlJobEvent.id)
        .limit(1000)
    )
    return [CrawlJobEventResponse.model_validate(e, from_attributes=True) for e in rows]


async def list_pages(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    *,
    page: int,
    page_size: int,
    crawl_status: str | None = None,
    job_id: uuid.UUID | None = None,
) -> CrawlPageList:
    _require_manage(actor)
    await _source(session, source_id)
    filters = [WebsiteCrawlPage.source_id == source_id]
    if crawl_status is not None:
        filters.append(WebsiteCrawlPage.crawl_status == crawl_status)
    if job_id is not None:
        filters.append(WebsiteCrawlPage.last_job_id == job_id)
    total = await session.scalar(select(func.count()).select_from(WebsiteCrawlPage).where(*filters))
    rows = await session.scalars(
        select(WebsiteCrawlPage)
        .where(*filters)
        .order_by(WebsiteCrawlPage.depth, WebsiteCrawlPage.first_discovered_at, WebsiteCrawlPage.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return CrawlPageList(
        items=[CrawlPageResponse.model_validate(p, from_attributes=True) for p in rows],
        total=total or 0,
        page=page,
        page_size=page_size,
    )
