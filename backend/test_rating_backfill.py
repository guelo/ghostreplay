import concurrent.futures
from datetime import datetime, timedelta, timezone
import uuid

from sqlalchemy import text

from app.models import GameSession, RatingHistory, User
from app.rating import DEFAULT_RATING, compute_new_rating
from app.rating_chain import pending_imports_query, rate_pending_imports, replay
from app.row_locks import for_no_key_update
from conftest import TestingSessionLocal, pg_required
import scripts.backfill_glicko_ratings as backfill
from scripts.backfill_glicko_ratings import backfill_glicko_ratings, dry_run
from sql_capture import capture_statements
from test_rating_chain import (
    USER_ID,
    add_import,
    add_played,
    add_row,
    assert_is_replay,
    day,
    play_rated,
    session_ids,
    snapshot,
)
from test_rating_serialize import _await_waiter


def _end_session(db_session, session_id: str, *, result: str, ended_at: datetime | None) -> None:
    session = db_session.get(GameSession, uuid.UUID(session_id))
    session.status = "ended"
    session.result = result
    session.ended_at = ended_at
    session.is_rated = True
    db_session.commit()


def test_backfill_preserves_existing_elo_and_recomputes_glicko(create_game_session, db_session):
    now = datetime.now(timezone.utc)
    session_id = create_game_session(user_id=123)
    _end_session(db_session, session_id, result="checkmate_win", ended_at=now)
    row = RatingHistory(
        user_id=123,
        game_session_id=uuid.UUID(session_id),
        rating=1321,
        is_provisional=False,
        games_played=27,
        chesscom_rating=900,
        chesscom_rd=350,
        recorded_at=now,
    )
    db_session.add(row)
    db_session.commit()

    created, updated = backfill_glicko_ratings(db_session)
    db_session.refresh(row)
    first_chesscom = row.chesscom_rating

    assert (created, updated) == (0, 1)
    assert row.rating == 1321
    assert row.games_played == 27
    assert row.is_provisional is False
    assert row.chesscom_rating != 900
    assert row.chesscom_rd is not None
    assert row.lichess_rating is not None

    created_again, updated_again = backfill_glicko_ratings(db_session)
    db_session.refresh(row)

    assert (created_again, updated_again) == (0, 1)
    assert row.chesscom_rating == first_chesscom


def test_backfill_can_recompute_reset_existing_elo_sequence(create_game_session, db_session):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = create_game_session(user_id=123)
    second = create_game_session(user_id=123)
    second_session = db_session.get(GameSession, uuid.UUID(second))
    second_session.engine_elo = 800
    db_session.commit()
    _end_session(db_session, first, result="resign", ended_at=base)
    _end_session(db_session, second, result="checkmate_win", ended_at=base + timedelta(days=1))

    first_elo, first_provisional = compute_new_rating(DEFAULT_RATING, 1500, "resign", 0)
    reset_elo, _ = compute_new_rating(DEFAULT_RATING, 800, "checkmate_win", 0)
    second_elo, second_provisional = compute_new_rating(first_elo, 800, "checkmate_win", 1)

    db_session.add_all(
        [
            RatingHistory(
                user_id=123,
                game_session_id=uuid.UUID(first),
                rating=first_elo,
                is_provisional=first_provisional,
                games_played=1,
                recorded_at=base,
            ),
            RatingHistory(
                user_id=123,
                game_session_id=uuid.UUID(second),
                rating=reset_elo,
                is_provisional=True,
                games_played=1,
                recorded_at=base + timedelta(days=1),
            ),
        ]
    )
    db_session.commit()

    created, updated = backfill_glicko_ratings(db_session, recompute_elo=True)

    rows = {
        str(row.game_session_id): row
        for row in db_session.query(RatingHistory).order_by(RatingHistory.recorded_at).all()
    }
    assert (created, updated) == (0, 2)
    assert rows[first].rating == first_elo
    assert rows[first].games_played == 1
    assert rows[second].rating == second_elo
    assert rows[second].rating != reset_elo
    assert rows[second].games_played == 2
    assert rows[second].is_provisional is second_provisional
    assert rows[second].lichess_rating is not None


def test_backfill_creates_missing_rating_history_rows(create_game_session, db_session):
    now = datetime.now(timezone.utc)
    session_id = create_game_session(user_id=123)
    _end_session(
        db_session,
        session_id,
        result="draw",
        ended_at=now + timedelta(minutes=1),
    )

    created, updated = backfill_glicko_ratings(db_session)

    row = db_session.query(RatingHistory).filter(RatingHistory.game_session_id == uuid.UUID(session_id)).one()
    assert (created, updated) == (1, 0)
    assert row.rating is not None
    assert row.games_played == 1
    assert row.chesscom_rating is not None
    assert row.lichess_volatility is not None


def test_backfill_orders_null_ended_at_by_started_at(create_game_session, db_session):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = create_game_session(user_id=123)
    middle_null_ended = create_game_session(user_id=123)
    last = create_game_session(user_id=123)

    first_session = db_session.get(GameSession, uuid.UUID(first))
    middle_session = db_session.get(GameSession, uuid.UUID(middle_null_ended))
    last_session = db_session.get(GameSession, uuid.UUID(last))
    first_session.started_at = base
    middle_session.started_at = base + timedelta(days=1)
    last_session.started_at = base + timedelta(days=2)
    db_session.commit()

    _end_session(db_session, first, result="checkmate_win", ended_at=base)
    _end_session(db_session, middle_null_ended, result="checkmate_loss", ended_at=None)
    _end_session(db_session, last, result="draw", ended_at=base + timedelta(days=2))

    backfill_glicko_ratings(db_session)

    rows = {
        str(row.game_session_id): row
        for row in db_session.query(RatingHistory).all()
    }
    assert rows[first].games_played == 1
    assert rows[middle_null_ended].games_played == 2
    assert rows[last].games_played == 3


def _make_drill(db_session, session_id, *, drill_state, is_rated, result, ended_at):
    session = db_session.get(GameSession, uuid.UUID(session_id))
    session.session_mode = "drill"
    session.drill_state = drill_state
    session.status = "ended"
    session.result = result
    session.ended_at = ended_at
    session.is_rated = is_rated
    if drill_state == "converted":
        session.normal_started_at = session.started_at
        session.converted_at = session.started_at
        session.rated_start_ply = 0
    db_session.commit()


def test_backfill_ignores_uncontinued_drills_and_includes_converted(
    create_game_session, db_session
):
    # Amended drill policy (2026-06-01): an uncontinued drill stays unrated and must
    # never receive a RatingHistory row, while a converted drill is one full normal
    # game and is backfilled like any rated session.
    now = datetime.now(timezone.utc)
    converted = create_game_session(user_id=123)
    uncontinued = create_game_session(user_id=123)
    _make_drill(
        db_session, converted,
        drill_state="converted", is_rated=True, result="checkmate_win", ended_at=now,
    )
    _make_drill(
        db_session, uncontinued,
        drill_state="active", is_rated=False, result="checkmate_loss",
        ended_at=now + timedelta(minutes=1),
    )

    backfill_glicko_ratings(db_session)

    rows = {
        str(row.game_session_id): row
        for row in db_session.query(RatingHistory).all()
    }
    assert converted in rows
    assert uncontinued not in rows


def test_preserve_mode_leaves_a_pending_import_to_the_next_rated_end(
    client, auth_headers, create_game_session, db_session
):
    first = play_rated(db_session, day(1), 1400)
    second = play_rated(db_session, day(3), 1600, "resign")
    imported = add_import(db_session, day(2), 1900, "win")
    before = snapshot(db_session)

    assert backfill_glicko_ratings(db_session) == (0, 2)
    assert snapshot(db_session) == before
    assert pending_imports_query(db_session, USER_ID).count() == 1

    ending = create_game_session()
    response = client.post(
        "/api/game/end",
        json={"session_id": ending, "result": "draw", "pgn": "1. e4 e5"},
        headers=auth_headers(user_id=USER_ID),
    )
    assert response.status_code == 200
    assert_is_replay(
        db_session,
        [first, imported, second, db_session.get(GameSession, uuid.UUID(ending))],
        [(1400, "checkmate_win"), (1900, "win"), (1600, "resign"), (1500, "draw")],
    )

    # An import with a row is treated like any other row.
    rated = snapshot(db_session)
    assert backfill_glicko_ratings(db_session) == (0, 4)
    assert snapshot(db_session) == rated


def test_recompute_adds_missing_games_and_pending_imports(db_session):
    first = play_rated(db_session, day(1), 1400)
    missing = add_played(db_session, day(2), 1600, "resign")
    # At the date of a rated game: it comes after that game.
    tied = add_played(db_session, day(1), 1700, "draw", session_id=uuid.UUID(int=1))
    imported = add_import(db_session, day(0), 1900, "win")
    last = play_rated(db_session, day(4), 1300)

    with TestingSessionLocal() as db:
        db.autoflush = False  # As in app.db.SessionLocal.
        assert backfill_glicko_ratings(db, recompute_elo=True) == (3, 2)
    assert_is_replay(
        db_session,
        [imported, first, tied, missing, last],
        [(1900, "win"), (1400, "checkmate_win"), (1700, "draw"), (1600, "resign"),
         (1300, "checkmate_win")],
    )
    rows = snapshot(db_session)
    assert backfill_glicko_ratings(db_session, recompute_elo=True) == (0, 5)
    assert snapshot(db_session) == rows


def test_each_user_is_locked_first_and_committed_alone(db_session):
    users = (201, 202)
    for user_id in users:
        play_rated(db_session, day(1), user_id=user_id)
        add_played(db_session, day(2), user_id=user_id)
    for recompute_elo in (True, False):
        with capture_statements() as log:
            backfill_glicko_ratings(db_session, recompute_elo=recompute_elo)
        # Without the listing of the users, which comes before the first lock.
        events = log.events[1:]
        commits = [i for i, (kind, _sql) in enumerate(events) if kind == "commit"]
        assert len(commits) == len(users) and commits[-1] == len(events) - 1
        for start in (0, commits[0] + 1):
            assert "from users" in events[start][1]
            assert "rating_history" in events[start + 1][1]


def test_dry_run_reports_both_cases_and_writes_nothing(db_session):
    # 301: a reset in the numbering, so the current Elo is wrong too.
    games = [(1500, "checkmate_win"), (1500, "checkmate_win")]
    states = replay(games)
    reset = [add_played(db_session, day(i), *g, user_id=301) for i, g in enumerate(games)]
    add_row(db_session, reset[0], states[0])
    add_row(db_session, reset[1], states[0])
    # 302: only an older row differs.
    games = [(1500, "checkmate_win"), (1500, "resign"), (1500, "draw")]
    states = replay(games)
    older = [add_played(db_session, day(i), *g, user_id=302) for i, g in enumerate(games)]
    add_row(db_session, older[0], states[0])
    add_row(db_session, older[1], states[1], rating=states[1].rating + 5)
    add_row(db_session, older[2], states[2])
    # 303 and 304: correct as stored, with a game that is not rated yet.
    play_rated(db_session, day(1), user_id=303)
    add_played(db_session, day(0), user_id=303)
    play_rated(db_session, day(1), user_id=304)
    add_import(db_session, day(0), user_id=304)
    # 305: values from before the limits.
    odd = add_played(db_session, day(1), 1_000_000, user_id=305)
    add_row(db_session, odd, replay([(4000, "checkmate_win")])[0], lichess_volatility=1514.0)

    users = range(301, 306)
    before = {user_id: snapshot(db_session, user_id) for user_id in users}
    with capture_statements() as log:
        report = dry_run(db_session)
    assert all(kind == "sql" and sql.lstrip().startswith("select") for kind, sql in log.events)
    assert {user_id: snapshot(db_session, user_id) for user_id in users} == before

    assert report.users == 5
    stored, added = report.existing_rows, report.with_unrated_games
    assert (stored.current_elo, stored.any_row) == (1, 2)
    assert (added.current_elo, added.any_row) == (3, 4)
    assert (report.missing_played_games, report.missing_played_users) == (1, 1)
    assert (report.pending_imports, report.pending_import_users) == (1, 1)
    assert (report.glicko_outside_limits, report.engine_elo_outside_limits) == (1, 1)

    backfill_glicko_ratings(db_session, recompute_elo=True)
    heads = {user_id: (before[user_id][-1], snapshot(db_session, user_id)) for user_id in users}
    # User 301 has two rows with number 1; the later one is the head.
    heads[301] = (max(before[301], key=lambda row: row[2]), heads[301][1])
    changes = [abs(rows[-1][3] - head[3]) for head, rows in heads.values()]
    assert added.current_elo == sum(change > 0 for change in changes)
    assert added.largest_elo_change == max(changes)
    after = dry_run(db_session)
    assert after.existing_rows == after.with_unrated_games == backfill.ChainChanges()


def test_dry_run_command_writes_nothing(db_session, monkeypatch, capsys):
    add_played(db_session, day(1))
    monkeypatch.setattr(backfill, "SessionLocal", TestingSessionLocal)
    assert backfill.main(["--dry-run", "--recompute-elo"]) == 0
    assert "Rated played games without a row: 1 (users: 1)" in capsys.readouterr().out
    assert session_ids(db_session) == []


@pg_required
def test_pg_script_waits_for_a_rebuild_in_progress(pg_session_factory):
    user_id = 4949
    with pg_session_factory() as db:
        played_id = play_rated(db, day(10), 1400, user_id=user_id).id
        imported_id = add_import(db, day(5), 1900, "win", user_id=user_id).id

    def script():
        with pg_session_factory() as db:
            return backfill_glicko_ratings(db)

    with pg_session_factory() as db, concurrent.futures.ThreadPoolExecutor(1) as pool:
        for_no_key_update(db.query(User.id).filter(User.id == user_id)).one()
        assert rate_pending_imports(db, user_id) is True
        future = pool.submit(script)
        waited = _await_waiter(db, db.execute(text("SELECT pg_backend_pid()")).scalar())
        db.commit()
        assert future.result(timeout=30) == (0, 2)
    assert waited
    with pg_session_factory() as db:
        assert_is_replay(
            db,
            [db.get(GameSession, i) for i in (imported_id, played_id)],
            [(1900, "win"), (1400, "checkmate_win")],
            user_id,
        )
