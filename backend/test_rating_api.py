import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, text

import app.rating_chain as rating_chain
from app.models import GameSession, RatingHistory
from app.rating import DEFAULT_RATING
from app.srs_math import as_utc
from test_rating_chain import (
    HISTORIES,
    USER_ID,
    add_import,
    assert_is_replay,
    day,
    play_rated,
    session_ids,
    snapshot,
)


def _end_game(client, auth_headers, session_id, user_id=123, result="checkmate_win"):
    response = client.post(
        "/api/game/end",
        json={"session_id": session_id, "result": result, "pgn": "1. e4 e5"},
        headers=auth_headers(user_id=user_id),
    )
    assert response.status_code == 200


def _insert_rating(db_session, *, user_id, game_session_id, rating, is_provisional, games_played, recorded_at=None):
    if recorded_at is None:
        recorded_at = datetime.now(timezone.utc)
    row = RatingHistory(
        user_id=user_id,
        game_session_id=uuid.UUID(game_session_id),
        rating=rating,
        is_provisional=is_provisional,
        games_played=games_played,
        recorded_at=recorded_at,
    )
    db_session.add(row)
    db_session.commit()
    return row


# --- GET /api/stats/current-rating ---


def test_current_rating_empty(client, auth_headers):
    response = client.get("/api/stats/current-rating", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "current_rating": DEFAULT_RATING,
        "is_provisional": True,
        "games_played": 0,
        "scores": {
            "elo": {
                "rating": DEFAULT_RATING, "is_provisional": True, "next_is_provisional": True,
            },
            "chesscom": None,
            "lichess": None,
        },
    }


def test_current_rating_returns_latest(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    s1 = create_game_session(user_id=123)
    s2 = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=s1,
        rating=1220, is_provisional=True, games_played=1,
        recorded_at=now - timedelta(hours=2),
    )
    _insert_rating(
        db_session, user_id=123, game_session_id=s2,
        rating=1245, is_provisional=True, games_played=2,
        recorded_at=now - timedelta(hours=1),
    )

    response = client.get("/api/stats/current-rating", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    data = response.json()
    assert data["current_rating"] == 1245
    assert data["games_played"] == 2
    assert data["is_provisional"] is True


def test_current_rating_user_isolation(client, auth_headers, create_game_session, db_session):
    """User A's rating should not leak to User B."""
    now = datetime.now(timezone.utc)
    s1 = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=s1,
        rating=1400, is_provisional=False, games_played=25,
        recorded_at=now,
    )

    response = client.get("/api/stats/current-rating", headers=auth_headers(user_id=999))
    assert response.status_code == 200
    data = response.json()
    assert data["current_rating"] == DEFAULT_RATING
    assert data["games_played"] == 0


# --- GET /api/stats/rating-history ---


def test_rating_history_empty(client, auth_headers):
    response = client.get("/api/stats/rating-history", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "ratings": [],
        "current_rating": DEFAULT_RATING,
        "games_played": 0,
        "scores": {
            "elo": {
                "rating": DEFAULT_RATING, "is_provisional": True, "next_is_provisional": True,
            },
            "chesscom": None,
            "lichess": None,
        },
    }


def test_rating_history_response_shape(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    s1 = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=s1,
        rating=1230, is_provisional=True, games_played=1,
        recorded_at=now,
    )

    response = client.get("/api/stats/rating-history", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    data = response.json()

    assert data["current_rating"] == 1230
    assert data["games_played"] == 1
    assert len(data["ratings"]) == 1

    point = data["ratings"][0]
    assert set(point.keys()) == {"timestamp", "rating", "is_provisional", "game_session_id", "scores"}
    assert point["rating"] == 1230
    assert point["is_provisional"] is True
    assert point["game_session_id"] == s1
    assert point["scores"]["elo"] == {
        "rating": 1230, "is_provisional": True, "next_is_provisional": True,
    }
    assert point["scores"]["chesscom"] is None
    assert point["scores"]["lichess"] is None


def test_rating_history_ordered_ascending(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    s1 = create_game_session(user_id=123)
    s2 = create_game_session(user_id=123)
    s3 = create_game_session(user_id=123)

    for i, (sid, rating) in enumerate([(s1, 1200), (s2, 1220), (s3, 1210)]):
        _insert_rating(
            db_session, user_id=123, game_session_id=sid,
            rating=rating, is_provisional=True, games_played=i + 1,
            recorded_at=now - timedelta(hours=3 - i),
        )

    response = client.get("/api/stats/rating-history", headers=auth_headers(user_id=123))
    data = response.json()

    ratings = [p["rating"] for p in data["ratings"]]
    assert ratings == [1200, 1220, 1210]
    assert data["current_rating"] == 1210  # latest by recorded_at


def test_rating_history_range_7d(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    old = create_game_session(user_id=123)
    recent = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=old,
        rating=1180, is_provisional=True, games_played=1,
        recorded_at=now - timedelta(days=10),
    )
    _insert_rating(
        db_session, user_id=123, game_session_id=recent,
        rating=1250, is_provisional=True, games_played=2,
        recorded_at=now - timedelta(days=2),
    )

    response = client.get("/api/stats/rating-history?range=7d", headers=auth_headers(user_id=123))
    data = response.json()

    assert len(data["ratings"]) == 1
    assert data["ratings"][0]["rating"] == 1250
    # current_rating is always the latest regardless of filter
    assert data["current_rating"] == 1250


def test_rating_history_range_all(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    old = create_game_session(user_id=123)
    recent = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=old,
        rating=1180, is_provisional=True, games_played=1,
        recorded_at=now - timedelta(days=100),
    )
    _insert_rating(
        db_session, user_id=123, game_session_id=recent,
        rating=1250, is_provisional=True, games_played=2,
        recorded_at=now - timedelta(days=2),
    )

    response = client.get("/api/stats/rating-history?range=all", headers=auth_headers(user_id=123))
    data = response.json()
    assert len(data["ratings"]) == 2


def test_rating_history_invalid_range(client, auth_headers):
    response = client.get("/api/stats/rating-history?range=15d", headers=auth_headers(user_id=123))
    assert response.status_code == 422


def test_rating_history_user_isolation(client, auth_headers, create_game_session, db_session):
    now = datetime.now(timezone.utc)
    s1 = create_game_session(user_id=123)

    _insert_rating(
        db_session, user_id=123, game_session_id=s1,
        rating=1300, is_provisional=False, games_played=25,
        recorded_at=now,
    )

    response = client.get("/api/stats/rating-history", headers=auth_headers(user_id=999))
    data = response.json()
    assert data["ratings"] == []
    assert data["current_rating"] == DEFAULT_RATING


# --- Imported games in the Elo (g-import-rating) ---


def _end(
    client, auth_headers, session_id, *, result="checkmate_win", is_rated=True, pgn="1. e4 e5"
):
    response = client.post(
        "/api/game/end",
        json={"session_id": session_id, "result": result, "pgn": pgn, "is_rated": is_rated},
        headers=auth_headers(user_id=USER_ID),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _pending(db_session):
    return rating_chain.pending_imports_query(db_session, USER_ID).count()


def test_rated_end_rates_pending_imports_first(client, auth_headers, create_game_session, db_session):
    played = play_rated(db_session, day(10), 1400)
    imported = add_import(db_session, day(5), 1900, "win")
    ending = db_session.get(GameSession, uuid.UUID(create_game_session()))

    body = _end(client, auth_headers, str(ending.id), result="resign")

    games = [(1900, "win"), (1400, "checkmate_win"), (1500, "resign")]
    assert_is_replay(db_session, [imported, played, ending], games)
    head = rating_chain.replay(games)[1]
    assert body["rating"]["rating_before"] == head.rating
    assert body["score_changes"]["elo"]["rating"] == (
        body["rating"]["rating_after"] - head.rating
    )


def test_unrated_end_leaves_pending_imports_alone(
    client, auth_headers, create_game_session, db_session
):
    play_rated(db_session, day(10))
    add_import(db_session, day(5))
    before = snapshot(db_session)
    assert _end(client, auth_headers, create_game_session(), is_rated=False)["rating"] is None
    assert snapshot(db_session) == before
    assert _pending(db_session) == 1


def test_rated_end_after_a_long_uneven_history(client, auth_headers, create_game_session, db_session):
    for index, game in enumerate(HISTORIES["800 and 2600"][:40]):
        add_import(db_session, day(index), *game)
    _end(client, auth_headers, create_game_session())
    assert len(snapshot(db_session)) == 41


def test_rated_end_from_a_stored_state_outside_the_limits(
    client, auth_headers, create_game_session, db_session
):
    # From before the limits. Without a pending import nothing repairs it first.
    head = play_rated(db_session, day(1))
    row = db_session.query(RatingHistory).filter_by(game_session_id=head.id).one()
    row.lichess_rating, row.lichess_volatility = 2_714_000.0, 1514.0
    db_session.commit()
    assert _pending(db_session) == 0
    scores = _end(client, auth_headers, create_game_session())["scores_after"]
    assert 0 <= scores["lichess"]["rating"] <= 4000


def test_stored_engine_elo_outside_the_limits_can_end_and_be_rebuilt(
    client, auth_headers, create_game_session, db_session
):
    session = db_session.get(GameSession, uuid.UUID(create_game_session()))
    session.engine_elo = 1_000_000
    db_session.commit()
    _end(client, auth_headers, str(session.id))
    imported = add_import(db_session, day(1))
    rating_chain.rate_pending_imports(db_session, USER_ID)
    db_session.commit()
    assert_is_replay(db_session, [imported, session], [(1500, "win"), (4000, "checkmate_win")])
    assert db_session.get(GameSession, session.id).engine_elo == 1_000_000


@pytest.mark.parametrize("head_is_import", [True, False])
def test_new_rating_is_never_dated_before_the_head(
    client, auth_headers, create_game_session, db_session, head_is_import
):
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    if head_is_import:
        head = add_import(db_session, future, 1200, "loss")
    else:
        head = play_rated(db_session, future, 1200, "resign")
    session_id = create_game_session()
    body = _end(client, auth_headers, session_id)

    rows = snapshot(db_session)
    assert [row[1] for row in rows] == [head.id, uuid.UUID(session_id)]
    assert rows[1][2] == rows[0][2] == future
    ended_at = as_utc(db_session.get(GameSession, uuid.UUID(session_id)).ended_at)
    assert ended_at < future
    assert as_utc(datetime.fromisoformat(body["ended_at"])) == ended_at

    rating_chain.rebuild_rating_chain(db_session, USER_ID)
    db_session.commit()
    assert snapshot(db_session) == rows


@pytest.mark.parametrize("imported", [True, False])
def test_stakes_of_the_next_game_after_twenty(
    client, auth_headers, create_game_session, db_session, imported
):
    def current():
        response = client.get("/api/stats/current-rating", headers=auth_headers(user_id=USER_ID))
        return response.json()["scores"]["elo"]

    if imported:
        for index in range(20):
            add_import(db_session, day(index))
        rating_chain.rate_pending_imports(db_session, USER_ID)
        db_session.commit()
    else:
        for index in range(18):
            play_rated(db_session, day(index))
        for expected in (True, False):
            elo = _end(client, auth_headers, create_game_session())["scores_after"]["elo"]
            assert (elo["is_provisional"], elo["next_is_provisional"]) == (True, expected)
            assert current()["next_is_provisional"] is expected
    assert (current()["is_provisional"], current()["next_is_provisional"]) == (True, False)


@pytest.mark.parametrize("fault", ["python", "database"])
def test_failing_rebuild_never_stops_a_rated_end(
    client, auth_headers, create_game_session, db_session, monkeypatch, caplog, fault
):
    played = play_rated(db_session, day(10), 1400)
    imported = add_import(db_session, day(5), 1900, "win")
    before = snapshot(db_session)
    rebuild = rating_chain.rebuild_rating_chain
    flushed = []

    def broken(db, user_id, **kwargs):
        if fault == "python":
            raise RuntimeError("broken rebuild")
        rebuild(db, user_id, **kwargs)
        flushed.append(db.query(RatingHistory).filter_by(user_id=user_id).count())
        db.execute(text("SELECT * FROM no_such_table"))

    first, second = create_game_session(), create_game_session()
    with monkeypatch.context() as patched, caplog.at_level(logging.ERROR, "app.api.game"):
        patched.setattr(rating_chain, "rebuild_rating_chain", broken)
        body = _end(client, auth_headers, first)
    assert flushed == ([] if fault == "python" else [2])
    record = next(r for r in caplog.records if r.name == "app.api.game")
    assert str(USER_ID) in record.getMessage() and record.exc_info

    # Rated from the stored head, which is unchanged.
    assert body["rating"]["rating_before"] == before[0][3]
    rows = snapshot(db_session)
    assert rows[0] == before[0]
    assert [row[1] for row in rows] == [played.id, uuid.UUID(first)]
    assert _pending(db_session) == 1

    _end(client, auth_headers, second, result="draw")
    assert_is_replay(
        db_session,
        [imported, played, *(db_session.get(GameSession, uuid.UUID(s)) for s in (first, second))],
        [(1900, "win"), (1400, "checkmate_win"), (1500, "checkmate_win"), (1500, "draw")],
    )


def test_failed_write_of_the_game_is_not_logged_as_an_import_failure(
    client, auth_headers, create_game_session, db_session, caplog
):
    session_id = create_game_session()
    auth_headers(user_id=USER_ID)

    def broken(_mapper, _connection, _target):
        raise RuntimeError("broken write")

    event.listen(GameSession, "before_update", broken)
    try:
        with caplog.at_level(logging.ERROR, "app.api.game"):
            with pytest.raises(RuntimeError, match="broken write"):
                # Without moves no row is derived, which would flush earlier.
                _end(client, auth_headers, session_id, pgn="*")
    finally:
        event.remove(GameSession, "before_update", broken)
    assert "Rating pending imports failed" not in caplog.text
    assert db_session.get(GameSession, uuid.UUID(session_id)).status == "active"
    assert snapshot(db_session) == []


def test_rating_history_shows_imports_at_their_date(client, auth_headers, db_session):
    played = play_rated(db_session, day(10))
    # Two games with the same date come in chain order.
    imports = [add_import(db_session, day(5)), add_import(db_session, day(5))]
    rating_chain.rate_pending_imports(db_session, USER_ID)
    db_session.commit()
    points = client.get(
        "/api/stats/rating-history", headers=auth_headers(user_id=USER_ID)
    ).json()["ratings"]
    assert [point["game_session_id"] for point in points] == [
        str(session_id) for session_id in session_ids(db_session)
    ]
    assert points[-1]["game_session_id"] == str(played.id)
    assert {point["game_session_id"] for point in points[:2]} == {str(i.id) for i in imports}
    assert as_utc(datetime.fromisoformat(points[0]["timestamp"])) == day(5)
