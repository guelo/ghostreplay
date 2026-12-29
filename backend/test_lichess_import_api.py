"""GET and POST /api/imports/lichess (g-lichess-import-api).

How one game is mapped is tested in test_lichess_import.py, and concurrent imports in
test_lichess_import_pg.py.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.exc import IntegrityError

import app.api.imports as imports_api
from app.api.game import find_ghost_move
from app.api.session import _compute_blunder_opportunity_events
from app.models import (
    AnalysisCache,
    Blunder,
    BlunderOpportunityEvent,
    BlunderReview,
    GameSession,
    ImportedGame,
    Move,
    Position,
    PositionAnalysisRow,
    RatingHistory,
    SessionMove,
)
from app.opening_cache import current_evidence_seq
from app.opening_evidence import overlay_evidence, raw_evidence_inputs_digest
from app.opening_graph import get_opening_graph
from app.opening_score_scheduler import OpeningScoreTrigger
from app.rating_chain import rebuild_rating_chain
from app.srs_math import as_utc
from scripts.backfill_ghost_graph import backfill_ghost_graph
from test_imported_sessions import _add_session
from test_lichess_import import (
    BLACK_MATES,
    INACCURACY,
    MISSING,
    QUIET,
    lichess_game,
    millis,
)
from test_rating_chain import assert_is_replay, play_rated, snapshot

URL = "/api/imports/lichess"
USER_ID = 123
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def now() -> datetime:
    return datetime.now(timezone.utc)


def recent_game(number=0, *, hours_ago=72.0, **changes) -> dict:
    """A game with a target at White's third move, unless ``entries`` says otherwise."""
    changes.setdefault("entries", {4: INACCURACY} if "moves" not in changes else None)
    return lichess_game(
        ended=now() - timedelta(hours=hours_ago), **{"id": f"game{number:04d}", **changes}
    )


@pytest.fixture
def post(client, auth_headers):
    def _post(*games, final=False, user_id=USER_ID, username="Player_1"):
        response = client.post(
            URL,
            json={"username": username, "games": list(games), "final": final},
            headers=auth_headers(user_id=user_id),
        )
        assert response.status_code == 200, response.text
        return response.json()
    return _post


@pytest.fixture
def recompute():
    with patch("app.opening_score_scheduler.request_recompute") as stub:
        yield stub


def statuses(body) -> list[str]:
    return [result["status"] for result in body["results"]]


def import_one(post, db, game, **kwargs) -> GameSession:
    (result,) = post(game, **kwargs)["results"]
    assert result["status"] == "imported", result
    db.expire_all()
    return db.get(GameSession, uuid.UUID(result["session_id"]))


def test_an_import_becomes_a_complete_session(client, auth_headers, db_session, post):
    game = recent_game()
    session = import_one(post, db_session, game)

    assert (session.source, session.session_mode, session.status) == ("lichess", "normal", "ended")
    assert (session.result, session.player_color, session.is_rated) == ("win", "white", True)
    assert session.engine_elo is None
    assert millis(as_utc(session.started_at)) == game["createdAt"]
    assert millis(as_utc(session.ended_at)) == game["lastMoveAt"]
    assert session.terminal_line_reconciled is True
    assert session.last_activity_at is None
    assert session.opponent_decisions_expires_at is None
    assert session.opening_score_baseline is None
    assert session.baseline_watermark_seq is None

    imported = db_session.get(ImportedGame, session.id)
    assert (imported.user_id, imported.source, imported.external_id) == (
        USER_ID, "lichess", "game0000"
    )
    assert (imported.source_username, imported.opponent_name) == ("Player_1", "Other-2")
    assert (imported.opponent_rating, imported.player_rating) == (1702, 1650)
    assert (imported.speed, imported.termination) == ("blitz", "outoftime")

    rows = db_session.query(SessionMove).order_by(SessionMove.id).all()
    assert [row.move_san for row in rows] == QUIET.split()
    assert {row.segment for row in rows} == {"normal"}
    assert {row.browser_provenance for row in rows} == {None}
    assert (rows[4].classification, rows[4].best_move_uci, rows[4].best_line_uci) == (
        "inaccuracy", "f1b5", "f1b5 a7a6 b5a4 g8f6"
    )
    # An import is not practice, and writes nothing that other users read.
    for model in (AnalysisCache, PositionAnalysisRow, BlunderOpportunityEvent, BlunderReview):
        assert db_session.query(model).count() == 0

    analysis = client.get(
        f"/api/session/{session.id}/analysis", headers=auth_headers(user_id=USER_ID)
    )
    assert analysis.status_code == 200
    assert analysis.json()["is_complete"] is True
    assert analysis.json()["summary"]["accuracy"] == session.player_accuracy
    assert session.player_accuracy is not None


@pytest.mark.parametrize("last_entry", [None, {"mate": 0}])
def test_a_game_that_ends_in_mate_is_complete(
    client, auth_headers, db_session, post, last_entry
):
    game = recent_game(moves=BLACK_MATES, status="mate", winner="black")
    game["analysis"][-1:] = [] if last_entry is None else [last_entry]
    session = import_one(post, db_session, game)
    body = client.get(
        f"/api/session/{session.id}/analysis", headers=auth_headers(user_id=USER_ID)
    ).json()
    assert body["is_complete"] is True
    assert body["summary"]["accuracy"] is not None
    assert session.result == "checkmate_loss"


def test_unusual_judgments_do_not_break_the_analysis_page(client, auth_headers, db_session, post):
    session = import_one(post, db_session, recent_game(entries={
        2: {"eval": 20, "judgment": {"name": "Brilliant"}},
        4: {"eval": -40, "judgment": {"name": "Inaccuracy"}},
        5: {"mate": 5, "judgment": {"name": "Blunder"}},
    }))
    response = client.get(
        f"/api/session/{session.id}/analysis", headers=auth_headers(user_id=USER_ID)
    )
    assert response.status_code == 200
    assert response.json()["is_complete"] is True


def test_only_a_rated_opponent_makes_an_import_rated(post, db_session):
    bot = recent_game(1)
    bot["players"]["black"] = {"aiLevel": 3}
    casual = recent_game(2, rated=False)
    assert import_one(post, db_session, bot).is_rated is False
    assert import_one(post, db_session, casual).is_rated is True


def test_every_item_gets_a_result_in_order(post, db_session):
    items = [
        recent_game(1), 7, None, [], {}, recent_game(2, id=["game0002"]),
        recent_game(3, speed="bullet"), recent_game(4),
    ]
    body = post(*items)
    assert [(r["external_id"], r["status"], r["reason"]) for r in body["results"]] == [
        ("game0001", "imported", None),
        (None, "skipped", "not_a_game"),
        (None, "skipped", "not_a_game"),
        (None, "skipped", "not_a_game"),
        (None, "skipped", "invalid_id"),
        (None, "skipped", "invalid_id"),
        ("game0003", "skipped", "unsupported_speed"),
        ("game0004", "imported", None),
    ]
    assert body["rating"] is None
    assert db_session.query(GameSession).count() == 2


def test_a_malformed_request_is_refused(client, auth_headers, db_session):
    headers = auth_headers(user_id=USER_ID)
    for body in (
        {"username": "x"}, {"username": "Player_1\n"}, {"username": "a/b"}, {"games": []},
        {"username": "Player_1", "games": [recent_game(i) for i in range(11)]},
    ):
        assert client.post(URL, json=body, headers=headers).status_code == 422
    assert client.post(URL, json={"username": "Player_1"}).status_code == 401
    assert client.get(URL).status_code == 401
    assert db_session.query(GameSession).count() == 0


def test_a_repeated_import_changes_nothing(post, db_session):
    first = import_one(post, db_session, recent_game(1))
    evidence = current_evidence_seq(db_session, USER_ID, "white")
    # Lichess may have changed the game since; the import stays as it was.
    again = recent_game(1, moves="d4 d5")
    body = post(again, recent_game(2), recent_game(2))
    assert statuses(body) == ["duplicate", "imported", "duplicate"]
    assert body["results"][0]["target"] == "none"
    db_session.expire_all()
    assert db_session.query(GameSession).count() == 2
    assert db_session.query(SessionMove).filter_by(session_id=first.id).count() == 10
    assert current_evidence_seq(db_session, USER_ID, "white") == evidence + 1


def test_each_user_has_their_own_imports(client, auth_headers, db_session, post):
    def listed(user_id):
        return client.get(URL, headers=auth_headers(user_id=user_id)).json()

    assert listed(USER_ID) == {"last_username": None, "external_ids": [], "accounts": []}
    import_one(post, db_session, recent_game(1))
    # A chunk is written for the user in its own token.
    assert import_one(post, db_session, recent_game(1), user_id=456).user_id == 456
    import_one(post, db_session, recent_game(2), username="PLAYER_1")

    mine = listed(USER_ID)
    assert mine["last_username"] == "PLAYER_1"
    assert sorted(mine["external_ids"]) == ["game0001", "game0002"]
    assert mine["accounts"] == [{"username": "PLAYER_1", "games": 2}]
    assert listed(456) == {
        "last_username": "Player_1", "external_ids": ["game0001"],
        "accounts": [{"username": "Player_1", "games": 1}],
    }


def test_accounts_are_listed_with_the_latest_import_first(
    client, auth_headers, db_session, post
):
    for number, name in enumerate(("Player_1", "Player_2", "player_1", "Player_3")):
        game = recent_game(number)
        game["players"]["white"]["user"] = {"name": name, "id": name.lower()}
        import_one(post, db_session, game, username=name)
    listed = client.get(URL, headers=auth_headers(user_id=USER_ID)).json()
    assert listed["accounts"] == [
        {"username": "Player_3", "games": 1},
        {"username": "player_1", "games": 2},
        {"username": "Player_2", "games": 1},
    ]


def test_a_failed_game_leaves_nothing_and_does_not_stop_the_chunk(post, db_session, caplog):
    real = imports_api._upsert_session_position_graph
    calls = []

    def fail_once(*args, **kwargs):
        calls.append(1)
        real(*args, **kwargs)
        if len(calls) == 1:
            raise IntegrityError("an unrelated constraint", {}, Exception("x"))

    with patch.object(imports_api, "_upsert_session_position_graph", fail_once), caplog.at_level(
        logging.ERROR, logger="app.api.imports"
    ):
        body = post(recent_game(1, moves="d4 d5 c4 e6"), recent_game(2))
    # Not "duplicate", which would tell the client that the game is saved.
    assert statuses(body) == ["failed", "imported"]
    assert [r.exc_info is not None for r in caplog.records] == [True]
    assert [row.external_id for row in db_session.query(ImportedGame)] == ["game0002"]
    assert db_session.query(GameSession).count() == 1
    assert db_session.query(SessionMove).count() == 10
    assert db_session.query(Position).count() == 11  # none of the failed game's
    assert statuses(post(recent_game(1, moves="d4 d5 c4 e6"))) == ["imported"]


def test_the_target_is_stored_once_per_position(post, db_session):
    (first,) = post(recent_game(1))["results"]
    assert first["target"] == "new"
    target = db_session.query(Blunder).one()
    assert (target.bad_move_san, target.best_move_san, target.eval_loss_cp) == ("h3", "Bb5", 60)
    assert str(target.source_session_id) == first["session_id"]
    session = db_session.get(GameSession, target.source_session_id)
    assert (session.blunder_recorded, session.recorded_blunder_id) == (True, target.id)
    position = db_session.get(Position, target.position_id)
    assert position.fen_raw.startswith("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w")

    other_mistake = {**INACCURACY, "eval": -90}
    (second,) = post(recent_game(2, entries={4: other_mistake}))["results"]
    assert second["target"] == "existing"
    db_session.expire_all()
    assert db_session.query(Blunder).one().eval_loss_cp == 60

    (third,) = post(recent_game(3, entries={}))["results"]
    assert third["target"] == "none"
    assert db_session.get(GameSession, uuid.UUID(third["session_id"])).blunder_recorded is False


@pytest.mark.parametrize("moves, ply, best, family, in_book", [
    ("e4 c5 Nf3 d6 h3 a6 a3 a5", 6, "d2d4", "Sicilian Defense", False),
    ("d4 d5 c4 e6 Nc3 Nf6 a4 h6 h3 a5", 8, "g1f3", "Queen's Gambit Declined", False),
    ("e4 e5 Nf3 Nc6 Bb5 a6 h3 a5", 6, "b5a4", "Ruy Lopez", True),
])
def test_the_opening_family_of_a_target(
    client, auth_headers, db_session, post, moves, ply, best, family, in_book
):
    entry = {"eval": -60, "best": best, "judgment": {"name": "Inaccuracy"}}
    session = import_one(post, db_session, recent_game(moves=moves, entries={ply: entry}))
    # Ghost selection reads this one, so it stays exact.
    assert db_session.query(Blunder).one().opening_family == (family if in_book else None)
    assert db_session.get(ImportedGame, session.id).target_opening_family == family
    items = client.get("/api/blunder", headers=auth_headers(user_id=USER_ID)).json()["items"]
    assert [item["opening_family"] for item in items] == [family]


def test_ghost_treats_an_imported_target_like_a_played_one(
    client, auth_headers, db_session, post, create_game_session
):
    """The same mistake, outside the book, once imported and once played."""
    moves = "e4 c5 Nf3 d6 h3 a6 a3"
    entry = {"eval": -60, "best": "d2d4", "judgment": {"name": "Inaccuracy"}}
    import_one(post, db_session, recent_game(moves=moves, entries={6: entry}))
    target = db_session.query(Blunder).filter_by(user_id=USER_ID).one()
    fen = db_session.get(Position, target.position_id).fen_raw

    played = client.post("/api/blunder", headers=auth_headers(user_id=456), json={
        "session_id": create_game_session(user_id=456), "fen": fen,
        "pgn": "1. e4 c5 2. Nf3 d6 3. h3 a6 4. a3", "user_move": "a3", "best_move": "d4",
        "eval_before": 20, "eval_after": -60,
    })
    assert played.status_code == 201
    other = db_session.get(Blunder, played.json()["blunder_id"])
    other.created_at = target.created_at
    db_session.commit()

    before_reply = "rnbqkbnr/pp2pppp/3p4/2p5/4P3/5N1P/PPPP1PP1/RNBQKB1R b KQkq - 0 3"
    picks = [
        find_ghost_move(db_session, user_id, before_reply, "white") for user_id in (USER_ID, 456)
    ]
    assert [(pick.move_san, pick.blunder_id) for pick in picks] == [
        ("a6", target.id), ("a6", other.id)
    ]
    scores = [
        client.get("/api/blunder", headers=auth_headers(user_id=user_id)).json()["items"][0]
        ["practice_priority_score"] for user_id in (USER_ID, 456)
    ]
    assert scores[0] == pytest.approx(scores[1], rel=1e-4)

    # Ghost can bring the player there, and the player can then review it.
    review = client.post("/api/srs/review", headers=auth_headers(user_id=USER_ID), json={
        "session_id": create_game_session(user_id=USER_ID), "blunder_id": target.id,
        "passed": True, "user_move": "d4", "eval_delta": 0,
    })
    assert review.status_code == 200
    assert review.json()["pass_streak"] == 1


def test_a_target_is_due_four_hours_after_the_game(client, auth_headers, db_session, post):
    def due(*, session_id):
        items = client.get("/api/blunder", headers=auth_headers(user_id=USER_ID)).json()["items"]
        return {i["source_session_id"]: i["srs_due"] for i in items}[str(session_id)]

    old = import_one(post, db_session, recent_game(1, hours_ago=5))
    assert due(session_id=old.id) is True
    # Not backdated further, or older played games would count as chances to practise it.
    created = as_utc(db_session.query(Blunder).one().created_at)
    assert timedelta(hours=4) < now() - created < timedelta(hours=4, minutes=2)

    entry = {"eval": -60, "best": "d2d4", "judgment": {"name": "Inaccuracy"}}
    fresh = import_one(post, db_session, recent_game(
        2, hours_ago=1, moves="d4 d5 a3 a6 h3", entries={2: {**entry, "best": "c2c4"}}
    ))
    assert due(session_id=fresh.id) is False

    # Once a played game had the target within reach, games decide and no longer the time.
    for expected in (False, True):
        played = _add_session(db_session, source="ghostreplay", hours_ago=0)
        db_session.flush()
        assert _compute_blunder_opportunity_events(
            db_session, session_id=played.id, user_id=USER_ID, player_color="white"
        ) is True
        db_session.commit()
        assert due(session_id=old.id) is expected


def test_the_graph_learns_the_first_ten_moves_only(post, db_session):
    moves = QUIET + " a3 Be7 b3 O-O c3 Re8 d4 h6 dxe5 dxe5 Qxd8 Nxd8 O-O"
    import_one(post, db_session, recent_game(moves=moves))
    counts = db_session.query(Position).count(), db_session.query(Move).count()
    assert counts == (21, 20)
    backfill_ghost_graph(db_session, progress_every=0)
    assert (db_session.query(Position).count(), db_session.query(Move).count()) == counts


def test_opening_data_is_loaded_before_the_graph_lock(post):
    order = []
    real_roots, real_lock = imports_api.get_opening_roots, imports_api.acquire_graph_write_lock

    def roots():
        order.append("opening data")
        return real_roots()

    def lock(*args, **kwargs):
        order.append("lock")
        return real_lock(*args, **kwargs)

    with patch.object(imports_api, "get_opening_roots", roots), patch.object(
        imports_api, "acquire_graph_write_lock", lock
    ):
        post(recent_game(1), recent_game(2))
        assert order == ["opening data", "lock", "lock"]
        # Finishing an import has no use for it.
        post(final=True)
    assert order == ["opening data", "lock", "lock"]


@pytest.mark.parametrize("color, other", [("white", "black"), ("black", "white")])
def test_imports_are_opening_evidence_for_their_color(post, db_session, color, other):
    graph = get_opening_graph()

    def evidence(side):
        nodes = overlay_evidence(db_session, USER_ID, side, graph).nodes
        return sum(node.quality_count for node in nodes.values())

    def state(side):
        return (
            current_evidence_seq(db_session, USER_ID, side),
            raw_evidence_inputs_digest(db_session, USER_ID, side),
            evidence(side),
        )

    before = {side: state(side) for side in (color, other)}
    assert before[color][2] == 0
    import_one(post, db_session, recent_game(color=color, entries={}))
    after = {side: state(side) for side in (color, other)}
    assert after[other] == before[other]
    assert after[color][2] > 0
    assert all(new != old for new, old in zip(after[color], before[color]))


def test_imports_leave_the_play_statistics_alone(client, auth_headers, db_session, post):
    _add_session(db_session, source="ghostreplay")
    db_session.commit()
    headers = auth_headers(user_id=USER_ID)

    def figures():
        summary = client.get("/api/stats/summary?window_days=0", headers=headers).json()
        achievements = client.get("/api/stats/achievements", headers=headers).json()
        # The library does count imported targets.
        return {k: v for k, v in summary.items() if k not in ("generated_at", "library")}, (
            achievements
        )

    before = figures()
    assert before[0]["games"]["played"] == 1
    post(recent_game(1), recent_game(2, color="black"), final=True)
    assert figures() == before


def requested(recompute) -> list[tuple]:
    calls = [(call.args, call.kwargs) for call in recompute.call_args_list]
    recompute.reset_mock()
    return calls


BOTH_COLORS = [
    ((USER_ID, color), {"source": OpeningScoreTrigger.LICHESS_IMPORT})
    for color in ("white", "black")
]


def test_only_a_final_request_updates_the_opening_scores(post, recompute):
    post(recent_game(1))
    post(recent_game(2, color="black"))
    assert requested(recompute) == []
    first = post(final=True)
    assert requested(recompute) == BOTH_COLORS
    assert post(final=True) == first
    assert requested(recompute) == BOTH_COLORS
    assert statuses(post(recent_game(1), 5, final=True)) == ["duplicate", "skipped"]
    assert requested(recompute) == BOTH_COLORS


def test_a_final_request_rates_every_pending_import_once(post, db_session):
    played = play_rated(db_session, now() - timedelta(hours=50), 1500)
    # Newest first, as Lichess exports them. The first run never finished.
    newest = import_one(post, db_session, recent_game(1, hours_ago=10))
    unrated = recent_game(2, hours_ago=20)
    unrated["players"]["black"] = {}
    import_one(post, db_session, unrated)
    assert db_session.query(RatingHistory).count() == 1

    body = post(recent_game(3, hours_ago=90, winner="black"), final=True)
    db_session.expire_all()
    oldest = db_session.get(GameSession, uuid.UUID(body["results"][0]["session_id"]))
    assert_is_replay(
        db_session, [oldest, played, newest],
        [(1702, "loss"), (1500, "checkmate_win"), (1702, "win")],
    )
    head = db_session.query(RatingHistory).filter_by(game_session_id=newest.id).one()
    assert body["rating"] == {
        "rating": head.rating, "is_provisional": True, "games_played": 3,
    }
    rated = snapshot(db_session)
    assert post(final=True)["rating"] == body["rating"]
    assert snapshot(db_session) == rated


def test_without_a_rated_game_a_final_request_has_no_rating(post):
    game = recent_game()
    game["players"]["black"] = {"aiLevel": 1}
    assert post(game, final=True)["rating"] is None


def test_a_failed_rating_is_repaired_by_the_next_final_request(
    client, auth_headers, db_session, post, recompute, caplog
):
    real = imports_api.rate_pending_imports

    def fail(db, user_id):
        real(db, user_id)
        raise RuntimeError("after the rows were written")

    with patch.object(imports_api, "rate_pending_imports", fail), caplog.at_level(
        logging.ERROR, logger="app.api.imports"
    ):
        body = post(recent_game(1, hours_ago=20), recent_game(2, hours_ago=30, winner="black"),
                    final=True)
    assert statuses(body) == ["imported", "imported"]
    assert body["rating"] is None
    assert [r.exc_info is not None for r in caplog.records] == [True]
    assert requested(recompute) == BOTH_COLORS
    assert db_session.query(RatingHistory).count() == 0

    # Everything is known by now, so the browser has nothing left to upload.
    listed = client.get(URL, headers=auth_headers(user_id=USER_ID)).json()["external_ids"]
    assert sorted(listed) == ["game0001", "game0002"]
    assert post(final=True)["rating"]["games_played"] == 2
    sessions = db_session.query(GameSession).order_by(GameSession.ended_at).all()
    assert_is_replay(db_session, sessions, [(1702, "loss"), (1702, "win")])


def test_a_game_played_after_an_import_with_a_fast_clock_is_rated_after_it(
    client, auth_headers, db_session, post, create_game_session
):
    session_id = create_game_session(user_id=USER_ID)
    ahead = millis(now() + timedelta(minutes=4))
    imported = import_one(
        post, db_session, recent_game(createdAt=ahead, lastMoveAt=ahead), final=True
    )
    assert as_utc(imported.ended_at) <= now()

    ended = client.post("/api/game/end", headers=auth_headers(user_id=USER_ID), json={
        "session_id": session_id, "result": "checkmate_win", "pgn": "1. e4 e5", "is_rated": True,
    })
    assert ended.status_code == 200
    db_session.expire_all()
    before = snapshot(db_session)
    assert [str(row[1]) for row in before] == [str(imported.id), session_id]
    rebuild_rating_chain(db_session, USER_ID)
    db_session.commit()
    assert snapshot(db_session) == before


def test_a_missing_end_date_uses_the_start(post, db_session):
    session = import_one(post, db_session, recent_game(lastMoveAt=MISSING))
    assert session.ended_at == session.started_at
