"""How the existing readers and writers treat a game imported from Lichess (g-import-schema).

These tests insert an imported session directly. The importer: test_lichess_import_api.py.
The whole-history purge needs PostgreSQL: test_opportunity_lifecycle_pg.py.
"""

from datetime import datetime, timedelta, timezone
import uuid

import chess
import pytest
from sqlalchemy.exc import IntegrityError

from app.api.session import _compute_blunder_opportunity_events, graph_moves_for_source
from app.fen import active_color, fen_hash
from app.models import (
    Blunder,
    BlunderOpportunityEvent,
    BlunderReview,
    GameSession,
    ImportedGame,
    Move,
    OpponentDecision,
    Position,
    SessionMove,
)
from app.opportunity_store import ensure_summary
from scripts.backfill_ghost_graph import backfill_ghost_graph
from scripts.backfill_glicko_ratings import backfill_glicko_ratings
from scripts.recompute_srs_opportunities import (
    recompute_all_blunders,
    recompute_one_blunder,
    recompute_srs_opportunities,
)

USER_ID = 123
# 24 plies without a repeated position, so every ply adds one position and one edge.
SANS = (
    "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7 Re1 b5 Bb3 d6 c3 O-O h3 Nb8 d4 Nbd7 "
    "c4 c6 Nc3 Bb7"
).split()


def _plies():
    board = chess.Board()
    for index, san in enumerate(SANS):
        before = board.fen()
        move = board.push_san(san)
        yield index, san, move.uci(), before, board.fen()


def _add_moves(db, session_id, *, classification="best"):
    for index, san, _uci, before, after in _plies():
        db.add(SessionMove(
            session_id=session_id,
            move_number=index // 2 + 1,
            color="white" if index % 2 == 0 else "black",
            move_san=san,
            fen_before=before,
            fen_after=after,
            eval_cp=20,
            best_move_eval_cp=20,
            eval_delta=0,
            classification=classification,
        ))


def _add_session(db, *, source, is_rated=True, user_id=USER_ID, hours_ago=2):
    ended = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    session = GameSession(
        id=uuid.uuid4(),
        user_id=user_id,
        source=source,
        engine_elo=1500 if source == "ghostreplay" else None,
        started_at=ended - timedelta(minutes=10),
        ended_at=ended,
        status="ended",
        result="checkmate_win",
        is_rated=is_rated,
        player_color="white",
    )
    db.add(session)
    db.flush()
    _add_moves(db, session.id)
    return session


def add_import(db, *, is_rated=True, user_id=USER_ID, family=None, hours_ago=2):
    session = _add_session(
        db, source="lichess", is_rated=is_rated, user_id=user_id, hours_ago=hours_ago
    )
    db.add(ImportedGame(
        session_id=session.id,
        user_id=user_id,
        source="lichess",
        external_id=uuid.uuid4().hex[:8],
        source_username="player",
        opponent_name="opponent",
        opponent_rating=1600 if is_rated else None,
        speed="blitz",
        termination="mate",
        target_opening_family=family,
    ))
    db.commit()
    return session


def _add_target(db, *, ply, source_session_id=None, days_old=1):
    """A target at the position before ``ply`` (0-based)."""
    fen = list(_plies())[ply][3]
    position = db.query(Position).filter_by(user_id=USER_ID, fen_hash=fen_hash(fen)).first()
    if position is None:
        position = Position(
            user_id=USER_ID, fen_hash=fen_hash(fen), fen_raw=fen, active_color=active_color(fen)
        )
        db.add(position)
        db.flush()
    blunder = Blunder(
        user_id=USER_ID,
        position_id=position.id,
        bad_move_san="a3",
        best_move_san=SANS[ply],
        eval_loss_cp=200,
        source_session_id=source_session_id,
        created_at=datetime.now(timezone.utc) - timedelta(days=days_old),
    )
    db.add(blunder)
    db.flush()
    ensure_summary(db, blunder.id)
    db.commit()
    return blunder


@pytest.mark.parametrize("change", [
    {"source": "chesscom"},
    {"source": "ghostreplay"},  # leaves engine_elo NULL
    {"status": "active"},
    {"ended_at": None},
    {"session_mode": "drill", "drill_state": "abandoned", "is_rated": False},
])
def test_schema_rejects_a_malformed_import(db_session, change):
    session = add_import(db_session)
    for name, value in change.items():
        setattr(session, name, value)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_the_same_game_cannot_be_imported_twice_by_one_user(db_session):
    first = add_import(db_session)
    external_id = db_session.get(ImportedGame, first.id).external_id
    other_user = add_import(db_session, user_id=456)
    db_session.get(ImportedGame, other_user.id).external_id = external_id
    db_session.commit()

    again = add_import(db_session)
    db_session.get(ImportedGame, again.id).external_id = external_id
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_history_lists_an_import_without_an_engine_level(client, auth_headers, db_session):
    session = add_import(db_session)
    response = client.get("/api/history", headers=auth_headers(user_id=USER_ID))
    assert response.status_code == 200
    (game,) = response.json()["games"]
    assert game["session_id"] == str(session.id)
    assert game["engine_elo"] is None
    assert game["source"] == "lichess"
    assert (game["opponent_name"], game["opponent_rating"]) == ("opponent", 1600)
    assert game["summary"]["total_moves"] == len(SANS)


def history_pages(client, headers, *, limit, source="all"):
    """Every page of /api/history, following next_cursor to the end."""
    pages, params = [], {"limit": limit, "source": source}
    while True:
        response = client.get("/api/history", params=params, headers=headers)
        assert response.status_code == 200
        pages.append(response.json())
        cursor = pages[-1]["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages[-1]["games"]) == limit
        params["cursor"] = cursor


def seed_paging_games(db):
    """Games whose order needs the tie-break and the NULL fallback, newest first."""
    base = datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)

    def played(ended_at, started_at):
        session = _add_session(db, source="ghostreplay")
        session.ended_at, session.started_at = ended_at, started_at
        return session

    early = base - timedelta(days=5)
    tied = [played(base, early) for _ in range(3)]
    # Never ended: it sorts by its start, between the ties and the oldest game.
    unended = played(None, base - timedelta(microseconds=1))
    tied_with_unended = played(base - timedelta(microseconds=1), early)
    oldest = played(base - timedelta(days=1), early)
    db.commit()

    def newest_id_first(*sessions):
        return [str(i) for i in sorted((s.id for s in sessions), reverse=True)]

    return [
        *newest_id_first(*tied),
        *newest_id_first(unended, tied_with_unended),
        str(oldest.id),
    ]


@pytest.mark.parametrize("limit", [1, 2, 3, 6, 100])
def test_history_pages_return_every_game_once(client, auth_headers, db_session, limit):
    expected = seed_paging_games(db_session)
    _add_session(db_session, source="ghostreplay", user_id=456)
    db_session.commit()
    pages = history_pages(client, auth_headers(user_id=USER_ID), limit=limit)
    assert [g["session_id"] for page in pages for g in page["games"]] == expected
    assert len(pages) == -(-len(expected) // limit)


def test_history_source_filter(client, auth_headers, db_session):
    headers = auth_headers(user_id=USER_ID)
    # The import is the oldest game, so it is not on the first page of one.
    imported = add_import(db_session, hours_ago=9)
    played = [_add_session(db_session, source="ghostreplay", hours_ago=h) for h in (1, 2, 3)]
    db_session.commit()

    def ids(source, limit):
        pages = history_pages(client, headers, limit=limit, source=source)
        assert all(page["has_imported_games"] for page in pages)
        return [g["session_id"] for page in pages for g in page["games"]]

    for limit in (1, 50):
        assert ids("all", limit) == [str(s.id) for s in (*played, imported)]
        assert ids("ghostreplay", limit) == [str(s.id) for s in played]
        assert ids("lichess", limit) == [str(imported.id)]


def test_has_imported_games_is_per_user(client, auth_headers, db_session):
    add_import(db_session, user_id=456)
    _add_session(db_session, source="ghostreplay")
    db_session.commit()
    headers = auth_headers(user_id=USER_ID)
    for source in ("all", "lichess"):
        body = client.get(f"/api/history?source={source}", headers=headers).json()
        assert body["has_imported_games"] is False


@pytest.mark.parametrize("color", ["white", "black"])
def test_an_import_names_its_opponent_and_lichess_page(client, auth_headers, db_session, color):
    headers = auth_headers(user_id=USER_ID)
    imported = add_import(db_session)
    imported.player_color = color
    played = _add_session(db_session, source="ghostreplay")
    db_session.commit()
    external_id = db_session.get(ImportedGame, imported.id).external_id
    expected = {
        str(imported.id): (
            "lichess", f"https://lichess.org/game/{external_id}/{color}", "opponent"
        ),
        str(played.id): ("ghostreplay", None, None),
    }

    games = client.get("/api/history", headers=headers).json()["games"]
    keys = ("source", "external_url", "opponent_name")
    assert {g["session_id"]: tuple(g[key] for key in keys) for g in games} == expected
    for session_id, fields in expected.items():
        body = client.get(f"/api/session/{session_id}/analysis", headers=headers).json()
        assert tuple(body[key] for key in keys) == fields


@pytest.mark.parametrize("view", ["analysis", "openings"])
def test_an_import_is_reviewed_by_its_owner_only(client, auth_headers, db_session, view):
    session = add_import(db_session)
    url = f"/api/session/{session.id}/{view}"
    assert client.get(url, headers=auth_headers(user_id=USER_ID)).status_code == 200
    assert client.get(url, headers=auth_headers(user_id=456)).status_code == 403


@pytest.mark.parametrize("is_rated", [True, False])
def test_imports_change_the_rating_but_no_play_stats(client, auth_headers, db_session, is_rated):
    headers = auth_headers(user_id=USER_ID)
    played = _add_session(db_session, source="ghostreplay")
    db_session.flush()
    # One non-best move halves the played streak, so an import would raise the record.
    db_session.query(SessionMove).filter_by(
        session_id=played.id, move_number=6, color="white"
    ).one().classification = "blunder"
    db_session.commit()
    backfill_glicko_ratings(db_session)

    def figures():
        bodies = {
            path: client.get(path, headers=headers).json()
            for path in (
                "/api/stats/summary?window_days=0",
                "/api/stats/achievements",
                "/api/stats/rating-history",
                "/api/stats/current-rating",
            )
        }
        del bodies["/api/stats/summary?window_days=0"]["generated_at"]
        return bodies

    before = figures()
    assert before["/api/stats/summary?window_days=0"]["games"]["played"] == 1
    assert before["/api/stats/achievements"]["perfect_streak"]["personal_best"] > 0

    add_import(db_session, is_rated=is_rated)
    # Rating reads never write: a pending import is not in the Elo yet.
    assert figures() == before

    backfill_glicko_ratings(db_session, recompute_elo=True)
    after = figures()
    if is_rated:  # An import with a rated opponent counts toward the Elo, and only there.
        for path in ("/api/stats/rating-history", "/api/stats/current-rating"):
            assert after.pop(path)["games_played"] == 2
            del before[path]
    assert after == before


def _guarded_request(name, session_id, blunder_id):
    _index, san, uci, before, after = next(_plies())
    move = {
        "move_number": 1, "color": "white", "move_san": san, "fen_before": before,
        "fen_after": after, "eval_cp": -300, "eval_delta": 320, "classification": "blunder",
    }
    # Two plies: recording skips a game's very first move.
    third = list(_plies())[2]
    target = {
        "session_id": session_id, "pgn": "1. e4 e5 2. Nf3", "fen": third[3],
        "user_move": "Nf3", "best_move": "Nc3", "eval_before": 50, "eval_after": -100,
    }
    return {
        "moves": (f"/api/session/{session_id}/moves", {"moves": [move]}),
        "eval-repair": (
            f"/api/session/{session_id}/moves/eval-repair",
            {"moves": [move], "eval_repair": True},
        ),
        "blunder": ("/api/blunder", target),
        "manual-blunder": ("/api/blunder/manual", target),
        "next-opponent-move": (
            "/api/game/next-opponent-move",
            {"session_id": session_id, "fen": after, "moves": [uci]},
        ),
        "srs-review": (
            "/api/srs/review",
            {"session_id": session_id, "blunder_id": blunder_id, "passed": True,
             "user_move": "e4", "eval_delta": 0},
        ),
    }[name]


GUARDED = [
    "moves", "eval-repair", "blunder", "manual-blunder", "next-opponent-move", "srs-review",
]


@pytest.mark.parametrize("name", GUARDED)
def test_play_writes_to_an_import_are_refused(client, auth_headers, db_session, name):
    session = add_import(db_session)
    target = _add_target(db_session, ply=4, source_session_id=session.id)
    url, body = _guarded_request(name, str(session.id), target.id)

    def stored():
        db_session.expire_all()
        return (
            [
                (m.move_san, m.eval_cp, m.eval_delta, m.classification)
                for m in db_session.query(SessionMove).order_by(SessionMove.id)
            ],
            [(b.id, b.pass_streak, b.last_reviewed_at) for b in db_session.query(Blunder)],
            db_session.query(Position).count(),
            db_session.query(BlunderReview).count(),
            db_session.query(OpponentDecision).count(),
        )

    before = stored()
    # Another user's request must not learn that the session is an import.
    stranger = client.post(url, json=body, headers=auth_headers(user_id=456))
    assert stranger.status_code == 403

    response = client.post(url, json=body, headers=auth_headers(user_id=USER_ID))
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"error_code": "IMPORTED_SESSION_READ_ONLY"}
    assert stored() == before
    assert db_session.get(GameSession, session.id).last_activity_at is None


def test_an_imported_target_can_be_reviewed_from_a_played_game(client, auth_headers, db_session):
    imported = add_import(db_session)
    target = _add_target(db_session, ply=4, source_session_id=imported.id)
    played = _add_session(db_session, source="ghostreplay")
    db_session.commit()
    url, body = _guarded_request("srs-review", str(played.id), target.id)
    response = client.post(url, json=body, headers=auth_headers(user_id=USER_ID))
    assert response.status_code == 200
    assert response.json()["pass_streak"] == 1


def test_analysis_evidence_still_accepts_an_import(client, auth_headers, db_session):
    session = add_import(db_session)
    _index, _san, uci, before, _after = next(_plies())
    response = client.post(
        f"/api/session/{session.id}/analysis-evidence",
        json={"producer": "visible-multipv-v1", "rows": [{
            "fen": before, "move_uci": uci, "best_move_uci": uci,
            "best_line_uci": [uci, "e7e5"], "played_eval": 20, "best_eval": 20,
            "eval_delta": 0, "classification": "best",
        }]},
        headers=auth_headers(user_id=USER_ID),
    )
    assert response.status_code == 200
    (result,) = response.json()["results"]
    assert result["reason"] == "new_key"


def test_imports_never_become_practice_evidence(db_session, capsys):
    played = _add_session(db_session, source="ghostreplay")
    imported = add_import(db_session)
    backfill_ghost_graph(db_session, progress_every=0)
    target = _add_target(db_session, ply=4)

    def evidence():
        return [e.session_id for e in db_session.query(BlunderOpportunityEvent)]

    assert _compute_blunder_opportunity_events(
        db_session, session_id=imported.id, user_id=USER_ID, player_color="white"
    ) is False
    db_session.commit()
    assert evidence() == []

    # The played session has the same moves, so each mode shows it would have written.
    # created_at must precede the games for the blunder-grain modes.
    assert recompute_one_blunder(db_session, blunder_id=target.id)[0] == 1
    assert evidence() == [played.id]
    assert recompute_all_blunders(db_session)[1] == 1
    assert evidence() == [played.id]
    report = recompute_srs_opportunities(db_session)
    assert (report.processed_sessions, report.frozen_sessions) == (1, 0)
    assert evidence() == [played.id]
    assert "frozen session skipped" not in capsys.readouterr().out

    with pytest.raises(RuntimeError, match="imported game.*no practice-opportunity evidence"):
        recompute_srs_opportunities(db_session, session_id=imported.id)
    assert evidence() == [played.id]


@pytest.mark.parametrize("source, plies", [("lichess", 20), ("ghostreplay", len(SANS))])
def test_graph_backfill_keeps_only_the_opening_of_an_import(db_session, source, plies):
    if source == "lichess":
        add_import(db_session)
    else:
        _add_session(db_session, source=source)
        db_session.commit()

    stats = backfill_ghost_graph(db_session, progress_every=0)

    assert stats.valid_moves == plies
    assert db_session.query(Move).count() == plies
    last_kept = list(_plies())[plies - 1][4]
    assert db_session.query(Position).filter_by(fen_hash=fen_hash(last_kept)).count() == 1


def test_graph_moves_for_source_does_not_depend_on_move_order(db_session):
    add_import(db_session)
    rows = db_session.query(SessionMove).order_by(SessionMove.id.desc()).all()
    assert {r.move_number for r in graph_moves_for_source("lichess", rows)} == set(range(1, 11))
    assert len(graph_moves_for_source("ghostreplay", rows)) == len(SANS)


def test_blunder_list_shows_the_family_stored_with_an_import(client, auth_headers, db_session):
    session = add_import(db_session, family="Ruy Lopez")
    imported = _add_target(db_session, ply=18, source_session_id=session.id)
    in_book = _add_target(db_session, ply=6, source_session_id=session.id)
    in_book.opening_family = "Exact Family"
    played = _add_target(db_session, ply=8)
    db_session.commit()

    response = client.get("/api/blunder", headers=auth_headers(user_id=USER_ID))
    assert response.status_code == 200
    families = {item["id"]: item["opening_family"] for item in response.json()["items"]}
    assert families == {
        imported.id: "Ruy Lopez", in_book.id: "Exact Family", played.id: None,
    }
    # Ghost selection reads this column, so the walked-back family must not reach it.
    db_session.refresh(imported)
    assert imported.opening_family is None
