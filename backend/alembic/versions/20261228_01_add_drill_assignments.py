"""Add drill_assignments: what each scheduled drill was assigned to practise.

Additive. Creating the foreign key takes a SHARE ROW EXCLUSIVE lock on ``game_sessions``,
which blocks session writes until the migration commits; the new table is empty, so
nothing is scanned. A transaction-local ``lock_timeout`` makes the migration abort rather
than queue behind live session writers.

No historical rows are written: earlier drills had no assignment.

Revision ID: 20261228_01
Revises: 20261227_02
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261228_01"
down_revision = "20261227_02"
branch_labels = None
depends_on = None

TABLE = "drill_assignments"


def _bound_lock_wait() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    _bound_lock_wait()
    big_id = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        TABLE,
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True).with_variant(sa.Text(), "sqlite"),
            sa.ForeignKey("game_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", big_id, nullable=False),
        sa.Column("player_color", sa.String(5), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("draw", sa.String(10), nullable=True),
        sa.Column("fallback_reason", sa.String(20), nullable=True),
        sa.Column("anchor_fen", sa.Text(), nullable=False),
        sa.Column("anchor_line", sa.Text(), nullable=True),
        sa.Column("anchor_route_mode", sa.String(12), nullable=False),
        sa.Column("focus_fen", sa.Text(), nullable=True),
        sa.Column("focus_line", sa.Text(), nullable=True),
        sa.Column("parent_fen", sa.Text(), nullable=True),
        sa.Column("reply_uci", sa.String(5), nullable=True),
        sa.Column("position_fen", sa.Text(), nullable=True),
        sa.Column("candidate_count", sa.Integer(), nullable=True),
        sa.Column("scheduler_version", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "player_color in ('white','black')", name="ck_drill_assignments_player_color"
        ),
        sa.CheckConstraint(
            "kind in ('next','retry','explicit')", name="ck_drill_assignments_kind"
        ),
        sa.CheckConstraint(
            "(kind = 'next' and draw is not null and draw in ('weighted','review','fallback')) "
            "or (kind <> 'next' and draw is null)",
            name="ck_drill_assignments_draw",
        ),
        sa.CheckConstraint(
            "(fallback_reason is null and (draw is null or draw <> 'fallback')) "
            "or (fallback_reason is not null and fallback_reason in "
            "('no_book_replies','no_known_move','anchor_off_book','no_valid_route') "
            "and position_fen is null "
            "and (kind = 'retry' or (draw is not null and draw = 'fallback')))",
            name="ck_drill_assignments_fallback_reason",
        ),
        sa.CheckConstraint(
            "anchor_route_mode in ('auto','prefer_line')",
            name="ck_drill_assignments_anchor_route_mode",
        ),
        sa.CheckConstraint(
            "(focus_fen is null) = (focus_line is null)", name="ck_drill_assignments_focus"
        ),
        sa.CheckConstraint(
            "(parent_fen is null) = (reply_uci is null) "
            "and (parent_fen is null) = (position_fen is null)",
            name="ck_drill_assignments_edge",
        ),
    )
    op.create_index(
        "idx_drill_assignments_anchor",
        TABLE,
        ["user_id", "player_color", "anchor_fen", "created_at"],
    )


def downgrade() -> None:
    _bound_lock_wait()
    op.drop_table(TABLE)
