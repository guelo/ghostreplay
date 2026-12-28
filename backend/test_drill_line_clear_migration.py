"""Migration and application-schema constraints for the drill finish (g-drill-line-clear)."""
from pathlib import Path
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.models import DrillVariationClear, GameSession
from pg_gate_plugin import pg_gate

PREVIOUS = "20261223_01"
REVISION = "20261227_01"
TABLE = "drill_variation_clears"
COLUMNS = {"drill_cleared_at", "drill_accepted_ply", "drill_miss_loss_cp", "drill_replay_line"}
CHECKS = {
    "ck_game_sessions_drill_cleared_requires_root",
    "ck_game_sessions_accepted_ply_requires_drill",
    "ck_game_sessions_drill_miss_loss_cp",
    "ck_game_sessions_replay_line_requires_drill",
}
BAD_ON_NORMAL = [
    "drill_cleared_at=CURRENT_TIMESTAMP",
    "drill_accepted_ply=7",
    "drill_miss_loss_cp=40",
    "drill_replay_line='e2e4 e7e5'",
]
BAD_ON_DRILL = ["drill_cleared_at=CURRENT_TIMESTAMP", "drill_miss_loss_cp=-1"]


def _config():
    backend = Path(__file__).resolve().parent
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    return cfg


def test_sqlite_upgrade_and_downgrade_keep_existing_rows(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'line-clear.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE game_sessions (id TEXT PRIMARY KEY, session_mode TEXT NOT NULL, "
            "drill_root_reached_ply INTEGER, "
            "drill_state TEXT CHECK (drill_state IS NULL OR drill_state IN ('active','failed')))"
        ))
        conn.execute(text("INSERT INTO game_sessions VALUES ('old', 'drill', 5, 'active')"))
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = _config()
    command.stamp(cfg, PREVIOUS)
    for _ in range(2):
        command.upgrade(cfg, REVISION)
        columns = {c["name"] for c in inspect(engine).get_columns("game_sessions")}
        assert COLUMNS <= columns
        assert TABLE in inspect(engine).get_table_names()
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text("UPDATE game_sessions SET drill_state='invalid'"))
        command.downgrade(cfg, PREVIOUS)
        columns = {c["name"] for c in inspect(engine).get_columns("game_sessions")}
        assert not COLUMNS & columns
        assert TABLE not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT * FROM game_sessions")).one() == ("old", "drill", 5, "active")
    engine.dispose()


@pytest.mark.parametrize("assignment", BAD_ON_NORMAL)
def test_application_schema_keeps_finish_fields_drill_only(
    db_session, create_game_session, assignment
):
    sid = create_game_session(user_id=8420)
    names = {
        c.name for c in GameSession.__table__.constraints if isinstance(c, CheckConstraint)
    }
    assert CHECKS <= names
    with pytest.raises(IntegrityError):
        db_session.execute(
            text(f"UPDATE game_sessions SET {assignment} WHERE id=:id"), {"id": uuid.UUID(sid).hex}
        )
    db_session.rollback()


@pg_gate
def test_pg_line_clear_migration_constraints(pg_migration_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg_migration_db)
    cfg = _config()
    command.upgrade(cfg, PREVIOUS)
    engine = create_engine(pg_migration_db)
    insert = (
        "INSERT INTO game_sessions (id, user_id, started_at, status, engine_elo, session_mode, "
        "drill_state, is_rated, drill_root_reached_ply) VALUES "
        "(gen_random_uuid(), 8420, now(), 'active', 1500, :mode, :state, :rated, :root) RETURNING id"
    )
    with engine.begin() as conn:
        drill = conn.execute(text(insert), {"mode": "drill", "state": "active", "rated": False, "root": None}).scalar_one()
        normal = conn.execute(text(insert), {"mode": "normal", "state": None, "rated": True, "root": None}).scalar_one()
    command.upgrade(cfg, REVISION)
    with engine.connect() as conn:
        checks = dict(conn.execute(
            text("SELECT conname, convalidated FROM pg_constraint WHERE conname = ANY(:names)"),
            {"names": list(CHECKS)},
        ).all())
    assert checks == {name: True for name in CHECKS}
    for sid, assignments in ((normal, BAD_ON_NORMAL), (drill, BAD_ON_DRILL)):
        for assignment in assignments:
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text(f"UPDATE game_sessions SET {assignment} WHERE id=:id"), {"id": sid})

    # The migrated table is what the ORM describes.
    inspector = inspect(engine)
    model = DrillVariationClear.__table__
    assert {c["name"]: c["nullable"] for c in inspector.get_columns(TABLE)} == {
        c.name: c.nullable for c in model.columns
    }
    assert {i["name"] for i in inspector.get_indexes(TABLE)} >= {i.name for i in model.indexes}
    row = text(
        f"INSERT INTO {TABLE} (session_id, user_id, player_color, position_fen, cleared_ply, cleared_at) "
        "VALUES (:sid, 8420, 'white', 'fen', 11, NULL)"
    )
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE game_sessions SET drill_root_reached_ply=5, drill_cleared_at=now(), "
            "drill_accepted_ply=11, drill_miss_loss_cp=0 WHERE id=:id"), {"id": drill})
        conn.execute(row, {"sid": drill})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(row, {"sid": drill})
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM game_sessions WHERE id=:id"), {"id": drill})
        assert conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one() == 0
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, REVISION)
    engine.dispose()
