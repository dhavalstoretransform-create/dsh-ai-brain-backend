"""agent authorization (Stage 3.8.2 Part B)

Revision ID: 0009_agent_authorization
Revises: 0008_qdrant_indexing
Create Date: 2026-12-23 20:00:00.000000

Written by hand, checked with ``alembic check``. Additive: no existing row is changed and nothing
is seeded. No agent is activated; no role mapping or access rule is created.
* knowledge_agent_roles: which user roles may use an agent (unique agent + role; the agent
  cascades, a mapped role cannot be deleted). Empty: every mapping is an owner decision.
* knowledge_retrieval_events: one row per retrieval request (written from Stage 3.8.3). Stores
  HMAC-SHA256 of the query, the key id and the character count, never the query text; at most 20
  returned chunk ids, never chunk text or vectors.
* kms_retrieval_events_guard(): UPDATE refused (except the user FK clearing itself after the user is
  deleted); DELETE refused except in the controlled purge, which sets transaction-local flags,
  and only for rows older than the retention period (at least 30 days).
* downgrade() refuses to run while either table has rows (owner decisions or audit history would
  be destroyed). Never run it against production.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_agent_authorization"
down_revision: str | Sequence[str] | None = "0008_qdrant_indexing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GUARD_FUNCTION = """
CREATE FUNCTION kms_retrieval_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    days integer;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- Only the user FK may clear itself, and only once that user no longer exists.
        IF OLD.user_id IS NOT NULL AND NEW.user_id IS NULL
           AND (to_jsonb(NEW) - 'user_id') = (to_jsonb(OLD) - 'user_id')
           AND NOT EXISTS (SELECT 1 FROM users WHERE id = OLD.user_id) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'UPDATE on % is not allowed: rows are append-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF current_setting('dsh.retrieval_events_purge', true) = 'on' THEN
        days := NULLIF(current_setting('dsh.retrieval_events_retention_days', true), '')::integer;
        IF days IS NOT NULL AND days >= 30
           AND OLD.created_at < clock_timestamp() - make_interval(days => days) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'retrieval event % is still within its retention period', OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RAISE EXCEPTION 'DELETE on % is not allowed: rows are append-only', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$
"""
GUARD_TRIGGER = """
CREATE TRIGGER trg_knowledge_retrieval_events_guard
    BEFORE UPDATE OR DELETE ON knowledge_retrieval_events
    FOR EACH ROW EXECUTE FUNCTION kms_retrieval_events_guard()
"""


def upgrade() -> None:
    op.create_table(
        "knowledge_agent_roles",
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), server_default="", nullable=False),
        sa.Column("granted_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["knowledge_agents.id"],
            name=op.f("fk_knowledge_agent_roles_agent_id_knowledge_agents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by_id"],
            ["users.id"],
            name=op.f("fk_knowledge_agent_roles_granted_by_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_knowledge_agent_roles_role_id_roles"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_knowledge_agent_roles")),
        sa.UniqueConstraint("agent_id", "role_id", name="uq_knowledge_agent_roles_agent_role"),
    )
    op.create_index(
        op.f("ix_knowledge_agent_roles_role_id"), "knowledge_agent_roles", ["role_id"], unique=False
    )

    op.create_table(
        "knowledge_retrieval_events",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("endpoint", sa.String(length=16), nullable=False),
        sa.Column("collection_id", sa.Uuid(), nullable=True),
        sa.Column("query_hmac", sa.String(length=64), nullable=True),
        sa.Column("query_key_id", sa.String(length=32), nullable=True),
        sa.Column("query_chars", sa.Integer(), server_default="0", nullable=False),
        sa.Column("k", sa.Integer(), server_default="0", nullable=False),
        sa.Column("candidate_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("authorized_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("returned_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "returned_chunk_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
        sa.Column("latency_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "endpoint IN ('search', 'context')", name=op.f("ck_knowledge_retrieval_events_endpoint_valid")
        ),
        sa.CheckConstraint(
            "outcome IN ('ok', 'denied', 'rate_limited', 'unavailable', 'invalid')",
            name=op.f("ck_knowledge_retrieval_events_outcome_valid"),
        ),
        sa.CheckConstraint(
            "query_hmac IS NULL OR query_hmac ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_knowledge_retrieval_events_query_hmac_format"),
        ),
        sa.CheckConstraint(
            "query_key_id IS NULL OR query_key_id ~ '^[a-z0-9][a-z0-9_-]{0,31}$'",
            name=op.f("ck_knowledge_retrieval_events_query_key_id_format"),
        ),
        sa.CheckConstraint(
            "(query_hmac IS NULL) = (query_key_id IS NULL)",
            name=op.f("ck_knowledge_retrieval_events_query_hmac_has_key_id"),
        ),
        sa.CheckConstraint(
            "query_chars >= 0 AND k >= 0 AND candidate_count >= 0 AND authorized_count >= 0 "
            "AND returned_count >= 0 AND latency_ms >= 0",
            name=op.f("ck_knowledge_retrieval_events_counts_non_negative"),
        ),
        sa.CheckConstraint(
            "authorized_count <= candidate_count",
            name=op.f("ck_knowledge_retrieval_events_authorized_within_candidates"),
        ),
        sa.CheckConstraint(
            "returned_count <= authorized_count",
            name=op.f("ck_knowledge_retrieval_events_returned_within_authorized"),
        ),
        sa.CheckConstraint(
            "cardinality(returned_chunk_ids) <= 20",
            name=op.f("ck_knowledge_retrieval_events_returned_chunk_ids_bounded"),
        ),
        sa.CheckConstraint(
            "cardinality(returned_chunk_ids) <= returned_count",
            name=op.f("ck_knowledge_retrieval_events_returned_chunk_ids_counted"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["knowledge_agents.id"],
            name=op.f("fk_knowledge_retrieval_events_agent_id_knowledge_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["collection_id"],
            ["knowledge_vector_collections.id"],
            name=op.f("fk_knowledge_retrieval_events_collection_id_knowledge_vector_collections"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_knowledge_retrieval_events_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_knowledge_retrieval_events")),
    )
    op.create_index("ix_knowledge_retrieval_events_created_at", "knowledge_retrieval_events", ["created_at"])
    op.create_index(
        "ix_knowledge_retrieval_events_agent_created",
        "knowledge_retrieval_events",
        ["agent_id", "created_at"],
    )
    op.create_index(
        "ix_knowledge_retrieval_events_user_created", "knowledge_retrieval_events", ["user_id", "created_at"]
    )
    op.execute(GUARD_FUNCTION)
    op.execute(GUARD_TRIGGER)


def _refuse_if_rows() -> None:
    counts = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM knowledge_agent_roles), "
                "(SELECT count(*) FROM knowledge_retrieval_events)"
            )
        )
        .one()
    )
    if any(counts):
        raise RuntimeError(
            f"agent authorization data exists (agent roles, retrieval events = {tuple(counts)}): the "
            "downgrade would destroy it. Nothing was changed."
        )


def downgrade() -> None:
    _refuse_if_rows()
    op.execute("DROP TRIGGER IF EXISTS trg_knowledge_retrieval_events_guard ON knowledge_retrieval_events")
    op.execute("DROP FUNCTION IF EXISTS kms_retrieval_events_guard()")
    op.drop_index("ix_knowledge_retrieval_events_user_created", table_name="knowledge_retrieval_events")
    op.drop_index("ix_knowledge_retrieval_events_agent_created", table_name="knowledge_retrieval_events")
    op.drop_index("ix_knowledge_retrieval_events_created_at", table_name="knowledge_retrieval_events")
    op.drop_table("knowledge_retrieval_events")
    op.drop_index(op.f("ix_knowledge_agent_roles_role_id"), table_name="knowledge_agent_roles")
    op.drop_table("knowledge_agent_roles")
