"""Let game_sessions hold games imported from Lichess, and add imported_games.

Release A of the Lichess import (g-import-schema): nothing creates an import yet. Every
existing row gets ``source = 'ghostreplay'`` from the column default.

On PostgreSQL the new column and the dropped NOT NULL rewrite nothing. The CHECKs scan the
table and the index build reads it, all under an ACCESS EXCLUSIVE lock held until the
migration commits. The transaction-local ``lock_timeout`` bounds the wait for that lock,
not the scans.

SQLite rebuilds the table, because it cannot drop a NOT NULL in place. The rebuild keeps
the named CHECKs, and every CHECK of the migrated table is named. The history index is
created afterwards and dropped before the downgrade's rebuild: SQLAlchemy cannot reflect
an index on an expression, so a rebuild would lose it. A later migration that rebuilds
this table on SQLite must do the same.

Downgrade refuses while an imported session exists. The old schema cannot hold one, and
without ``source`` it would read as a played game.

Revision ID: 20261227_02
Revises: 20261227_01
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261227_02"
down_revision = "20261227_01"
branch_labels = None
depends_on = None

TABLE = "imported_games"
HISTORY_INDEX = "idx_game_sessions_user_history"
CHECKS = (
    ("ck_game_sessions_source", "source in ('ghostreplay','lichess')"),
    (
        "ck_game_sessions_played_requires_engine_elo",
        "source <> 'ghostreplay' or engine_elo is not null",
    ),
    (
        "ck_game_sessions_import_is_ended_normal",
        "source = 'ghostreplay' or "
        "(session_mode = 'normal' and status = 'ended' and ended_at is not null)",
    ),
)


def _lock_sessions() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute("LOCK TABLE game_sessions IN ACCESS EXCLUSIVE MODE")


def upgrade() -> None:
    _lock_sessions()
    with op.batch_alter_table("game_sessions") as batch_op:
        batch_op.add_column(
            sa.Column("source", sa.String(16), nullable=False, server_default="ghostreplay")
        )
        batch_op.alter_column("engine_elo", existing_type=sa.Integer(), nullable=True)
        for name, condition in CHECKS:
            batch_op.create_check_constraint(name, condition)
    op.create_index(
        HISTORY_INDEX,
        "game_sessions",
        ["user_id", sa.text("coalesce(ended_at, started_at) DESC"), sa.text("id DESC")],
    )

    op.create_table(
        TABLE,
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True).with_variant(sa.Text(), "sqlite"),
            sa.ForeignKey("game_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False
        ),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(32), nullable=False),
        sa.Column("source_username", sa.String(64), nullable=False),
        sa.Column("opponent_name", sa.String(64), nullable=False),
        sa.Column("opponent_rating", sa.Integer(), nullable=True),
        sa.Column("player_rating", sa.Integer(), nullable=True),
        sa.Column("speed", sa.String(16), nullable=False),
        sa.Column("termination", sa.String(32), nullable=False),
        sa.Column("target_opening_family", sa.Text(), nullable=True),
        sa.Column(
            "imported_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "user_id", "source", "external_id", name="uq_imported_games_user_source_external"
        ),
    )


def downgrade() -> None:
    # Before the check, so that no import can commit between it and the drop.
    _lock_sessions()
    imported = op.get_bind().execute(
        sa.text("SELECT count(*) FROM game_sessions WHERE source <> 'ghostreplay'")
    ).scalar_one()
    if imported:
        raise RuntimeError(
            f"refusing to downgrade: {imported} imported session(s) exist and the previous "
            "schema cannot represent them"
        )
    op.drop_table(TABLE)
    op.drop_index(HISTORY_INDEX, table_name="game_sessions")
    with op.batch_alter_table("game_sessions") as batch_op:
        for name, _condition in CHECKS:
            batch_op.drop_constraint(name, type_="check")
        batch_op.alter_column("engine_elo", existing_type=sa.Integer(), nullable=False)
        batch_op.drop_column("source")
