"""Index the foreign keys that removing imported games has to check (g-remove-imports).

For every deleted target or session PostgreSQL looks for rows that still reference it.
Without an index each of these lookups reads the whole table: 300 targets against 150,000
moves took 9.6 s, with the index 5 ms, and the removal's statement timeout is 10 s.

Not CONCURRENTLY: such a build waits for every older transaction, and a second upgrade that
waits for the migration guard is one. Neither would go on until the guard's timeout of 15
minutes. A plain build blocks writes to its table instead, for 1.7 s with a million moves.
Each has its own transaction, so that no writer meets locks on two tables. If a later one
fails, the migration runs again from its start and keeps the indexes that exist.

Revision ID: 20261228_03
Revises: 20261228_02
"""

import sqlalchemy as sa
from alembic import op

revision = "20261228_03"
down_revision = "20261228_02"
branch_labels = None
depends_on = None

TARGETED = sa.text("target_blunder_id IS NOT NULL")
INDEXES = (
    ("idx_session_moves_target", "session_moves", "target_blunder_id", TARGETED),
    ("idx_blunders_source_session", "blunders", "source_session_id", None),
    ("idx_blunder_reviews_session", "blunder_reviews", "session_id", None),
)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        for name, table, column, where in INDEXES:
            op.create_index(name, table, [column], sqlite_where=where)
        return
    with op.get_context().autocommit_block():
        for name, table, column, where in INDEXES:
            op.create_index(
                name, table, [column], postgresql_where=where, if_not_exists=True
            )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        for name, table, _column, _where in INDEXES:
            op.drop_index(name, table_name=table)
        return
    with op.get_context().autocommit_block():
        for name, table, _column, _where in INDEXES:
            op.drop_index(name, table_name=table, if_exists=True)
