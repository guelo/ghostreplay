"""Replaying a player's rated games in date order (g-import-rating).

These tests insert imported sessions directly. The importer: test_lichess_import_api.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
import uuid

import pytest

from app.glicko import GlickoState, limit_state
from app.models import GameSession, ImportedGame, RatingHistory, User
from app.rating import DEFAULT_RATING
from app.rating_chain import load_chain, rate_pending_imports, rebuild_rating_chain, replay
from app.rating_scores import RatingState, compute_rating_tracks, latest_rating_order
from app.srs_math import as_utc

USER_ID = 123
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
STATE_COLUMNS = tuple(RatingState.__dataclass_fields__)


def day(number: float) -> datetime:
    return START + timedelta(days=number)


def ensure_user(db, user_id: int) -> None:
    if db.get(User, user_id) is None:
        db.add(User(id=user_id, username=None, is_anonymous=True))
        db.flush()


def add_played(
    db, date, opponent=1500, result="checkmate_win", *, user_id=USER_ID, session_id=None
) -> GameSession:
    """A rated game that ended without a rating row."""
    ensure_user(db, user_id)
    session = GameSession(
        id=session_id or uuid.uuid4(), user_id=user_id, source="ghostreplay",
        engine_elo=opponent, started_at=date - timedelta(minutes=10), ended_at=date,
        status="ended", result=result, is_rated=True, player_color="white",
    )
    db.add(session)
    db.commit()
    return session


def add_import(
    db, date, opponent: int | None = 1500, result="win", *, user_id=USER_ID, session_id=None
) -> GameSession:
    ensure_user(db, user_id)
    session = GameSession(
        id=session_id or uuid.uuid4(), user_id=user_id, source="lichess", engine_elo=None,
        started_at=date - timedelta(minutes=10), ended_at=date, status="ended",
        result=result, is_rated=opponent is not None, player_color="white",
    )
    db.add(session)
    db.flush()
    db.add(ImportedGame(
        session_id=session.id, user_id=user_id, source="lichess",
        external_id=uuid.uuid4().hex[:8], source_username="player", opponent_name="opponent",
        opponent_rating=opponent, speed="blitz", termination="mate",
    ))
    db.commit()
    return session


def add_row(db, session, state: RatingState, *, recorded_at=None, **changes) -> RatingHistory:
    values = {name: getattr(state, name) for name in STATE_COLUMNS} | changes
    row = RatingHistory(
        user_id=session.user_id, game_session_id=session.id,
        recorded_at=recorded_at or session.ended_at, **values,
    )
    db.add(row)
    db.commit()
    return row


def play_rated(db, date, opponent=1500, result="checkmate_win", *, user_id=USER_ID):
    """A played game rated from the stored head, as /api/game/end does it."""
    session = add_played(db, date, opponent, result, user_id=user_id)
    latest = (
        db.query(RatingHistory)
        .filter_by(user_id=user_id)
        .order_by(*latest_rating_order())
        .first()
    )
    rating, provisional, chesscom, lichess = compute_rating_tracks(latest, opponent, result)
    add_row(db, session, RatingState(
        rating, provisional, latest.games_played + 1 if latest else 1,
        chesscom.rating, chesscom.rd, lichess.rating, lichess.rd, lichess.volatility,
    ))
    return session


def snapshot(db, user_id=USER_ID) -> list[tuple]:
    """Every column of the user's rows, in chain order."""
    db.expire_all()
    rows = db.query(RatingHistory).filter_by(user_id=user_id).order_by(RatingHistory.games_played)
    return [
        (row.id, row.game_session_id, as_utc(row.recorded_at),
         *(getattr(row, name) for name in STATE_COLUMNS))
        for row in rows
    ]


def session_ids(db, user_id=USER_ID) -> list[uuid.UUID]:
    return [row[1] for row in snapshot(db, user_id)]


def assert_is_replay(db, sessions, games, user_id=USER_ID) -> None:
    """The stored chain is exactly ``sessions`` in this order, rated as ``games``."""
    rows = snapshot(db, user_id)
    assert [row[1] for row in rows] == [session.id for session in sessions]
    expected = replay(games)
    assert [row[3:] for row in rows] == [
        tuple(getattr(state, name) for name in STATE_COLUMNS) for state in expected
    ]
    assert [state.games_played for state in expected] == list(range(1, len(rows) + 1))


def test_imports_before_between_and_after_played_games(db_session):
    first = play_rated(db_session, day(10), 1400)
    second = play_rated(db_session, day(20), 1600, "resign")
    before = add_import(db_session, day(1), 1700, "loss")
    between = add_import(db_session, day(15), 1300, "draw")
    after = add_import(db_session, day(30), 1800, "win")

    assert rate_pending_imports(db_session, USER_ID) is True
    db_session.commit()

    assert_is_replay(
        db_session,
        [before, first, between, second, after],
        [(1700, "loss"), (1400, "checkmate_win"), (1300, "draw"), (1600, "resign"), (1800, "win")],
    )
    head = db_session.query(RatingHistory).order_by(*latest_rating_order()).first()
    assert head.game_session_id == after.id
    assert as_utc(head.recorded_at) == day(30)
    assert rate_pending_imports(db_session, USER_ID) is False


def test_rebuild_leaves_a_continuous_chain_unchanged(db_session):
    results = ("checkmate_win", "resign", "draw", "checkmate_loss")
    for index in range(25):
        play_rated(db_session, day(index), 1000 + 100 * (index % 9), results[index % 4])
    before = snapshot(db_session)

    assert rate_pending_imports(db_session, USER_ID) is False
    assert rebuild_rating_chain(db_session, USER_ID) == (0, 25)
    db_session.commit()
    assert snapshot(db_session) == before


def test_rebuild_repairs_order_resets_and_missing_glicko_once(db_session):
    games = [(1500, "checkmate_win"), (1400, "resign"), (1600, "draw"), (1300, "checkmate_win")]
    sessions = [
        add_played(db_session, day(index), *game) for index, game in enumerate(games)
    ]
    states = replay(games)
    # Numbered against the dates, then a reset to 1, then a row without Glicko values.
    add_row(db_session, sessions[0], states[0], games_played=2)
    add_row(db_session, sessions[1], states[1], games_played=1)
    add_row(db_session, sessions[2], states[2], games_played=1, rating=DEFAULT_RATING)
    add_row(db_session, sessions[3], states[3], games_played=2, **dict.fromkeys(
        ("chesscom_rating", "chesscom_rd", "lichess_rating", "lichess_rd", "lichess_volatility")
    ))

    rebuild_rating_chain(db_session, USER_ID)
    db_session.commit()
    assert_is_replay(db_session, sessions, games)

    repaired = snapshot(db_session)
    rebuild_rating_chain(db_session, USER_ID)
    db_session.commit()
    assert snapshot(db_session) == repaired


def test_only_imports_with_an_opponent_rating_count(db_session):
    add_import(db_session, day(1), None)
    assert rate_pending_imports(db_session, USER_ID) is False
    won = add_import(db_session, day(2), 1500, "win")
    lost = add_import(db_session, day(3), 1500, "loss")
    assert rate_pending_imports(db_session, USER_ID) is True
    db_session.commit()
    # The scores of a mate and a resignation.
    assert_is_replay(db_session, [won, lost], [(1500, "checkmate_win"), (1500, "resign")])
    # Reads the session too, so is_rated and the rating rows agree.
    rated = db_session.query(GameSession.id).filter(GameSession.is_rated.is_(True))
    assert {row.id for row in rated} == {won.id, lost.id}


def test_played_games_without_a_row_are_added_only_on_request(db_session):
    missing = add_played(db_session, day(1))
    rated = play_rated(db_session, day(2))
    imported = add_import(db_session, day(3))
    rate_pending_imports(db_session, USER_ID)
    db_session.commit()
    assert session_ids(db_session) == [rated.id, imported.id]

    assert rebuild_rating_chain(db_session, USER_ID, missing_played=True) == (1, 2)
    db_session.commit()
    assert session_ids(db_session) == [missing.id, rated.id, imported.id]


def test_twenty_earlier_imports_end_the_provisional_period(db_session):
    played = play_rated(db_session, day(100))
    assert snapshot(db_session)[0][4] is True
    for index in range(20):
        add_import(db_session, day(index))
    rate_pending_imports(db_session, USER_ID)
    db_session.commit()
    rows = snapshot(db_session)
    assert [row[4] for row in rows] == [True] * 20 + [False]
    assert rows[-1][1] == played.id


def test_other_users_are_untouched(db_session):
    play_rated(db_session, day(5), user_id=456)
    add_import(db_session, day(1), user_id=456)
    other = snapshot(db_session, 456)
    add_import(db_session, day(1))
    rate_pending_imports(db_session, USER_ID)
    db_session.commit()
    assert snapshot(db_session, 456) == other
    assert len(snapshot(db_session)) == 1


def test_equal_dates_keep_the_rated_order_then_the_session_id(db_session):
    ids = [uuid.UUID(int=value) for value in (9, 5, 3, 7)]
    # Rated in this order, although the second one has the lower id.
    rated = [add_played(db_session, day(1), session_id=ids[index]) for index in (0, 1)]
    for session, state in zip(rated, replay([(1500, "checkmate_win")] * 2), strict=True):
        add_row(db_session, session, state)
    for index in (3, 2):
        add_import(db_session, day(1), session_id=ids[index])

    chain = [game.session_id for game in load_chain(db_session, USER_ID)]
    assert chain == ids
    for _ in range(2):
        rebuild_rating_chain(db_session, USER_ID)
        db_session.commit()
        assert session_ids(db_session) == ids


LONG = 5000
HISTORIES = {
    "800 and 2600": [(800, "loss"), (2600, "win")] * (LONG // 2),
    "1 and 4000": [(1, "loss"), (4000, "win")] * (LONG // 2),
    "blocks": ([(4000, "win")] * 100 + [(1, "loss")] * 100) * (LONG // 200),
    "only wins": [(4000, "win")] * LONG,
    "only losses": [(1, "loss")] * LONG,
}


@pytest.mark.parametrize("name", HISTORIES)
def test_long_uneven_histories_stay_within_the_limits(name):
    states = replay(HISTORIES[name])
    for state in states:
        for track in (
            GlickoState(state.chesscom_rating, state.chesscom_rd),
            GlickoState(state.lichess_rating, state.lichess_rd, state.lichess_volatility),
        ):
            assert limit_state(track) == track
    for result in ("win", "loss", "draw"):
        for opponent in (1, 1500, 4000):
            compute_rating_tracks(states[-1], opponent, result)


def test_replay_is_the_same_as_rating_one_game_at_a_time():
    rng = random.Random(1)
    games = [(rng.randint(600, 2600), rng.choice(("win", "loss", "draw"))) for _ in range(200)]
    whole = replay(games)
    assert whole[:120] == replay(games[:120])
    rating, provisional, chesscom, lichess = compute_rating_tracks(whole[-2], *games[-1])
    assert whole[-1] == RatingState(
        rating, provisional, 200, chesscom.rating, chesscom.rd,
        lichess.rating, lichess.rd, lichess.volatility,
    )
