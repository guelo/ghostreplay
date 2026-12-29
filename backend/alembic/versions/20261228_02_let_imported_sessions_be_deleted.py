"""Exempt imported games from the SRS session delete guard (PostgreSQL only).

The guard refuses to delete a session at or below the user's fold prefix and, once the
freeze is on, one older than the mutation window. Both protect practice events, which
only a game played here can have. Most imported games are older than either limit, so
without this nobody could remove them (g-remove-imports).

Nothing else in the function changes, and the guard on the events themselves stays as it
is; test_opportunity_lifecycle_migration.py holds both directions to that. SQLite has no
triggers.

Revision ID: 20261228_02
Revises: 20261228_01
"""

from alembic import op

revision = "20261228_02"
down_revision = "20261228_01"
branch_labels = None
depends_on = None

PURGE_MODE = "ghostreplay.srs_purge_mode"
PURGE_USER = "ghostreplay.srs_purge_user_id"

IMPORT_EXEMPTION = """
    -- An imported game never has practice events, so there is nothing to protect.
    IF OLD.source <> 'ghostreplay' THEN
        RETURN OLD;
    END IF;
"""

_SESSION_GUARD = """
CREATE OR REPLACE FUNCTION srs_guard_session_delete() RETURNS trigger AS $$
DECLARE
    policy opportunity_retention_policy%ROWTYPE;
    prefix timestamptz;
BEGIN
    -- Whole-user training/account purge. BOTH markers must match exactly: the
    -- mode alone would let any transaction that ever set it delete any user's
    -- sessions, and the id alone would let an unrelated operation inherit the
    -- escape. current_setting(..., true) returns NULL when unset.
    IF current_setting('{PURGE_MODE}', true) = 'user_training'
       AND current_setting('{PURGE_USER}', true) = OLD.user_id::text THEN
        RETURN OLD;
    END IF;
{IMPORT_EXEMPTION}
    SELECT folded_through_started_at INTO prefix
      FROM user_opportunity_retention_state
     WHERE user_id = OLD.user_id;
    -- Unconditional: the raw rows behind this prefix no longer exist, so
    -- deleting the session cannot be made safe by turning the policy off.
    IF prefix IS NOT NULL AND OLD.started_at <= prefix THEN
        RAISE EXCEPTION
            'session % is at or below the permanent SRS fold prefix', OLD.id
            USING ERRCODE = 'raise_exception';
    END IF;

    SELECT * INTO policy FROM opportunity_retention_policy WHERE id = 1;
    -- clock_timestamp(), not now(): a transaction that started before the
    -- deadline and blocked across it must be judged on when it actually got
    -- here, not on when it began.
    -- M alone, never M + G. G is the compactor's drain gap on top of the freeze
    -- boundary; adding it here would keep rows writable right up to the instant
    -- they become foldable and hand the compactor a live writer.
    IF FOUND AND policy.freeze_enabled
       AND OLD.started_at <= clock_timestamp()
             - make_interval(secs => policy.mutation_window_days * 86400) THEN
        RAISE EXCEPTION
            'session % is past the SRS evidence mutation boundary', OLD.id
            USING ERRCODE = 'raise_exception';
    END IF;

    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
"""


def render(exemption: str) -> str:
    return _SESSION_GUARD.format(
        PURGE_MODE=PURGE_MODE, PURGE_USER=PURGE_USER, IMPORT_EXEMPTION=exemption
    )


def _install(exemption: str) -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(render(exemption))


def upgrade() -> None:
    _install(IMPORT_EXEMPTION)


def downgrade() -> None:
    _install("")
