"""security audit log append-only (Phase 0 stabilization)

Revision ID: 0010_audit_logs_append_only
Revises: 0009_agent_authorization
Create Date: 2026-12-25 18:00:00.000000

Written by hand. Additive: no table, column or row changes.
* audit_logs_append_only(): UPDATE and DELETE on ``audit_logs`` are refused. The only exception is the
  ``ON DELETE SET NULL`` action of the two user foreign keys (``actor_user_id``, ``target_user_id``):
  a column may change from a user id to NULL, and only once that user no longer exists, with every
  other column unchanged. A direct UPDATE therefore cannot anonymise or rewrite rows of an existing
  user. TRUNCATE does not fire row triggers (tests use it to reset the table).
* downgrade() drops the trigger and function only.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010_audit_logs_append_only"
down_revision: str | Sequence[str] | None = "0009_agent_authorization"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GUARD_FUNCTION = """
CREATE FUNCTION audit_logs_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    user_columns text[] := ARRAY['actor_user_id', 'target_user_id'];
    col text;
    old_value text;
    new_value text;
BEGIN
    IF TG_OP = 'UPDATE'
       AND (to_jsonb(NEW) - user_columns) = (to_jsonb(OLD) - user_columns) THEN
        FOREACH col IN ARRAY user_columns LOOP
            old_value := to_jsonb(OLD) ->> col;
            new_value := to_jsonb(NEW) ->> col;
            IF new_value IS DISTINCT FROM old_value THEN
                IF new_value IS NOT NULL
                   OR EXISTS (SELECT 1 FROM users WHERE id = old_value::uuid) THEN
                    RAISE EXCEPTION 'UPDATE on audit_logs is not allowed: rows are append-only'
                        USING ERRCODE = 'restrict_violation';
                END IF;
            END IF;
        END LOOP;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '% on audit_logs is not allowed: rows are append-only', TG_OP
        USING ERRCODE = 'restrict_violation';
END $$
"""

TRIGGER = """
CREATE TRIGGER trg_audit_logs_append_only
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION audit_logs_append_only()
"""


def upgrade() -> None:
    op.execute(GUARD_FUNCTION)
    op.execute(TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_append_only ON audit_logs")
    op.execute("DROP FUNCTION IF EXISTS audit_logs_append_only()")
