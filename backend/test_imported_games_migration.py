"""Migration 20261227_02: session source, nullable engine_elo, imported_games (g-import-schema)."""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from app.models import GameSession, ImportedGame
from pg_gate_plugin import pg_gate

PREVIOUS = "20261227_01"
REVISION = "20261227_02"
CHECKS = {
    "ck_game_sessions_source",
    "ck_game_sessions_played_requires_engine_elo",
    "ck_game_sessions_import_is_ended_normal",
}
HISTORY_INDEX = "idx_game_sessions_user_history"
PLAYED = "11111111-1111-1111-1111-111111111111"
IMPORT = "22222222-2222-2222-2222-222222222222"

INSERT_OLD = text(
    "INSERT INTO game_sessions (id, user_id, started_at, status, engine_elo) "
    "VALUES (:id, 8420, CURRENT_TIMESTAMP, 'active', 1500)"
)
INSERT_IMPORT = text(
    "INSERT INTO game_sessions (id, user_id, started_at, ended_at, status, source, is_rated) "
    "VALUES (:id, 8420, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'ended', 'lichess', :rated)"
)
INSERT_DETAILS = text(
    "INSERT INTO imported_games (session_id, user_id, source, external_id, source_username, "
    "opponent_name, speed, termination) "
    "VALUES (:id, 8420, 'lichess', 'abcd1234', 'me', 'them', 'blitz', 'mate')"
)
BAD_ON_PLAYED = ["engine_elo=NULL", "source='chesscom'", "source='lichess'"]
BAD_ON_IMPORT = ["source='ghostreplay'", "status='active'", "ended_at=NULL"]


def _config():
    backend = Path(__file__).resolve().parent
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    return cfg


def _check_names(engine):
    return {c["name"] for c in inspect(engine).get_check_constraints("game_sessions")}


def _columns(engine, table):
    return {c["name"]: c["nullable"] for c in inspect(engine).get_columns(table)}


def _exercise(url, monkeypatch):
    """Upgrade with a row present, check every rule, refuse then allow the downgrade."""
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = _config()
    command.upgrade(cfg, PREVIOUS)
    engine = create_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", lambda c, _r: c.execute("PRAGMA foreign_keys=ON"))
    old_checks = _check_names(engine)
    old_columns = _columns(engine, "game_sessions")
    with engine.begin() as conn:
        conn.execute(INSERT_OLD, {"id": PLAYED})

    command.upgrade(cfg, REVISION)
    # No check of the old table was lost, which a SQLite rebuild could do.
    assert _check_names(engine) == old_checks | CHECKS
    assert _columns(engine, "game_sessions") == old_columns | {"source": False, "engine_elo": True}
    assert _columns(engine, "imported_games") == {
        c.name: c.nullable for c in ImportedGame.__table__.columns
    }
    with engine.begin() as conn:
        assert conn.execute(text("SELECT source, engine_elo FROM game_sessions")).one() == (
            "ghostreplay", 1500,
        )
        conn.execute(INSERT_IMPORT, {"id": IMPORT, "rated": True})
        # is_rated is free for an import.
        conn.execute(text("UPDATE game_sessions SET is_rated=false WHERE id=:id"), {"id": IMPORT})
        conn.execute(INSERT_DETAILS, {"id": IMPORT})
    for session_id, assignments in ((PLAYED, BAD_ON_PLAYED), (IMPORT, BAD_ON_IMPORT)):
        for assignment in assignments:
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(f"UPDATE game_sessions SET {assignment} WHERE id=:id"), {"id": session_id}
                )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(INSERT_DETAILS, {"id": PLAYED})  # the same external game again

    with pytest.raises(RuntimeError, match="1 imported session"):
        command.downgrade(cfg, PREVIOUS)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
        assert conn.execute(text("SELECT count(*) FROM imported_games")).scalar_one() == 1
        conn.execute(text("DELETE FROM game_sessions WHERE id=:id"), {"id": IMPORT})
        assert conn.execute(text("SELECT count(*) FROM imported_games")).scalar_one() == 0

    command.downgrade(cfg, PREVIOUS)
    assert _check_names(engine) == old_checks
    assert _columns(engine, "game_sessions") == old_columns
    assert "imported_games" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT engine_elo FROM game_sessions")).scalar_one() == 1500
    command.upgrade(cfg, REVISION)
    return engine


def test_sqlite_migration(tmp_path, monkeypatch):
    engine = _exercise(f"sqlite:///{tmp_path / 'imports.db'}", monkeypatch)
    with engine.connect() as conn:
        plan = conn.execute(text(
            # INDEXED BY: an empty table gives the planner no reason to prefer this index.
            f"EXPLAIN QUERY PLAN SELECT id FROM game_sessions INDEXED BY {HISTORY_INDEX} "
            "WHERE user_id=1 "
            "ORDER BY coalesce(ended_at, started_at) DESC, id DESC"
        )).all()
    assert "TEMP B-TREE" not in str(plan)
    engine.dispose()


def test_model_declares_the_migrated_checks():
    names = {c.name for c in GameSession.__table__.constraints if isinstance(c, CheckConstraint)}
    assert CHECKS <= names


@pg_gate
def test_pg_imported_games_migration(pg_migration_db, monkeypatch):
    engine = _exercise(pg_migration_db, monkeypatch)
    with engine.connect() as conn:
        assert dict(conn.execute(
            text("SELECT conname, convalidated FROM pg_constraint WHERE conname = ANY(:names)"),
            {"names": list(CHECKS)},
        ).all()) == {name: True for name in CHECKS}
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        conn.execute(text("SET LOCAL enable_sort = off"))
        plan = str(conn.execute(text(
            "EXPLAIN SELECT id FROM game_sessions WHERE user_id=1 "
            "ORDER BY coalesce(ended_at, started_at) DESC, id DESC"
        )).all())
    assert HISTORY_INDEX in plan
    assert "Sort" not in plan
    engine.dispose()
