"""Add the drill finish, its outcome fields and permanent variation clears.

Every ``game_sessions`` column is nullable with no default, so on PostgreSQL adding them
rewrites nothing. Adding the CHECKs does scan the table, once each, under an ACCESS
EXCLUSIVE lock that blocks session reads and writes until the migration commits. Existing
rows hold NULL and satisfy them by construction. A transaction-local ``lock_timeout``
makes the migration abort rather than queue behind live session writers; it bounds the
wait for the lock, not the scan.

SQLite gets the columns without CHECKs: it cannot ALTER-ADD a constraint, and batch mode
silently drops the table's unnamed ones. ``backend/conftest.py`` declares them for the
application's test schema.

No historical rows are written. ``cleared_at`` stays nullable for clears reconstructed
later, whose time is unknown.

Revision ID: 20261227_01
Revises: 20261223_01
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261227_01"
down_revision = "20261223_01"
branch_labels = None
depends_on = None

TABLE = "drill_variation_clears"
COLUMNS = (
    ("drill_cleared_at", sa.DateTime(timezone=True)),
    ("drill_accepted_ply", sa.Integer()),
    ("drill_miss_loss_cp", sa.Integer()),
    ("drill_replay_line", sa.Text()),
)
CHECKS = (
    (
        "ck_game_sessions_drill_cleared_requires_root",
        "drill_cleared_at IS NULL OR (session_mode = 'drill' AND drill_root_reached_ply IS NOT NULL)",
    ),
    (
        "ck_game_sessions_accepted_ply_requires_drill",
        "drill_accepted_ply IS NULL OR session_mode = 'drill'",
    ),
    (
        "ck_game_sessions_drill_miss_loss_cp",
        "drill_miss_loss_cp IS NULL OR (session_mode = 'drill' AND drill_miss_loss_cp >= 0)",
    ),
    (
        "ck_game_sessions_replay_line_requires_drill",
        "drill_replay_line IS NULL OR session_mode = 'drill'",
    ),
)


def upgrade() -> None:
    is_postgresql = op.get_bind().dialect.name == "postgresql"
    if is_postgresql:
        op.execute("SET LOCAL lock_timeout = '5s'")
    for name, column_type in COLUMNS:
        op.add_column("game_sessions", sa.Column(name, column_type, nullable=True))
    if is_postgresql:
        for name, condition in CHECKS:
            op.create_check_constraint(name, "game_sessions", condition)

    big_id = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        TABLE,
        sa.Column("id", big_id, primary_key=True, autoincrement=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True).with_variant(sa.Text(), "sqlite"),
            sa.ForeignKey("game_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", big_id, nullable=False),
        sa.Column("player_color", sa.String(5), nullable=False),
        sa.Column("position_fen", sa.Text(), nullable=False),
        sa.Column("cleared_ply", sa.Integer(), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "player_color IN ('white','black')", name="ck_drill_variation_clears_player_color"
        ),
        sa.CheckConstraint("cleared_ply > 0", name="ck_drill_variation_clears_cleared_ply"),
        sa.UniqueConstraint(
            "session_id", "position_fen", name="uq_drill_variation_clears_session_position"
        ),
    )
    op.create_index(
        "idx_drill_variation_clears_user_position",
        TABLE,
        ["user_id", "player_color", "position_fen"],
    )


def downgrade() -> None:
    is_postgresql = op.get_bind().dialect.name == "postgresql"
    if is_postgresql:
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table(TABLE)
    if is_postgresql:
        for name, _condition in CHECKS:
            op.drop_constraint(name, "game_sessions", type_="check")
    for name, _column_type in reversed(COLUMNS):
        op.drop_column("game_sessions", name)
