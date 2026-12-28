"""Migration 20261228_01: drill_assignments (g-acsr)."""
from pathlib import Path
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.models import DrillAssignment
from pg_gate_plugin import pg_gate

PREVIOUS = "20261227_02"
REVISION = "20261228_01"
TABLE = "drill_assignments"

GOOD = {
    "kind": "'next'", "draw": "'weighted'", "fallback_reason": "NULL", "focus_fen": "NULL",
    "focus_line": "NULL", "parent_fen": "'p'", "reply_uci": "'e7e5'", "position_fen": "'t'",
}
NO_EDGE = {"parent_fen": "NULL", "reply_uci": "NULL", "position_fen": "NULL"}
ACCEPTED = [
    {},
    {"draw": "'fallback'", "fallback_reason": "'no_known_move'", **NO_EDGE},
    {"kind": "'retry'", "draw": "NULL", "focus_fen": "'f'", "focus_line": "'e2e4'"},
    {"kind": "'retry'", "draw": "NULL", "fallback_reason": "'no_known_move'", **NO_EDGE},
]
REFUSED = [
    {"kind": "'other'", "draw": "NULL"},
    {"draw": "NULL"},
    {"kind": "'retry'"},
    {"draw": "'fallback'"},
    {"fallback_reason": "'no_known_move'"},
    {"draw": "'fallback'", "fallback_reason": "'because'", **NO_EDGE},
    {"draw": "'fallback'", "fallback_reason": "'no_known_move'"},
    {"kind": "'retry'", "draw": "NULL", "fallback_reason": "'no_known_move'"},
    {"kind": "'explicit'", "draw": "NULL", "fallback_reason": "'no_known_move'", **NO_EDGE},
    {"focus_fen": "'f'"},
    {"position_fen": "NULL"},
    {"reply_uci": "NULL"},
]


def _insert(changes):
    values = {**GOOD, **changes}
    return text(
        f"INSERT INTO {TABLE} (session_id, user_id, player_color, anchor_fen, "
        f"anchor_route_mode, scheduler_version, created_at, {', '.join(values)}) "
        f"VALUES (:sid, 8420, 'white', 'a', 'auto', 1, CURRENT_TIMESTAMP, {', '.join(values.values())})"
    )


def _config():
    backend = Path(__file__).resolve().parent
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    return cfg


def _check_constraints(engine, sid):
    for changes in ACCEPTED:
        with engine.begin() as conn:
            conn.execute(_insert(changes), {"sid": sid})
            conn.execute(text(f"DELETE FROM {TABLE}"))
    for changes in REFUSED:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(_insert(changes), {"sid": sid})


def test_sqlite_upgrade_and_downgrade(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'assignments.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE game_sessions (id TEXT PRIMARY KEY)"))
        conn.execute(text("INSERT INTO game_sessions VALUES ('old')"))
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = _config()
    command.stamp(cfg, PREVIOUS)
    for _ in range(2):
        command.upgrade(cfg, REVISION)
        _check_constraints(engine, "old")
        command.downgrade(cfg, PREVIOUS)
        assert TABLE not in inspect(engine).get_table_names()
    engine.dispose()


def test_application_schema_has_the_same_rules(db_session, create_game_session):
    sid = uuid.UUID(create_game_session(user_id=8420)).hex
    for changes in ACCEPTED:
        db_session.execute(_insert(changes), {"sid": sid})
        db_session.rollback()
    for changes in REFUSED:
        with pytest.raises(IntegrityError):
            db_session.execute(_insert(changes), {"sid": sid})
        db_session.rollback()


@pg_gate
def test_pg_drill_assignments_migration(pg_migration_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg_migration_db)
    cfg = _config()
    command.upgrade(cfg, REVISION)
    engine = create_engine(pg_migration_db)
    with engine.begin() as conn:
        sid = conn.execute(text(
            "INSERT INTO game_sessions (id, user_id, started_at, status, engine_elo, session_mode, "
            "drill_state, is_rated) VALUES (gen_random_uuid(), 8420, now(), 'active', 1500, "
            "'drill', 'active', false) RETURNING id"
        )).scalar_one()
    _check_constraints(engine, sid)

    # The migrated table is what the ORM describes.
    inspector = inspect(engine)
    model = DrillAssignment.__table__
    assert {c["name"]: c["nullable"] for c in inspector.get_columns(TABLE)} == {
        c.name: c.nullable for c in model.columns
    }
    assert {i["name"] for i in inspector.get_indexes(TABLE)} == {i.name for i in model.indexes}
    assert {c["name"] for c in inspector.get_check_constraints(TABLE)} == {
        c.name for c in model.constraints if isinstance(c, CheckConstraint)
    }
    with engine.begin() as conn:
        conn.execute(_insert({}), {"sid": sid})
        conn.execute(text("DELETE FROM game_sessions WHERE id=:id"), {"id": sid})
        assert conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one() == 0
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, REVISION)
    engine.dispose()
