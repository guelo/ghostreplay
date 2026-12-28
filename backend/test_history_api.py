import base64
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.opening_roots import OpeningRoot, _normalize_opening_key


def _end_game(client, auth_headers, session_id, user_id=123, result="checkmate_win", pgn="1. e4 e5"):
    return client.post(
        "/api/game/end",
        json={"session_id": session_id, "result": result, "pgn": pgn},
        headers=auth_headers(user_id=user_id),
    )


def _upload_moves(client, auth_headers, session_id, moves, user_id=123):
    return client.post(
        f"/api/session/{session_id}/moves",
        json={"moves": moves},
        headers=auth_headers(user_id=user_id),
    )


def test_history_returns_ended_games_newest_first(client, auth_headers, create_game_session):
    s1 = create_game_session(user_id=123)
    s2 = create_game_session(user_id=123)
    _end_game(client, auth_headers, s1)
    _end_game(client, auth_headers, s2)

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    data = response.json()
    assert len(data["games"]) == 2
    # s2 ended after s1 so it should be first
    assert data["games"][0]["session_id"] == s2
    assert data["games"][1]["session_id"] == s1


def test_history_excludes_active_games(client, auth_headers, create_game_session):
    active = create_game_session(user_id=123)
    ended = create_game_session(user_id=123)
    _end_game(client, auth_headers, ended)

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    data = response.json()
    ids = [g["session_id"] for g in data["games"]]
    assert ended in ids
    assert active not in ids


def test_history_includes_summary_stats(client, auth_headers, create_game_session):
    session_id = create_game_session(user_id=123)
    _end_game(client, auth_headers, session_id)

    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 0, "classification": "best",
        },
        {
            "move_number": 1, "color": "black", "move_san": "e5",
            "fen_after": "fen-1b", "eval_delta": 10, "classification": "good",
        },
        {
            "move_number": 2, "color": "white", "move_san": "Nf3",
            "fen_after": "fen-2w", "eval_delta": 50, "classification": "blunder",
        },
        {
            "move_number": 2, "color": "black", "move_san": "Nc6",
            "fen_after": "fen-2b", "eval_delta": 20, "classification": "mistake",
        },
    ])

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["summary"]["total_moves"] == 4
    assert game["summary"]["blunders"] == 1
    assert game["summary"]["mistakes"] == 0
    assert game["summary"]["inaccuracies"] == 0
    assert game["summary"]["average_centipawn_loss"] == 25  # user's white moves: (0+50)/2


def test_history_average_cpl_uses_player_moves_and_clamps_negative_delta(
    client, auth_headers, create_game_session, db_session
):
    session_id = create_game_session(user_id=123, player_color="black")
    _end_game(client, auth_headers, session_id)

    _upload_moves(client, auth_headers, session_id, [
        {
            # Opponent move: should not affect player summary counts or CPL.
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 200, "classification": "blunder",
        },
        {
            # This is normalized on write; force a legacy negative row below.
            "move_number": 1, "color": "black", "move_san": "e5",
            "fen_after": "fen-1b", "eval_delta": -30, "classification": "best",
        },
        {
            "move_number": 2, "color": "black", "move_san": "Nc6",
            "fen_after": "fen-2b", "eval_delta": 40, "classification": "mistake",
        },
    ])
    db_session.execute(
        text("""
            UPDATE session_moves
            SET eval_delta = -30
            WHERE session_id = :session_id AND move_number = 1 AND color = 'black'
        """),
        {"session_id": session_id},
    )
    db_session.commit()

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["summary"]["total_moves"] == 3
    assert game["summary"]["blunders"] == 0
    assert game["summary"]["mistakes"] == 1
    assert game["summary"]["average_centipawn_loss"] == 20  # black moves: (0+40)/2


def test_history_average_cpl_caps_legacy_uncapped_eval_delta(
    client, auth_headers, create_game_session, db_session
):
    # A historical session_moves row can hold a raw, uncapped eval_delta (e.g. a
    # mate pseudo-cp ~10000). The /history Avg CPL normalizes at read time via
    # centipawn_loss_expr (cap 1000), so a single such counted move must report 1000.
    session_id = create_game_session(user_id=123, player_color="white")
    # Upload BEFORE ending: the terminal reconcile (g-short-move-rows) would
    # otherwise derive the PGN's rows into an empty session, and this fixture
    # needs exactly one stored move.
    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 40, "classification": "mistake",
        },
    ])
    _end_game(client, auth_headers, session_id)
    # Force a genuinely-historical uncapped row (the write path would have normalized it).
    # The ORM stores session_id as a dash-less 32-char hex in the SQLite TEXT column,
    # so bind that form for the raw UPDATE to actually match the row.
    db_session.execute(
        text("""
            UPDATE session_moves
            SET eval_delta = 10000
            WHERE session_id = :session_id AND move_number = 1 AND color = 'white'
        """),
        {"session_id": uuid.UUID(session_id).hex},
    )
    db_session.commit()

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["session_id"] == session_id
    assert game["summary"]["total_moves"] == 1
    # Read-time cap: 10000 clamps to 1000, so the single-move average is 1000, not 10000.
    assert game["summary"]["average_centipawn_loss"] == 1000


def test_history_empty_when_no_ended_games(client, auth_headers):
    response = client.get("/api/history", headers=auth_headers(user_id=123))
    assert response.status_code == 200
    assert response.json() == {
        "games": [],
        "next_cursor": None,
        "has_imported_games": False,
    }


def test_history_respects_limit(client, auth_headers, create_game_session):
    for _ in range(5):
        sid = create_game_session(user_id=123)
        _end_game(client, auth_headers, sid)

    response = client.get("/api/history?limit=2", headers=auth_headers(user_id=123))
    assert len(response.json()["games"]) == 2


def test_history_scoped_to_user(client, auth_headers, create_game_session):
    s_other = create_game_session(user_id=999)
    _end_game(client, auth_headers, s_other, user_id=999)

    s_mine = create_game_session(user_id=123)
    _end_game(client, auth_headers, s_mine, user_id=123)

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    ids = [g["session_id"] for g in response.json()["games"]]
    assert s_mine in ids
    assert s_other not in ids


def test_history_game_without_moves_has_null_avg_cpl(client, auth_headers, create_game_session):
    session_id = create_game_session(user_id=123)
    # An empty terminal PGN (abandon at move zero) keeps the reconcile from
    # deriving rows, preserving the no-move-rows shape under test.
    _end_game(client, auth_headers, session_id, result="abandon", pgn="")

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    # A game with no move rows has no player CPL: null, not 0. Zero is reserved for
    # perfect play (see test_history_avg_cpl_zero_is_perfect_play_not_missing_data).
    assert game["summary"] == {
        "total_moves": 0,
        "blunders": 0,
        "mistakes": 0,
        "inaccuracies": 0,
        "average_centipawn_loss": None,
        "accuracy": None,
    }


def test_history_avg_cpl_null_when_no_player_move_evaluated(
    client, auth_headers, create_game_session
):
    """Move rows exist, but no PLAYER move has an eval_delta -> null.

    The opponent's moves ARE evaluated, so a non-null result here would prove the
    average leaked across the player-only restriction in player_loss_expr.
    """
    session_id = create_game_session(user_id=123, player_color="white")
    _end_game(client, auth_headers, session_id)

    _upload_moves(client, auth_headers, session_id, [
        # Player (white): unanalyzed — no eval_delta.
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w",
        },
        {
            "move_number": 2, "color": "white", "move_san": "Nf3",
            "fen_after": "fen-2w",
        },
        # Opponent (black): evaluated.
        {
            "move_number": 1, "color": "black", "move_san": "e5",
            "fen_after": "fen-1b", "eval_delta": 60, "classification": "blunder",
        },
        {
            "move_number": 2, "color": "black", "move_san": "Nc6",
            "fen_after": "fen-2b", "eval_delta": 40, "classification": "mistake",
        },
    ])

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["summary"]["total_moves"] == 4
    assert game["summary"]["average_centipawn_loss"] is None


def test_history_avg_cpl_averages_evaluated_subset_when_partially_analyzed(
    client, auth_headers, create_game_session
):
    """Partial analysis is NOT gated: average over the plies that resolved.

    Unlike accuracy (a whole-game construct, undefined with gaps), a subset mean is
    a real number. Here only one of the two player moves is evaluated, so the result
    is that move's loss (40) — not None, and not 20 (which would average in the gap).
    """
    session_id = create_game_session(user_id=123, player_color="white")
    _end_game(client, auth_headers, session_id)

    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 40, "classification": "mistake",
        },
        # Player's second move never got analyzed.
        {
            "move_number": 2, "color": "white", "move_san": "Nf3",
            "fen_after": "fen-2w",
        },
        {
            "move_number": 1, "color": "black", "move_san": "e5",
            "fen_after": "fen-1b", "eval_delta": 200, "classification": "blunder",
        },
    ])

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["summary"]["average_centipawn_loss"] == 40


def test_history_avg_cpl_zero_is_perfect_play_not_missing_data(
    client, auth_headers, create_game_session
):
    """0 is a terminal value distinct from null; a truthiness gate would conflate them."""
    session_id = create_game_session(user_id=123, player_color="white")
    _end_game(client, auth_headers, session_id)

    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 0, "classification": "best",
        },
        {
            "move_number": 2, "color": "white", "move_san": "Nf3",
            "fen_after": "fen-2w", "eval_delta": 0, "classification": "best",
        },
    ])

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["summary"]["average_centipawn_loss"] == 0


_ANY_ID = "00000000-0000-4000-8000-000000000000"


@pytest.mark.parametrize("cursor", [
    pytest.param("", id="empty"),
    pytest.param("not base64!", id="not-base64"),
    pytest.param("é", id="not-ascii"),
    *(
        pytest.param(base64.urlsafe_b64encode(raw).decode(), id=name)
        for name, raw in {
            "not-text": b"\xff\xfe",
            "no-id": b"2026-01-01T00:00:00+00:00",
            "bad-time": f"yesterday|{_ANY_ID}".encode(),
            "bad-id": b"2026-01-01T00:00:00+00:00|7",
            "no-zone": f"2026-01-01T00:00:00|{_ANY_ID}".encode(),
            "before-year-1-in-utc": f"0001-01-01T00:00:00+05:00|{_ANY_ID}".encode(),
        }.items()
    ),
])
def test_history_rejects_a_malformed_cursor(client, auth_headers, cursor):
    response = client.get(
        "/api/history", params={"cursor": cursor}, headers=auth_headers(user_id=123)
    )
    assert response.status_code == 422


def test_history_rejects_an_unknown_source(client, auth_headers):
    response = client.get("/api/history?source=chesscom", headers=auth_headers(user_id=123))
    assert response.status_code == 422


def test_history_limit_validation(client, auth_headers):
    response = client.get("/api/history?limit=0", headers=auth_headers(user_id=123))
    assert response.status_code == 422

    response = client.get("/api/history?limit=101", headers=auth_headers(user_id=123))
    assert response.status_code == 422


class _FakeRoots:
    """Minimal roots registry stub exposing get_root for chain walking."""

    def __init__(self, roots_by_key):
        self._roots = roots_by_key

    def get_root(self, opening_key):
        return self._roots.get(opening_key)


def _make_root(name):
    return OpeningRoot(
        opening_key="k",
        opening_name=name,
        opening_family=name,
        eco=None,
        depth=1,
        parent_keys=frozenset(),
        child_keys=frozenset(),
    )


def test_history_opening_name_populated_when_root_crossed(
    client, auth_headers, create_game_session
):
    session_id = create_game_session(user_id=123)
    _end_game(client, auth_headers, session_id)

    # A real FEN after 1. e4, so _normalize_opening_key yields a valid key.
    fen_after = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"
    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": fen_after, "eval_delta": 0, "classification": "best",
        },
    ])

    key = _normalize_opening_key(fen_after)
    fake = _FakeRoots({key: _make_root("King's Pawn Game")})

    with patch("app.api.history.get_opening_roots", return_value=fake):
        response = client.get("/api/history", headers=auth_headers(user_id=123))

    game = response.json()["games"][0]
    assert game["opening_name"] == "King's Pawn Game"


def test_history_opening_name_null_for_unknown_positions(
    client, auth_headers, create_game_session
):
    session_id = create_game_session(user_id=123)
    _end_game(client, auth_headers, session_id)
    _upload_moves(client, auth_headers, session_id, [
        {
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 0, "classification": "best",
        },
    ])

    fake = _FakeRoots({})
    with patch("app.api.history.get_opening_roots", return_value=fake):
        response = client.get("/api/history", headers=auth_headers(user_id=123))

    game = response.json()["games"][0]
    assert game["opening_name"] is None


def _convert_to_drill(db_session, session_id, rated_start_ply):
    from sqlalchemy import text

    db_session.execute(
        text("""
            UPDATE game_sessions
            SET session_mode = 'drill',
                drill_state = 'converted',
                is_rated = true,
                normal_started_at = started_at,
                converted_at = started_at,
                rated_start_ply = :rsp
            WHERE id = :sid
        """),
        {"sid": session_id, "rsp": rated_start_ply},
    )
    db_session.commit()


def test_history_converted_drill_summary_includes_drill_prefix(
    client, auth_headers, create_game_session, db_session
):
    # Amended drill policy (2026-06-01): a converted drill is one full normal game.
    # Player prefix classifications still count; CPL averages the player's moves only.
    session_id = create_game_session(user_id=123)
    _end_game(client, auth_headers, session_id)
    # ply boundary 2: move 1 (white+black) is drill-prefix, move 2 onward is normal.
    _convert_to_drill(db_session, session_id, rated_start_ply=2)

    _upload_moves(client, auth_headers, session_id, [
        {
            # Drill-prefix player blunder — must still be counted.
            "move_number": 1, "color": "white", "move_san": "e4",
            "fen_after": "fen-1w", "eval_delta": 200, "classification": "blunder",
        },
        {
            "move_number": 1, "color": "black", "move_san": "e5",
            "fen_after": "fen-1b", "eval_delta": 10, "classification": "good",
        },
        {
            # Normal-segment mistake.
            "move_number": 2, "color": "white", "move_san": "Nf3",
            "fen_after": "fen-2w", "eval_delta": 40, "classification": "mistake",
        },
    ])

    response = client.get("/api/history", headers=auth_headers(user_id=123))
    game = response.json()["games"][0]
    assert game["session_id"] == session_id
    assert game["summary"]["total_moves"] == 3
    assert game["summary"]["blunders"] == 1
    assert game["summary"]["mistakes"] == 1
    assert game["summary"]["average_centipawn_loss"] == round((200 + 40) / 2)
