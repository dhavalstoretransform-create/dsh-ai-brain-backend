"""Stage 3.8.2 Part B (D5, D6): retrieval audit rows, fail-closed hashing, append-only, retention.

Runs on the local *_test database. Old rows are back-dated with a raw INSERT (``created_at`` is
the only way to simulate age); every other row goes through ``record_retrieval_event``.
"""

import logging
import uuid

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import Database
from app.modules.audit.models import AuditLog
from app.modules.retrieval.audit import count_expired, purge_expired, record_retrieval_event
from app.modules.retrieval.hashing import AuditKeyMissingError, QueryHasher
from app.modules.retrieval.models import (
    MAX_LOGGED_CHUNK_IDS,
    KnowledgeRetrievalEvent,
    RetrievalEndpoint,
    RetrievalOutcome,
)
from tests.integration.kms_fixtures import make_agent, make_user
from tests.unit.test_config import make

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

KEY = "integration-hmac-key-0123456789abcdef"
QUERY = "what is the refund policy for premium members"


def hasher(**overrides: object) -> QueryHasher:
    return QueryHasher.from_settings(make(**({"RETRIEVAL_AUDIT_HMAC_KEY": KEY} | overrides)))


async def record(
    session: AsyncSession, h: QueryHasher | None = None, **overrides: object
) -> KnowledgeRetrievalEvent:
    values: dict[str, object] = {
        "endpoint": RetrievalEndpoint.SEARCH,
        "outcome": RetrievalOutcome.OK,
        "user_id": await make_user(session),
        "query": QUERY,
        "k": 5,
        "candidate_count": 8,
        "authorized_count": 4,
        "returned_chunk_ids": [uuid.uuid4() for _ in range(3)],
        "latency_ms": 12,
    }
    return await record_retrieval_event(session, h or hasher(), **(values | overrides))  # type: ignore[arg-type]


async def insert_aged(session: AsyncSession, days: int) -> uuid.UUID:
    event_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO knowledge_retrieval_events (id, created_at, endpoint, outcome) "
            "VALUES (:id, clock_timestamp() - make_interval(days => :days), 'search', 'ok')"
        ),
        {"id": event_id, "days": days},
    )
    return event_id


async def event_ids(session: AsyncSession) -> set[uuid.UUID]:
    return set((await session.scalars(select(KnowledgeRetrievalEvent.id))).all())


async def test_the_query_is_stored_only_as_hmac_key_id_and_length(kms_session: AsyncSession) -> None:
    h = hasher()
    agent = await make_agent(kms_session)
    event = await record(kms_session, h, agent_id=agent.id)
    await kms_session.commit()

    row = (
        await kms_session.execute(
            text("SELECT to_jsonb(e)::text FROM knowledge_retrieval_events e WHERE id = :id"),
            {"id": event.id},
        )
    ).scalar_one()
    assert QUERY not in row
    assert "refund" not in row
    assert KEY not in row
    assert event.query_key_id == "k1"
    assert event.query_chars == len(QUERY)
    assert h.matches(QUERY, event.query_key_id, event.query_hmac)  # type: ignore[arg-type]
    assert event.returned_count == 3 and len(event.returned_chunk_ids) == 3
    assert event.agent_id == agent.id and event.endpoint == "search" and event.outcome == "ok"


async def test_identical_queries_share_a_digest(kms_session: AsyncSession) -> None:
    first, second = await record(kms_session), await record(kms_session)
    other = await record(kms_session, query="a different question")
    assert first.query_hmac == second.query_hmac != other.query_hmac


async def test_only_the_first_chunk_ids_are_logged_but_all_are_counted(kms_session: AsyncSession) -> None:
    ids = [uuid.uuid4() for _ in range(MAX_LOGGED_CHUNK_IDS + 5)]
    event = await record(kms_session, candidate_count=40, authorized_count=30, returned_chunk_ids=ids)
    assert event.returned_count == len(ids)
    assert event.returned_chunk_ids == ids[:MAX_LOGGED_CHUNK_IDS]


async def test_denied_and_invalid_requests_are_recorded(kms_session: AsyncSession) -> None:
    denied = await record(
        kms_session,
        endpoint=RetrievalEndpoint.CONTEXT,
        outcome=RetrievalOutcome.DENIED,
        candidate_count=0,
        authorized_count=0,
        returned_chunk_ids=[],
    )
    invalid = await record(
        kms_session,
        outcome=RetrievalOutcome.INVALID,
        query=None,
        candidate_count=0,
        authorized_count=0,
        returned_chunk_ids=[],
    )
    assert denied.outcome == "denied" and denied.endpoint == "context" and denied.returned_count == 0
    assert invalid.query_hmac is None and invalid.query_key_id is None and invalid.query_chars == 0


async def test_recording_fails_closed_without_a_key(kms_session: AsyncSession) -> None:
    with pytest.raises(AuditKeyMissingError):
        await record(kms_session, QueryHasher.from_settings(make()))
    with pytest.raises(AuditKeyMissingError):  # even with no query to hash
        await record(kms_session, QueryHasher.from_settings(make()), query=None)
    assert await event_ids(kms_session) == set()


async def test_optional_audit_without_a_key_records_length_only(kms_session: AsyncSession) -> None:
    event = await record(kms_session, QueryHasher.from_settings(make(RETRIEVAL_AUDIT_REQUIRED=False)))
    assert event.query_hmac is None and event.query_key_id is None and event.query_chars == len(QUERY)


async def test_rotation_keeps_old_rows_matchable(kms_session: AsyncSession) -> None:
    old_key = "previous-hmac-key-0123456789abcdef-x"
    before = await record(
        kms_session, hasher(RETRIEVAL_AUDIT_HMAC_KEY=old_key, RETRIEVAL_AUDIT_HMAC_KEY_ID="k1")
    )
    rotated = hasher(RETRIEVAL_AUDIT_HMAC_KEY_ID="k2", RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=f"k1:{old_key}")
    after = await record(kms_session, rotated)

    assert (before.query_key_id, after.query_key_id) == ("k1", "k2")
    assert before.query_hmac != after.query_hmac
    assert rotated.matches(QUERY, "k1", before.query_hmac)  # type: ignore[arg-type]
    assert rotated.matches(QUERY, "k2", after.query_hmac)  # type: ignore[arg-type]


async def test_the_hmac_key_never_reaches_the_logs(
    kms_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await record(kms_session)
    await kms_session.commit()
    await purge_expired(kms_session, 90)
    await kms_session.commit()
    assert KEY not in caplog.text
    assert QUERY not in caplog.text


# --- Append-only (D6) -----------------------------------------------------------------------------


async def test_events_cannot_be_updated(kms_session: AsyncSession) -> None:
    event_id = (await record(kms_session)).id
    await kms_session.commit()
    for values in (
        {"outcome": "denied"},
        {"query_chars": 1},
        {"returned_count": 0, "returned_chunk_ids": []},
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            await kms_session.execute(
                update(KnowledgeRetrievalEvent).where(KnowledgeRetrievalEvent.id == event_id).values(**values)
            )
        await kms_session.rollback()


async def test_events_cannot_be_deleted_outside_the_purge(kms_session: AsyncSession) -> None:
    recent = (await record(kms_session)).id
    old = await insert_aged(kms_session, 400)
    await kms_session.commit()
    for event_id in (recent, old):
        with pytest.raises(DBAPIError, match="append-only"):
            await kms_session.execute(
                delete(KnowledgeRetrievalEvent).where(KnowledgeRetrievalEvent.id == event_id)
            )
        await kms_session.rollback()
    with pytest.raises(DBAPIError, match="append-only"):
        await kms_session.execute(text("DELETE FROM knowledge_retrieval_events"))
    await kms_session.rollback()
    assert await event_ids(kms_session) == {recent, old}


async def test_the_purge_flag_cannot_delete_rows_inside_retention(kms_session: AsyncSession) -> None:
    recent = (await record(kms_session)).id
    await kms_session.commit()
    await kms_session.execute(text("SELECT set_config('dsh.retrieval_events_purge', 'on', true)"))
    await kms_session.execute(text("SELECT set_config('dsh.retrieval_events_retention_days', '30', true)"))
    with pytest.raises(DBAPIError, match="retention period"):
        await kms_session.execute(delete(KnowledgeRetrievalEvent).where(KnowledgeRetrievalEvent.id == recent))
    await kms_session.rollback()

    old = await insert_aged(kms_session, 40)
    await kms_session.commit()
    await kms_session.execute(text("SELECT set_config('dsh.retrieval_events_purge', 'on', true)"))
    await kms_session.execute(text("SELECT set_config('dsh.retrieval_events_retention_days', '7', true)"))
    with pytest.raises(DBAPIError, match="retention period"):  # under the 30-day floor
        await kms_session.execute(delete(KnowledgeRetrievalEvent).where(KnowledgeRetrievalEvent.id == old))
    await kms_session.rollback()
    assert await event_ids(kms_session) == {recent, old}


# --- Retention purge (D6) -------------------------------------------------------------------------


async def test_purge_removes_only_expired_events_and_is_audited(kms_session: AsyncSession) -> None:
    await kms_session.execute(text("TRUNCATE audit_logs"))
    keep = {(await record(kms_session)).id, await insert_aged(kms_session, 60)}
    await insert_aged(kms_session, 91)
    await insert_aged(kms_session, 365)
    await kms_session.commit()

    assert await count_expired(kms_session, 90) == 2
    result = await purge_expired(kms_session, 90, batch_size=1)  # several batches
    await kms_session.commit()

    assert result.deleted == 2 and result.retention_days == 90
    assert await event_ids(kms_session) == keep
    audit = (
        await kms_session.scalars(
            select(AuditLog).where(AuditLog.event_type == "knowledge.retrieval_events_purged")
        )
    ).all()
    assert len(audit) == 1
    assert audit[0].details["deleted"] == 2 and audit[0].details["retention_days"] == 90
    assert audit[0].actor_user_id is None

    # The flag is off again after the purge, in the same transaction.
    with pytest.raises(DBAPIError, match="append-only"):
        await kms_session.execute(delete(KnowledgeRetrievalEvent))
    await kms_session.rollback()


async def test_a_rolled_back_purge_deletes_nothing(kms_session: AsyncSession) -> None:
    old = await insert_aged(kms_session, 200)
    await kms_session.commit()
    result = await purge_expired(kms_session, 90)
    assert result.deleted == 1
    await kms_session.rollback()
    assert await event_ids(kms_session) == {old}


async def test_purge_refuses_a_period_under_the_floor(kms_session: AsyncSession) -> None:
    await insert_aged(kms_session, 400)
    await kms_session.commit()
    with pytest.raises(ValueError, match="at least 30"):
        await purge_expired(kms_session, 29)
    assert len(await event_ids(kms_session)) == 1


async def test_purge_setting_does_not_leak_to_other_transactions(kms_db: Database) -> None:
    async with kms_db.session_factory() as first:
        old = await insert_aged(first, 200)
        await first.commit()
        await purge_expired(first, 90)
        await first.rollback()
        async with kms_db.session_factory() as second:
            with pytest.raises(DBAPIError, match="append-only"):
                await second.execute(delete(KnowledgeRetrievalEvent).where(KnowledgeRetrievalEvent.id == old))
            await second.rollback()
        assert (await first.scalar(select(func.count()).select_from(KnowledgeRetrievalEvent))) == 1


async def test_deleting_a_user_keeps_their_events(kms_session: AsyncSession) -> None:
    event = await record(kms_session)
    event_id, user_id, digest = event.id, event.user_id, event.query_hmac
    await kms_session.commit()
    await kms_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    await kms_session.commit()
    kms_session.expire_all()
    kept = await kms_session.get(KnowledgeRetrievalEvent, event_id)
    assert kept is not None and kept.user_id is None and kept.query_hmac == digest
