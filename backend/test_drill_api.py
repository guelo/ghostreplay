from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import chess
import pytest

from conftest import TestingSessionLocal

import app.opening_evidence as opening_evidence
import app.opening_cache as oc
from app.fen import normalize_fen
from app.models import (
    AnalysisCache,
    Blunder,
    GameSession,
    OpeningScoreBatch,
    OpponentDecision,
    RatingHistory,
    SessionMove,
    UserOpeningScore,
)
from app.opening_baseline_scheduler import OpeningBaselineScheduler
from app.opening_cache import (
    capture_freshness_snapshot,
    current_evidence_seq,
    opening_score_inputs_fingerprint,
)
from app.opening_graph import OpeningGraph, OpeningGraphNode, get_opening_graph
from app.opening_roots import OpeningRoot, OpeningRoots, get_opening_roots
from app.opening_densify import routing_view
from app.opening_transposition_artifact import EMPTY_DENSIFIED_EDGES
from app.terminal_row_reconcile import OUTCOME_PREFIX_MISMATCH
from sql_capture import capture_statements, cursor_last_before_commit, no_cursor_bump

ROOT_FEN = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq -"
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq -"
E4_E5_FEN = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq -"


def _push_fen(board: chess.Board, uci: str) -> str:
    board.push(chess.Move.from_uci(uci))
    return " ".join(board.fen().split()[:4])


def _steering_graph() -> OpeningGraph:
    board = chess.Board()
    start = " ".join(board.fen().split()[:4])
    e4 = _push_fen(board, "e2e4")
    e5 = _push_fen(board, "e7e5")

    nodes = {
        start: OpeningGraphNode(start, "white"),
        e4: OpeningGraphNode(e4, "black"),
        e5: OpeningGraphNode(e5, "white"),
    }
    nodes[start].children["e2e4"] = e4
    nodes[e4].parents.add((start, "e2e4"))
    nodes[e4].children["e7e5"] = e5
    nodes[e5].parents.add((e4, "e7e5"))
    graph = OpeningGraph(nodes, start)
    graph.freeze()
    return graph


def _post_root_steering_graph() -> tuple[OpeningGraph, list[str]]:
    line = ["e2e4", "e7e5", "g1f3", "b8c6"]
    board = chess.Board()
    positions = [normalize_fen(board.fen())]
    nodes = {
        positions[0]: OpeningGraphNode(positions[0], "white"),
    }
    parent = positions[0]
    for uci in line:
        board.push_uci(uci)
        child = normalize_fen(board.fen())
        positions.append(child)
        nodes.setdefault(
            child,
            OpeningGraphNode(child, "white" if board.turn else "black"),
        )
        nodes[parent].children[uci] = child
        nodes[child].parents.add((parent, uci))
        parent = child
    graph = OpeningGraph(nodes, positions[0])
    graph.freeze()
    return graph, positions


def _roots() -> OpeningRoots:
    root = OpeningRoot(
        opening_key=ROOT_FEN,
        opening_name="King's Pawn Game",
        opening_family="King's Pawn Game",
        eco="B00",
        depth=1,
        parent_keys=frozenset(),
        child_keys=frozenset(),
    )
    return OpeningRoots({ROOT_FEN: root}, {ROOT_FEN: frozenset([ROOT_FEN])})


def _roots_for(root_fen: str) -> OpeningRoots:
    root = OpeningRoot(
        opening_key=root_fen,
        opening_name="Test Root",
        opening_family="Test Root",
        eco="T00",
        depth=1,
        parent_keys=frozenset(),
        child_keys=frozenset(),
    )
    return OpeningRoots({root_fen: root}, {root_fen: frozenset([root_fen])})


def _start_drill(client, auth_headers, *, user_id: int = 123, engine_elo: int = 1500):
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        return client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "black",
                "engine_elo": engine_elo,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )


def _seed_legacy_conversion(db_session, session):
    """Persist the historical rated shape without a live conversion action."""
    now = datetime.now(timezone.utc)
    session.drill_state = "converted"
    session.is_rated = True
    session.normal_started_at = now
    session.converted_at = now
    session.rated_start_ply = 0
    db_session.commit()


@pytest.mark.parametrize("drill_state", ["active", "root_reached", "failed"])
def test_drill_conversion_route_removed(client, auth_headers, db_session, drill_state):
    start = _start_drill(client, auth_headers)
    assert start.status_code == 201
    session_id = start.json()["session_id"]
    session = db_session.get(GameSession, uuid.UUID(session_id))
    session.drill_state = drill_state
    if drill_state == "failed":
        session.drill_terminal_reason = "accuracy"
    db_session.commit()
    seq_before = current_evidence_seq(db_session, 123, "black")

    response = client.post(
        f"/api/drills/{session_id}/continue",
        json={"current_ply": 0},
        headers=auth_headers(),
    )

    assert response.status_code == 404
    db_session.refresh(session)
    assert session.drill_state == drill_state
    assert session.status == "active"
    assert session.is_rated is False
    assert session.rated_start_ply is None
    assert session.normal_started_at is None
    assert session.converted_at is None
    assert current_evidence_seq(db_session, 123, "black") == seq_before
    assert db_session.query(RatingHistory).filter(RatingHistory.game_session_id == session.id).count() == 0


def test_drill_conversion_absent_from_openapi(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert "/api/drills/{session_id}/continue" not in schema["paths"]
    assert "DrillContinueRequest" not in schema["components"]["schemas"]


@pytest.mark.parametrize("engine_elo, status", [
    (-1, 422), (0, 422), (1, 201), (4000, 201), (4001, 422), (1_000_000, 422),
])
def test_start_drill_limits_engine_elo(client, auth_headers, db_session, engine_elo, status):
    assert _start_drill(client, auth_headers, engine_elo=engine_elo).status_code == status
    assert db_session.query(GameSession).count() == (status == 201)


def test_start_drill_persists_contract(client, auth_headers, db_session):
    response = _start_drill(client, auth_headers)

    assert response.status_code == 201
    data = response.json()
    assert data["mode"] == "drill"
    assert data["drill_state"] == "active"
    assert data["opening_key"] == ROOT_FEN
    assert data["opening_name"] == "King's Pawn Game"
    assert data["player_color"] == "black"
    assert data["engine_elo"] == 1500
    assert data["strictness"] == "standard"
    assert data["is_rated"] is False
    assert data["rated_start_ply"] is None
    assert data["move_line_revision"] == 0

    fetched = client.get(
        f"/api/drills/{data['session_id']}",
        headers=auth_headers(),
    )
    assert fetched.status_code == 200
    assert fetched.json()["move_line_revision"] == 0

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(data["session_id"])).one()
    assert session.session_mode == "drill"
    assert session.drill_state == "active"
    assert session.drill_opening_key == ROOT_FEN
    assert session.drill_strictness == "standard"
    assert session.is_rated is False


def test_start_drill_unknown_opening_returns_404(client, auth_headers):
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        response = client.post(
            "/api/drills/start",
            json={
                "opening_key": "missing",
                "player_color": "black",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Unknown opening root"


def test_route_check_marks_root_reached_by_user_move(client, auth_headers, db_session):
    graph = _steering_graph()
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(ROOT_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]
        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "root_reached"
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"


def test_route_check_fails_only_when_no_path_remains(client, auth_headers, db_session):
    graph = _steering_graph()
    d4_fen = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq -"
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": E4_E5_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]
        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": d4_fen,
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "failed"
    assert data["failure"]["correction_fen"] == START_FEN
    assert [suggestion["uci"] for suggestion in data["suggestions"]] == ["e2e4"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "failed"


def test_next_opponent_move_steers_active_drill_without_transitioning(
    client,
    auth_headers,
    db_session,
):
    """Serving the root-reaching route move is NOT a transition.

    The response says ``root_pending``; drill state only advances once the client
    confirms the position it actually applied.
    """
    graph = _steering_graph()
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(ROOT_FEN)),
        patch("app.api.game.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "black",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]
        response = client.post(
            "/api/game/next-opponent-move",
            json={"session_id": session_id, "fen": START_FEN, "moves": []},
            headers=auth_headers(),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "ghost"
    assert data["decision_source"] == "ghost_path"
    assert data["move"] == {"uci": "e2e4", "san": "e4"}
    assert data["target_blunder_id"] is None
    assert data["drill_route"]["status"] == "root_pending"
    assert data["drill_route"]["reaches_root"] is True
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "active"
    assert session.drill_root_reached_ply is None


def test_next_opponent_move_steers_post_root_then_falls_back_at_boundary(
    client,
    auth_headers,
    db_session,
):
    """Registered root-reached drills steer every live opponent node and replay durably."""
    from app.opponent_move_controller import ControllerMove

    graph, positions = _post_root_steering_graph()
    with patch("app.api.drills.get_opening_roots", return_value=_roots_for(ROOT_FEN)):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
    assert start.status_code == 201
    session_id = uuid.UUID(start.json()["session_id"])
    session = db_session.get(GameSession, session_id)
    session.drill_state = "root_reached"
    session.drill_root_reached_ply = 1
    db_session.commit()

    first_payload = {
        "session_id": str(session_id),
        "fen": positions[1],
        "moves": ["e2e4"],
    }
    with (
        patch("app.api.game.get_opening_graph", return_value=graph),
        patch("app.opponent_move_controller.choose_move") as mock_maia,
    ):
        first = client.post(
            "/api/game/next-opponent-move",
            json=first_payload,
            headers=auth_headers(),
        )
        replay = client.post(
            "/api/game/next-opponent-move",
            json=first_payload,
            headers=auth_headers(),
        )
        later = client.post(
            "/api/game/next-opponent-move",
            json={
                "session_id": str(session_id),
                "fen": positions[3],
                "moves": ["e2e4", "e7e5", "g1f3"],
            },
            headers=auth_headers(),
        )
        mock_maia.assert_not_called()

    assert first.status_code == 200
    first_body = first.json()
    assert first_body["mode"] == "ghost"
    assert first_body["decision_source"] == "ghost_path"
    assert first_body["move"] == {"uci": "e7e5", "san": "e5"}
    assert first_body["target_blunder_id"] is None
    assert first_body["target_blunder_srs"] is None
    assert first_body["target_fen"] is None
    assert first_body["drill_route"] is None
    assert first_body["decision_id"] is not None
    assert replay.json() == first_body

    assert later.status_code == 200
    assert later.json()["move"] == {"uci": "b8c6", "san": "Nc6"}

    decisions = (
        db_session.query(OpponentDecision)
        .filter(OpponentDecision.session_id == session_id)
        .order_by(OpponentDecision.ply_before)
        .all()
    )
    assert len(decisions) == 2
    assert decisions[0].resulting_fen == positions[2]
    assert decisions[1].resulting_fen == positions[4]

    boundary_board = chess.Board(f"{positions[4]} 0 1")
    boundary_board.push_uci("f1b5")
    boundary_fen = normalize_fen(boundary_board.fen())
    fallback = ControllerMove(uci="a7a6", san="a6", method="maia3_local")
    with (
        patch("app.api.game.get_opening_graph", return_value=graph),
        patch("app.opponent_move_controller.choose_move", return_value=fallback) as mock_maia,
    ):
        outside = client.post(
            "/api/game/next-opponent-move",
            json={
                "session_id": str(session_id),
                "fen": boundary_fen,
                "moves": ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"],
            },
            headers=auth_headers(),
        )

    assert outside.status_code == 200
    assert outside.json()["mode"] == "engine"
    assert outside.json()["move"] == {"uci": "a7a6", "san": "a6"}
    mock_maia.assert_called_once()


def test_post_root_steering_preserves_compatible_ghost_metadata(
    client,
    auth_headers,
    db_session,
):
    """A lower-priority compatible Ghost wins over a higher-priority off-tier path."""
    from app.fen import fen_hash
    from app.models import Move, Position

    user_id = 123
    graph, positions = _post_root_steering_graph()
    with patch("app.api.drills.get_opening_roots", return_value=_roots_for(ROOT_FEN)):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
                "route_mode": "prefer_line",
                "line": ["e2e4"],
            },
            headers=auth_headers(user_id=user_id),
        )
    session_id = uuid.UUID(start.json()["session_id"])
    session = db_session.get(GameSession, session_id)
    session.drill_state = "root_reached"
    session.drill_root_reached_ply = 1

    parent = Position(
        user_id=user_id,
        fen_hash=fen_hash(positions[1]),
        fen_raw=positions[1],
        active_color="black",
    )
    db_session.add(parent)
    db_session.flush()
    now = datetime.now(timezone.utc)
    seeded: dict[str, Blunder] = {}
    for move_san, uci, loss in (
        ("e7-e5", "e7e5", 100),
        ("c5", "c7c5", 900),
    ):
        board = chess.Board(f"{positions[1]} 0 1")
        board.push_uci(uci)
        child_fen = normalize_fen(board.fen())
        child = Position(
            user_id=user_id,
            fen_hash=fen_hash(child_fen),
            fen_raw=child_fen,
            active_color="white",
        )
        db_session.add(child)
        db_session.flush()
        db_session.add(
            Move(
                from_position_id=parent.id,
                move_san=move_san,
                to_position_id=child.id,
            )
        )
        blunder = Blunder(
            user_id=user_id,
            position_id=child.id,
            bad_move_san="bad",
            best_move_san="good",
            eval_loss_cp=loss,
            created_at=now - timedelta(hours=8),
        )
        db_session.add(blunder)
        seeded[move_san] = blunder
    db_session.commit()

    with (
        patch("app.api.game.get_opening_graph", return_value=graph),
        patch("app.opponent_move_controller.choose_move") as mock_maia,
    ):
        response = client.post(
            "/api/game/next-opponent-move",
            json={
                "session_id": str(session_id),
                "fen": positions[1],
                "moves": ["e2e4"],
            },
            headers=auth_headers(user_id=user_id),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["move"] == {"uci": "e7e5", "san": "e7-e5"}
    assert body["target_blunder_id"] == seeded["e7-e5"].id
    assert body["target_blunder_srs"] is not None
    mock_maia.assert_not_called()


def test_converted_drill_next_opponent_move_uses_ghost_srs_metadata(
    client,
    auth_headers,
    create_game_session,
    db_session,
):
    user_id = 123
    source_session_id = create_game_session(user_id=user_id, player_color="white")
    fen_before_blunder = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"

    blunder_response = client.post(
        "/api/blunder",
        json={
            "session_id": source_session_id,
            "pgn": "1. e4 e5 2. Qh5",
            "fen": fen_before_blunder,
            "user_move": "Qh5",
            "best_move": "Nf3",
            "eval_before": 50,
            "eval_after": -100,
        },
        headers=auth_headers(user_id=user_id),
    )
    assert blunder_response.status_code == 201
    blunder_id = blunder_response.json()["blunder_id"]
    blunder = db_session.get(Blunder, blunder_id)
    blunder.created_at = datetime.now(timezone.utc) - timedelta(hours=5)
    db_session.commit()

    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )
    assert start.status_code == 201
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    now = datetime.now(timezone.utc)
    session.drill_state = "converted"
    session.is_rated = True
    session.rated_start_ply = 1
    session.normal_started_at = now
    session.converted_at = now
    db_session.commit()

    response = client.post(
        "/api/game/next-opponent-move",
        json={
            "session_id": session_id,
            "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
            "moves": ["e2e4"],
        },
        headers=auth_headers(user_id=user_id),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "ghost"
    assert data["decision_source"] == "ghost_path"
    assert data["move"] == {"uci": "e7e5", "san": "e5"}
    assert data["target_blunder_id"] == blunder_id
    assert data["target_blunder_srs"]["pass_streak"] == 0


def test_converted_drill_next_opponent_move_uses_backend_engine_fallback(
    client,
    auth_headers,
    db_session,
):
    from app.opponent_move_controller import ControllerMove

    user_id = 123
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )
    assert start.status_code == 201
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    now = datetime.now(timezone.utc)
    session.drill_state = "converted"
    session.is_rated = True
    session.rated_start_ply = 1
    session.normal_started_at = now
    session.converted_at = now
    db_session.commit()

    fake_move = ControllerMove(uci="e7e5", san="e5", method="maia3_local")
    with patch("app.opponent_move_controller.choose_move", return_value=fake_move):
        response = client.post(
            "/api/game/next-opponent-move",
            json={
                "session_id": session_id,
                "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
                "moves": ["e2e4"],
            },
            headers=auth_headers(user_id=user_id),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "engine"
    assert data["decision_source"] == "backend_engine"
    assert data["move"] == {"uci": "e7e5", "san": "e5"}
    assert data["target_blunder_id"] is None


def test_fail_drill_accepts_accuracy_only_from_root_reached(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()

    observed = []

    def observe_delta(db, terminal):
        with TestingSessionLocal() as observer:
            durable = observer.get(GameSession, terminal.id)
            observed.append(
                (
                    durable.status,
                    durable.drill_state,
                    durable.drill_terminal_reason,
                )
            )
        return []

    with patch(
        "app.api.drills.compute_opening_score_delta", side_effect=observe_delta
    ):
        response = client.post(
            f"/api/drills/{session_id}/fail",
            json={"terminal_reason": "accuracy"},
            headers=auth_headers(),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["drill_state"] == "failed"
    assert data["terminal_reason"] == "accuracy"

    db_session.refresh(session)
    assert session.drill_state == "failed"
    assert session.drill_terminal_reason == "accuracy"
    assert session.terminal_line_reconciled is False
    assert observed == [("active", "failed", "accuracy")]


def test_fail_drill_discards_move_rows_when_line_revision_is_unknown(
    client, auth_headers, db_session
):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    session_uuid = uuid.UUID(session_id)
    session = db_session.get(GameSession, session_uuid)
    session.drill_state = "root_reached"

    board = chess.Board()
    fen_before = board.fen()
    board.push_san("e4")
    db_session.add(
        SessionMove(
            session_id=session_uuid,
            move_number=1,
            color="white",
            move_san="e4",
            fen_before=fen_before,
            fen_after=board.fen(),
            segment="drill",
        )
    )
    db_session.commit()

    with patch("app.api.drills.compute_opening_score_delta", return_value=[]):
        response = client.post(
            f"/api/drills/{session_id}/fail",
            json={
                "terminal_reason": "accuracy",
                "line_revision": None,
                "discard_move_evidence": True,
            },
            headers=auth_headers(),
        )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    session = db_session.get(GameSession, session_uuid)
    assert session.drill_state == "failed"
    assert session.move_line_revision == 1
    assert session.terminal_line_reconciled is False
    assert (
        db_session.query(SessionMove)
        .filter(SessionMove.session_id == session_uuid)
        .count()
        == 0
    )


def test_natural_end_discards_move_rows_when_line_revision_is_unknown(
    client, auth_headers, db_session
):
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session_uuid = uuid.UUID(session_id)

    board = chess.Board()
    fen_before = board.fen()
    board.push_san("e4")
    db_session.add(
        SessionMove(
            session_id=session_uuid,
            move_number=1,
            color="white",
            move_san="e4",
            fen_before=fen_before,
            fen_after=board.fen(),
            segment="drill",
        )
    )
    db_session.commit()

    with patch("app.api.drills.compute_opening_score_delta", return_value=[]):
        response = client.post(
            f"/api/drills/{session_id}/natural-end",
            json={
                "result": "draw",
                "pgn": "1. e4 *",
                "line_revision": None,
                "discard_move_evidence": True,
            },
            headers=auth_headers(),
        )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    session = db_session.get(GameSession, session_uuid)
    assert session.status == "ended"
    assert session.move_line_revision == 1
    assert session.terminal_line_reconciled is False
    assert (
        db_session.query(SessionMove)
        .filter(SessionMove.session_id == session_uuid)
        .count()
        == 0
    )


def test_fail_drill_rejects_active_and_non_accuracy_reason(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]

    active = client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "accuracy"},
        headers=auth_headers(),
    )
    assert active.status_code == 400

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()
    bad_reason = client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "off_route"},
        headers=auth_headers(),
    )
    assert bad_reason.status_code == 422


def test_converted_drill_game_end_submits_delta_after_durable_transition(
    client, auth_headers, db_session
):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    session_uuid = uuid.UUID(session_id)
    session = db_session.get(GameSession, session_uuid)
    _seed_legacy_conversion(db_session, session)

    observed = []

    def observe_delta(db, terminal):
        with TestingSessionLocal() as observer:
            durable = observer.get(GameSession, terminal.id)
            observed.append(
                (
                    durable.session_mode,
                    durable.drill_state,
                    durable.status,
                    durable.result,
                )
            )
        return []

    terminal_kinds = []

    def observe_terminal(session, terminal_kind):
        assert session.status == "active"
        assert session.drill_state == "converted"
        terminal_kinds.append(terminal_kind.value)
        return {"terminal_kind": terminal_kind.value}

    with (
        patch("app.api.game.compute_opening_score_delta", side_effect=observe_delta),
        patch("app.api.game.terminal_baseline_observation", side_effect=observe_terminal),
    ):
        ended = client.post(
            "/api/game/end",
            json={
                "session_id": session_id,
                "result": "draw",
                "pgn": "1. e4 e5",
                "is_rated": True,
            },
            headers=auth_headers(),
        )

    assert ended.status_code == 200, ended.text
    assert observed == [("drill", "converted", "ended", "draw")]
    assert terminal_kinds == ["converted_drill_end"]


def test_natural_end_marks_session_failed(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]

    observed = []

    def observe_delta(db, terminal):
        with TestingSessionLocal() as observer:
            durable = observer.get(GameSession, terminal.id)
            observed.append(
                (
                    durable.status,
                    durable.drill_state,
                    durable.drill_terminal_reason,
                )
            )
        return []

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch(
            "app.api.drills.compute_opening_score_delta",
            side_effect=observe_delta,
        ),
    ):
        response = client.post(
            f"/api/drills/{session_id}/natural-end",
            json={"result": "checkmate_loss", "pgn": "1. e4 e5"},
            headers=auth_headers(),
        )
    assert response.status_code == 200
    data = response.json()
    assert data["drill_state"] == "failed"
    assert data["terminal_reason"] == "natural_end"
    assert data["is_rated"] is False

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "failed"
    assert session.drill_terminal_reason == "natural_end"
    assert session.status == "ended"
    assert session.result == "checkmate_loss"
    assert session.ended_at is not None
    assert session.is_rated is False
    assert db_session.query(RatingHistory).filter(RatingHistory.game_session_id == session.id).count() == 0
    assert observed == [("ended", "failed", "natural_end")]


def test_drill_terminal_events_attach_observation_from_preterminal_state(
    client, auth_headers, db_session
):
    fail_id = _start_drill(client, auth_headers).json()["session_id"]
    fail_session = db_session.get(GameSession, uuid.UUID(fail_id))
    fail_session.drill_state = "root_reached"
    db_session.commit()
    natural_id = _start_drill(client, auth_headers).json()["session_id"]
    observed = []
    captured = []

    def observe_terminal(session, terminal_kind):
        observed.append((session.status, session.drill_state, terminal_kind.value))
        return {"opening_baseline_state": "missing_with_watermark",
                "terminal_kind": terminal_kind.value}

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch("app.api.drills.compute_opening_score_delta", return_value=[]),
        patch("app.api.drills.terminal_baseline_observation", side_effect=observe_terminal),
        patch("app.api.drills.capture", side_effect=lambda *args: captured.append(args)),
    ):
        failed = client.post(
            f"/api/drills/{fail_id}/fail", json={"terminal_reason": "accuracy"},
            headers=auth_headers(),
        )
        natural = client.post(
            f"/api/drills/{natural_id}/natural-end",
            json={"result": "draw", "pgn": "1. e4 e5"}, headers=auth_headers(),
        )

    assert failed.status_code == 200, failed.text
    assert natural.status_code == 200, natural.text
    assert observed == [
        ("active", "root_reached", "drill_accuracy_fail"),
        ("active", "active", "drill_natural_end"),
    ]
    events = {event_name: properties for _, event_name, properties in captured
              if event_name in {"drill_failed", "drill_natural_end"}}
    assert events["drill_failed"]["terminal_kind"] == "drill_accuracy_fail"
    assert events["drill_natural_end"]["terminal_kind"] == "drill_natural_end"
    assert all(event["opening_baseline_state"] == "missing_with_watermark"
               for event in events.values())


def test_natural_end_reconciles_a_lost_final_upload_before_evidence(
    client, auth_headers, db_session
):
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session_uuid = uuid.UUID(session_id)
    board = chess.Board()
    fen_before = board.fen()
    board.push_san("e4")
    db_session.add(
        SessionMove(
            session_id=session_uuid,
            move_number=1,
            color="white",
            move_san="e4",
            fen_before=fen_before,
            fen_after=board.fen(),
            segment="drill",
        )
    )
    db_session.commit()

    with (
        patch("app.api.drills.compute_opening_score_delta", return_value=[]),
        patch("app.opening_score_scheduler.request_recompute"),
    ):
        response = client.post(
            f"/api/drills/{session_id}/natural-end",
            json={"result": "draw", "pgn": "1. e4 e5 2. Nf3 *"},
            headers=auth_headers(),
        )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    rows = (
        db_session.query(SessionMove)
        .filter(SessionMove.session_id == session_uuid)
        .order_by(SessionMove.move_number, SessionMove.color.desc())
        .all()
    )
    assert [(row.move_number, row.color, row.move_san) for row in rows] == [
        (1, "white", "e4"),
        (1, "black", "e5"),
        (2, "white", "Nf3"),
    ]
    assert rows[1].eval_cp is None
    assert rows[2].eval_cp is None
    ended = db_session.get(GameSession, session_uuid)
    assert ended.derived_tail_rows == 2
    assert ended.terminal_line_reconciled is True


def test_natural_end_contradictory_rows_are_excluded_from_fresh_evidence(
    client, auth_headers, db_session
):
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session_uuid = uuid.UUID(session_id)
    board = chess.Board()
    fen_before = board.fen()
    board.push_san("e4")
    db_session.add(
        SessionMove(
            session_id=session_uuid,
            move_number=1,
            color="white",
            move_san="e4",
            fen_before=fen_before,
            fen_after=board.fen(),
            segment="drill",
        )
    )
    db_session.commit()

    observed = []

    def observe_delta(db, terminal):
        overlay = opening_evidence.EvidenceOverlay(
            user_id=terminal.user_id,
            player_color=terminal.player_color,
        )
        moves = opening_evidence._build_move_rows(
            db,
            terminal.user_id,
            terminal.player_color,
            overlay,
        )
        observed.append(
            (
                terminal.terminal_line_reconciled,
                overlay.excluded_sessions,
                len(moves),
            )
        )
        return []

    captured = []
    with (
        patch(
            "app.api.drills.compute_opening_score_delta",
            side_effect=observe_delta,
        ),
        patch(
            "app.api.drills.capture",
            side_effect=lambda *args: captured.append(args),
        ),
    ):
        response = client.post(
            f"/api/drills/{session_id}/natural-end",
            json={"result": "draw", "pgn": "1. d4 d5 *"},
            headers=auth_headers(),
        )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    ended = db_session.get(GameSession, session_uuid)
    assert ended.terminal_line_reconciled is True
    rows = (
        db_session.query(SessionMove)
        .filter(SessionMove.session_id == session_uuid)
        .all()
    )
    assert [row.move_san for row in rows] == ["e4"]
    assert observed == [(True, 1, 0)]
    natural_end_events = [event for event in captured if event[1] == "drill_natural_end"]
    assert len(natural_end_events) == 1
    assert natural_end_events[0][2]["row_reconcile_outcome"] == OUTCOME_PREFIX_MISMATCH


def test_unconverted_drill_rejects_game_end_and_stays_unrated(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]

    response = client.post(
        "/api/game/end",
        json={
            "session_id": session_id,
            "result": "checkmate_win",
            "pgn": "1. e4 e5",
            "is_rated": True,
        },
        headers=auth_headers(),
    )

    assert response.status_code == 400
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.status == "active"
    assert session.is_rated is False
    assert db_session.query(RatingHistory).filter(RatingHistory.game_session_id == session.id).count() == 0


def test_converted_drill_ignores_request_is_rated_false(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    _seed_legacy_conversion(db_session, session)

    ended = client.post(
        "/api/game/end",
        json={
            "session_id": session_id,
            "result": "checkmate_win",
            "pgn": "1. e4 e5",
            "is_rated": False,
        },
        headers=auth_headers(),
    )

    assert ended.status_code == 200
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.is_rated is True
    assert db_session.query(RatingHistory).filter(RatingHistory.game_session_id == session.id).count() == 1


def test_converted_drill_abandon_preserves_rated_session_without_rating_history(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    _seed_legacy_conversion(db_session, session)

    ended = client.post(
        "/api/game/end",
        json={
            "session_id": session_id,
            "result": "abandon",
            "pgn": "1. e4 e5",
            "is_rated": False,
        },
        headers=auth_headers(),
    )

    assert ended.status_code == 200
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.is_rated is True
    assert session.result == "abandon"
    assert db_session.query(RatingHistory).filter(RatingHistory.game_session_id == session.id).count() == 0


def test_abandoned_drill_hidden_from_history_stats_and_analysis(client, auth_headers, db_session):
    start = _start_drill(client, auth_headers)
    session_id = start.json()["session_id"]
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        abandoned = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert abandoned.status_code == 200

    assert client.get("/api/history", headers=auth_headers()).json()["games"] == []
    assert client.get("/api/stats/summary", headers=auth_headers()).json()["games"]["played"] == 0
    assert client.get(f"/api/session/{session_id}/analysis", headers=auth_headers()).status_code == 404

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.result == "drill_abandon"
    assert session.is_rated is False


def test_failed_then_abandoned_drill_is_hidden_too(client, auth_headers, db_session):
    """Hiding keys on the visibility guard (session_mode='normal' OR
    drill_state='converted'), never on drill_state == 'abandoned' — so preserving
    'failed' across abandon (g-drill-failed-overwrite) leaks nothing."""
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()
    client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "accuracy"},
        headers=auth_headers(),
    )
    abandoned = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert abandoned.status_code == 200
    assert abandoned.json()["drill_state"] == "failed"

    assert client.get("/api/history", headers=auth_headers()).json()["games"] == []
    assert client.get("/api/stats/summary", headers=auth_headers()).json()["games"]["played"] == 0
    assert client.get(f"/api/session/{session_id}/analysis", headers=auth_headers()).status_code == 404


# ---------------------------------------------------------------------------
# strictness_cp tests
# ---------------------------------------------------------------------------

D4_FEN = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq -"


def _start_drill_cp(client, auth_headers, strictness_cp: int, *, root_fen: str = ROOT_FEN, user_id: int = 123):
    with patch("app.api.drills.get_opening_roots", return_value=_roots_for(root_fen)):
        return client.post(
            "/api/drills/start",
            json={
                "opening_key": root_fen,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
                "strictness_cp": strictness_cp,
            },
            headers=auth_headers(user_id=user_id),
        )


def _seed_cache(db_session, fen_before: str, move_uci: str, *, eval_delta: int | None, played_eval: int | None = None, best_eval: int | None = None) -> None:
    entry = AnalysisCache(
        fen_before=fen_before,
        move_uci=move_uci,
        move_san="x",
        eval_delta=eval_delta,
        played_eval=played_eval,
        best_eval=best_eval,
    )
    db_session.add(entry)
    db_session.commit()


def test_start_drill_persists_strictness_cp(client, auth_headers, db_session):
    response = _start_drill_cp(client, auth_headers, strictness_cp=10)
    assert response.status_code == 201
    data = response.json()
    assert data["strictness_cp"] == 10

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(data["session_id"])).one()
    assert session.drill_strictness_cp == 10


def test_start_drill_null_strictness_cp_persists(client, auth_headers, db_session):
    # No strictness_cp passed → null in DB, null in response
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        response = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "black",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
    assert response.status_code == 201
    data = response.json()
    assert data["strictness_cp"] is None

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(data["session_id"])).one()
    assert session.drill_strictness_cp is None


def test_route_check_ignores_accuracy_before_root(client, auth_headers, db_session):
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=30)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=15, root_fen=E4_E5_FEN)
        assert start.status_code == 201
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "on_route"
    assert data["failure"] is None

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "active"
    assert session.drill_terminal_reason is None


def test_session_move_upload_does_not_stop_active_drill_for_accuracy(client, auth_headers, db_session):
    start = _start_drill_cp(client, auth_headers, strictness_cp=15, root_fen=E4_E5_FEN)
    assert start.status_code == 201
    session_id = start.json()["session_id"]

    response = client.post(
        f"/api/session/{session_id}/moves",
        json={
            "moves": [
                {
                    "move_number": 1,
                    "color": "white",
                    "move_san": "e4",
                    "fen_after": ROOT_FEN,
                    "eval_cp": 20,
                    "eval_mate": None,
                    "best_move_san": "d4",
                    "best_move_eval_cp": 50,
                    "eval_delta": 30,
                    "classification": "mistake",
                    "fen_before": START_FEN,
                    "move_uci": "e2e4",
                    "best_move_uci": "d2d4",
                    "decision_source": None,
                    "target_blunder_id": None,
                }
            ]
        },
        headers=auth_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["moves_inserted"] == 1
    assert data["drill_state"] == "active"
    assert data.get("drill_terminal_reason") is None

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "active"
    assert session.drill_terminal_reason is None


def test_session_move_upload_ignores_opponent_accuracy_for_active_drill(client, auth_headers, db_session):
    start = _start_drill_cp(client, auth_headers, strictness_cp=15, root_fen=E4_E5_FEN)
    assert start.status_code == 201
    session_id = start.json()["session_id"]

    response = client.post(
        f"/api/session/{session_id}/moves",
        json={
            "moves": [
                {
                    "move_number": 1,
                    "color": "black",
                    "move_san": "e5",
                    "fen_after": E4_E5_FEN,
                    "eval_cp": -20,
                    "eval_mate": None,
                    "best_move_san": "c5",
                    "best_move_eval_cp": 50,
                    "eval_delta": 80,
                    "classification": "blunder",
                    "fen_before": ROOT_FEN,
                    "move_uci": "e7e5",
                    "best_move_uci": "c7c5",
                    "decision_source": "backend_engine",
                    "target_blunder_id": None,
                }
            ]
        },
        headers=auth_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["drill_state"] == "active"
    assert data.get("drill_terminal_reason") is None

    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "active"
    assert session.drill_terminal_reason is None


def test_route_check_accuracy_failure_before_root_reached(client, auth_headers, db_session):
    # Target-reaching pre-root moves start the drill even when cached eval is over threshold.
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=20)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(ROOT_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=10, root_fen=ROOT_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "root_reached"
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"
    assert session.drill_terminal_reason is None


def test_route_check_cache_miss_best_effort_pass(client, auth_headers, db_session):
    # No cache entry → fall through to route check → on_route
    graph = _steering_graph()

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=0, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"


def test_route_check_tier_fallback_strict_does_not_fail_preroot(client, auth_headers, db_session):
    # Without strictness_cp, strict tier threshold would be 15, but pre-root
    # accuracy is no longer a terminal route-check condition.
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=20)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        with patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)):
            start = client.post(
                "/api/drills/start",
                json={
                    "opening_key": E4_E5_FEN,
                    "player_color": "white",
                    "engine_elo": 1500,
                    "strictness": "strict",
                },
                headers=auth_headers(),
            )
        assert start.status_code == 201
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"
    assert data["failure"] is None


def test_route_check_onthefly_eval_both_evals_present_does_not_fail_preroot(client, auth_headers, db_session):
    # eval_delta=None, played_eval=100, best_eval=130 (white to move -> delta=30),
    # but route-check no longer performs accuracy failure before the root.
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=None, played_eval=100, best_eval=130)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=20, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"
    assert data["failure"] is None


def test_route_check_onthefly_eval_null_fallthrough_both_null(client, auth_headers, db_session):
    # Both played_eval and best_eval null → mate position → best-effort pass
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=None, played_eval=None, best_eval=None)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=0, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"


def test_route_check_onthefly_eval_null_fallthrough_asymmetric(client, auth_headers, db_session):
    # played_eval present, best_eval null → cannot compute delta → best-effort pass
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=None, played_eval=50, best_eval=None)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=0, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"


def test_route_check_suggestion_filtering_threshold_keeps_passing_move(client, auth_headers, db_session):
    # Off-route failure; suggestion e2e4 has delta=5 (passes threshold=20), is returned
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=5)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=20, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": D4_FEN,
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "failed"
    suggestion_ucis = [s["uci"] for s in data["suggestions"]]
    assert suggestion_ucis == ["e2e4"]


def test_route_check_suggestion_filtering_all_exceed_returns_unfiltered(client, auth_headers, db_session):
    # Off-route failure; only suggestion e2e4 has delta=60 (exceeds threshold=20)
    # All suggestions exceed → unfiltered fallback → e2e4 still returned
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=60)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=20, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": D4_FEN,
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "failed"
    suggestion_ucis = [s["uci"] for s in data["suggestions"]]
    assert suggestion_ucis == ["e2e4"]


def test_route_check_preroot_accuracy_does_not_populate_failure(client, auth_headers, db_session):
    graph = _steering_graph()
    _seed_cache(db_session, START_FEN, "e2e4", eval_delta=30)

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=15, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ROOT_FEN,
                "previous_fen": START_FEN,
                "played_uci": "e2e4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "on_route"
    assert data["failure"] is None


def test_route_check_off_route_failure_has_off_route_reason(client, auth_headers, db_session):
    graph = _steering_graph()
    captured = []

    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
        patch("app.api.drills.compute_opening_score_delta") as delta,
        patch("app.api.drills.terminal_baseline_observation") as terminal_observation,
        patch("app.api.drills.capture", side_effect=lambda *args: captured.append(args)),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=50, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]

        response = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": D4_FEN,
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    data = response.json()
    assert data["status"] == "failed"
    assert data["failure"]["reason"] == "off_route"
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_terminal_reason == "off_route"
    delta.assert_not_called()
    terminal_observation.assert_not_called()
    failed_event = next(event for event in captured if event[1] == "drill_failed")
    assert "opening_baseline_state" not in failed_event[2]
    assert "terminal_kind" not in failed_event[2]


def test_unconverted_drill_records_automatic_blunder(client, auth_headers, db_session):
    """Amended drill policy (2026-06-01): unconverted drill flows (e.g. strictness
    failures) record blunders through regular logic — no unconverted-drill 400."""
    user_id = 123
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    # Still an unconverted drill.
    assert session.drill_state == "active"

    response = client.post(
        "/api/blunder",
        json={
            "session_id": session_id,
            "pgn": "1. e4 e5 2. Qh5",
            "fen": "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
            "user_move": "Qh5",
            "best_move": "Nf3",
            "eval_before": 50,
            "eval_after": -100,
        },
        headers=auth_headers(user_id=user_id),
    )

    assert response.status_code == 201
    blunder_id = response.json()["blunder_id"]
    assert blunder_id is not None
    assert db_session.get(Blunder, blunder_id) is not None


def test_strictness_failure_records_blunder_then_marks_failed(client, auth_headers, db_session):
    """Amended drill policy (2026-06-01): strictness-failure evidence and lifecycle
    marking are DECOUPLED. The regular evidence path records the Blunder/SRS item
    via POST /api/blunder (the unconverted-drill 400 was removed), and only then
    does POST /api/drills/{id}/fail mark drill_state='failed' / reason='accuracy'.
    """
    user_id = 123
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )
    session_id = start.json()["session_id"]
    # Drill has reached the root; a failing move is now being analysed.
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()

    # 1. The failing move's blunder is captured through regular logic.
    blunder_resp = client.post(
        "/api/blunder",
        json={
            "session_id": session_id,
            "pgn": "1. e4 e5 2. Qh5",
            "fen": "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
            "user_move": "Qh5",
            "best_move": "Nf3",
            "eval_before": 50,
            "eval_after": -100,
        },
        headers=auth_headers(user_id=user_id),
    )
    assert blunder_resp.status_code == 201
    blunder_id = blunder_resp.json()["blunder_id"]
    assert blunder_id is not None
    assert db_session.get(Blunder, blunder_id) is not None

    # 2. Lifecycle marking happens separately and does not erase the evidence.
    fail_resp = client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "accuracy"},
        headers=auth_headers(user_id=user_id),
    )
    assert fail_resp.status_code == 200
    db_session.refresh(session)
    assert session.drill_state == "failed"
    assert session.drill_terminal_reason == "accuracy"
    # Blunder/SRS evidence survives the failure marking.
    assert db_session.get(Blunder, blunder_id) is not None


# ---------------------------------------------------------------------------
# transposition reaching target root
# ---------------------------------------------------------------------------

# A clean two-ply transposition: 1.d4 d5 2.Nf3 and 1.Nf3 d5 2.d4 reach the
# same position (black to move). The target root therefore has two parents,
# and either move order must be recognised as on-route and reach the root.
TRANSPOSE_TARGET_FEN = "rnbqkbnr/ppp1pppp/8/3p4/3P4/5N2/PPP1PPPP/RNBQKB1R b KQkq -"
_D4_FEN = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq -"
_D4_D5_FEN = "rnbqkbnr/ppp1pppp/8/3p4/3P4/8/PPP1PPPP/RNBQKBNR w KQkq -"
_NF3_FEN = "rnbqkbnr/pppppppp/8/8/8/5N2/PPPPPPPP/RNBQKB1R b KQkq -"
_NF3_D5_FEN = "rnbqkbnr/ppp1pppp/8/3p4/8/5N2/PPPPPPPP/RNBQKB1R w KQkq -"


def _transposition_graph() -> OpeningGraph:
    nodes = {
        START_FEN: OpeningGraphNode(START_FEN, "white"),
        _D4_FEN: OpeningGraphNode(_D4_FEN, "black"),
        _D4_D5_FEN: OpeningGraphNode(_D4_D5_FEN, "white"),
        _NF3_FEN: OpeningGraphNode(_NF3_FEN, "black"),
        _NF3_D5_FEN: OpeningGraphNode(_NF3_D5_FEN, "white"),
        TRANSPOSE_TARGET_FEN: OpeningGraphNode(TRANSPOSE_TARGET_FEN, "black"),
    }
    # Order A: 1.d4 d5 2.Nf3
    nodes[START_FEN].children["d2d4"] = _D4_FEN
    nodes[_D4_FEN].parents.add((START_FEN, "d2d4"))
    nodes[_D4_FEN].children["d7d5"] = _D4_D5_FEN
    nodes[_D4_D5_FEN].parents.add((_D4_FEN, "d7d5"))
    nodes[_D4_D5_FEN].children["g1f3"] = TRANSPOSE_TARGET_FEN
    nodes[TRANSPOSE_TARGET_FEN].parents.add((_D4_D5_FEN, "g1f3"))
    # Order B: 1.Nf3 d5 2.d4 (transposes into the same target)
    nodes[START_FEN].children["g1f3"] = _NF3_FEN
    nodes[_NF3_FEN].parents.add((START_FEN, "g1f3"))
    nodes[_NF3_FEN].children["d7d5"] = _NF3_D5_FEN
    nodes[_NF3_D5_FEN].parents.add((_NF3_FEN, "d7d5"))
    nodes[_NF3_D5_FEN].children["d2d4"] = TRANSPOSE_TARGET_FEN
    nodes[TRANSPOSE_TARGET_FEN].parents.add((_NF3_D5_FEN, "d2d4"))

    graph = OpeningGraph(nodes, START_FEN)
    graph.freeze()
    return graph


def test_transposition_into_target_root_is_on_route_and_reaches_root(
    client, auth_headers, db_session
):
    """A position reached by a transposed move order (1.Nf3 d5 ... instead of the
    canonical 1.d4 d5 ...) is still recognised as on-route, and the move that
    transposes into the target marks the drill root_reached."""
    from app.drill_steering import _reset_drill_route_cache_for_testing

    _reset_drill_route_cache_for_testing()
    graph = _transposition_graph()
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(TRANSPOSE_TARGET_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": TRANSPOSE_TARGET_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]

        # The transposed parent (reached via 1.Nf3 d5) is on the route, and the
        # route map suggests the transposing move d2d4 even though d4-first is the
        # "canonical" order.
        on_route = client.post(
            f"/api/drills/{session_id}/route-check",
            json={"current_fen": _NF3_D5_FEN, "current_ply": 2},
            headers=auth_headers(),
        )
        assert on_route.status_code == 200
        on_route_data = on_route.json()
        assert on_route_data["status"] == "on_route"
        assert "d2d4" in [s["uci"] for s in on_route_data["suggestions"]]

        # Playing d2d4 from that transposed parent reaches the target root.
        reached = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": TRANSPOSE_TARGET_FEN,
                "previous_fen": _NF3_D5_FEN,
                "played_uci": "d2d4",
                "current_ply": 3,
            },
            headers=auth_headers(),
        )

    assert reached.status_code == 200
    assert reached.json()["status"] == "root_reached"
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"


# -- Transposition overlay (g-m6ug) --
#
# `_transposition_graph` above hand-builds BOTH move orders into the graph, so it
# exercises the backward BFS and would pass even if the overlay were never wired
# up. The graph below deliberately LACKS the transposing edge — exactly like the
# real book, where ECO recorded 1.d4 d5 2.Nf3 but never 1.Nf3 d5 2.d4 — so the
# overlay is the only thing that can supply it. These tests write a real artifact
# and let `routing_view` load it, rather than injecting a view, so a break in the
# resolve → load → route chain shows up here.


def _book_only_transposition_graph() -> OpeningGraph:
    """Order A (1.d4 d5 2.Nf3) in full; order B's prefix (1.Nf3 d5) with NO d2d4
    edge into the target."""
    nodes = {
        START_FEN: OpeningGraphNode(START_FEN, "white"),
        _D4_FEN: OpeningGraphNode(_D4_FEN, "black"),
        _D4_D5_FEN: OpeningGraphNode(_D4_D5_FEN, "white"),
        _NF3_FEN: OpeningGraphNode(_NF3_FEN, "black"),
        _NF3_D5_FEN: OpeningGraphNode(_NF3_D5_FEN, "white"),
        TRANSPOSE_TARGET_FEN: OpeningGraphNode(TRANSPOSE_TARGET_FEN, "black"),
    }
    for parent, uci, child in (
        (START_FEN, "d2d4", _D4_FEN),
        (_D4_FEN, "d7d5", _D4_D5_FEN),
        (_D4_D5_FEN, "g1f3", TRANSPOSE_TARGET_FEN),
        (START_FEN, "g1f3", _NF3_FEN),
        (_NF3_FEN, "d7d5", _NF3_D5_FEN),
    ):
        nodes[parent].children[uci] = child
        nodes[child].parents.add((parent, uci))

    graph = OpeningGraph(nodes, START_FEN)
    graph.freeze()
    return graph


def _install_overlay(graph: OpeningGraph, tmp_path, edges=None):
    """Write a real artifact for `graph` and point resolution at it. Returns the
    patch context; the caller enters it around the requests under test."""
    from app.opening_densify import (
        _reset_routing_views_for_testing,
        compute_densified_edges,
        serialize_edges,
    )
    from app.drill_steering import _reset_drill_route_cache_for_testing

    _reset_routing_views_for_testing()
    _reset_drill_route_cache_for_testing()
    if edges is None:
        edges = compute_densified_edges(graph)
    path = tmp_path / "eco.transpositions.json"
    path.write_text(json.dumps(serialize_edges(graph, edges, "2026-07-17T00:00:00+00:00")))
    return patch("app.opening_densify.resolve_artifact_path", return_value=path)


def test_transposed_order_is_off_route_without_the_overlay(
    client, auth_headers, tmp_path
):
    """The bug, pinned. With no artifact the book's missing edge is simply
    missing, and the transposing order reports off route — today's behaviour, and
    the fallback the runtime degrades to."""
    graph = _book_only_transposition_graph()
    with (
        _install_overlay(graph, tmp_path, edges=()),
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(TRANSPOSE_TARGET_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": TRANSPOSE_TARGET_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        session_id = start.json()["session_id"]
        resp = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": _NF3_D5_FEN,
                "previous_fen": _NF3_FEN,
                "played_uci": "d7d5",
                "current_ply": 2,
            },
            headers=auth_headers(),
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["failure"]["reason"] == "off_route"


def test_overlay_supplies_the_missing_edge_and_routes_the_transposed_order(
    client, auth_headers, db_session, tmp_path
):
    """The fix. The same base graph, now with the artifact in place: the
    transposed position reads on-route, the overlay's edge is offered as a
    suggestion, and playing it reaches the root."""
    graph = _book_only_transposition_graph()
    with (
        _install_overlay(graph, tmp_path),
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(TRANSPOSE_TARGET_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": TRANSPOSE_TARGET_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]

        on_route = client.post(
            f"/api/drills/{session_id}/route-check",
            json={"current_fen": _NF3_D5_FEN, "current_ply": 2},
            headers=auth_headers(),
        )
        assert on_route.status_code == 200
        assert on_route.json()["status"] == "on_route"
        # d2d4 exists ONLY in the overlay — the graph node has no such child.
        assert "d2d4" not in graph.get_node(_NF3_D5_FEN).children
        assert "d2d4" in [s["uci"] for s in on_route.json()["suggestions"]]

        reached = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": TRANSPOSE_TARGET_FEN,
                "previous_fen": _NF3_D5_FEN,
                "played_uci": "d2d4",
                "current_ply": 3,
            },
            headers=auth_headers(),
        )

    assert reached.status_code == 200
    assert reached.json()["status"] == "root_reached"
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"


def test_next_opponent_move_steers_through_a_densified_edge(
    client, auth_headers, db_session, tmp_path
):
    """Opponent steering shares the route map, so the ghost must be willing to
    play the transposing move — otherwise it would steer the player off a route
    the route-check calls valid."""
    graph = _book_only_transposition_graph()
    with (
        _install_overlay(graph, tmp_path),
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(TRANSPOSE_TARGET_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
        patch("app.api.game.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": TRANSPOSE_TARGET_FEN,
                "player_color": "black",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        session_id = start.json()["session_id"]
        resp = client.post(
            "/api/game/next-opponent-move",
            # The history is required to reproduce the FEN (g-root-confirm-api): the
            # pre-root drill branch records len(moves) as ply_before and root
            # confirmation treats it as the session's evidence boundary. Every real
            # caller sends the full UCI history; omitting it here relied on the schema
            # default and claimed ply 0 for a two-ply position.
            json={
                "session_id": session_id,
                "fen": _NF3_D5_FEN,
                "moves": ["g1f3", "d7d5"],
            },
            headers=auth_headers(),
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "ghost"
    assert body["move"]["uci"] == "d2d4"
    # The transposing move IS the move that reaches the root — served as pending,
    # since serving it is not a transition.
    assert body["drill_route"]["status"] == "root_pending"
    assert body["drill_route"]["reaches_root"] is True


def test_route_cache_is_keyed_by_overlay_fingerprint(client, auth_headers, tmp_path):
    """The artifact can change without graph.fingerprint changing, so the route
    cache must not hand back a map built over a different edge set."""
    from app.drill_steering import get_drill_route_map
    from app.opening_densify import RoutingView, DensifiedEdges

    graph = _book_only_transposition_graph()
    empty = RoutingView(graph)
    dense = RoutingView(
        graph, DensifiedEdges(((_NF3_D5_FEN, "d2d4", TRANSPOSE_TARGET_FEN),))
    )
    assert empty.graph_fingerprint == dense.graph_fingerprint
    assert empty.overlay_fingerprint != dense.overlay_fingerprint

    empty_map = get_drill_route_map(empty, TRANSPOSE_TARGET_FEN)
    dense_map = get_drill_route_map(dense, TRANSPOSE_TARGET_FEN)
    assert not empty_map.is_on_route(_NF3_D5_FEN)
    assert dense_map.is_on_route(_NF3_D5_FEN)


def test_provenance_mismatch_degrades_once_and_logs_once(
    client, auth_headers, tmp_path, caplog
):
    """A stale artifact must not take the app down over a routing feature, and
    must not re-log per move: the fallback is decided once, at load."""
    from app.opening_densify import (
        _reset_routing_views_for_testing,
        routing_view,
        serialize_edges,
    )

    graph = _book_only_transposition_graph()
    _reset_routing_views_for_testing()

    # An artifact generated against a DIFFERENT graph: valid JSON, valid schema,
    # but its provenance does not match the graph being routed.
    stale = serialize_edges(_steering_graph(), (), "2026-07-17T00:00:00+00:00")
    path = tmp_path / "stale.json"
    path.write_text(json.dumps(stale))

    with (
        patch("app.opening_densify.resolve_artifact_path", return_value=path),
        caplog.at_level(logging.ERROR, logger="app.opening_densify"),
    ):
        first = routing_view(graph)
        second = routing_view(graph)

    assert first is second  # built once, not per call
    assert len(first.overlay) == 0  # degraded to today's behaviour
    mismatch_logs = [
        r for r in caplog.records if "unusable" in r.getMessage()
    ]
    assert len(mismatch_logs) == 1


def test_densification_never_routes_a_move_that_would_close_a_cycle(
    client, auth_headers, tmp_path
):
    """Endpoint-level cycle exclusion. Route-check treats ANY on-route position
    as valid, so a back edge would let a player shuffle a knight out and back
    forever and never go off route. 1.Nf3 Nf6 2.Ng1 leaves a position from which
    2...Ng8 lands back on the start position; the forward-progress filter drops
    that edge, so the shuffle is still off route."""
    from app.opening_densify import compute_densified_edges

    nf3 = "rnbqkbnr/pppppppp/8/8/8/5N2/PPPPPPPP/RNBQKB1R b KQkq -"
    nf3_nf6 = "rnbqkb1r/pppppppp/5n2/8/8/5N2/PPPPPPPP/RNBQKB1R w KQkq -"
    ng1 = "rnbqkb1r/pppppppp/5n2/8/8/8/PPPPPPPP/RNBQKBNR b KQkq -"

    nodes = {
        START_FEN: OpeningGraphNode(START_FEN, "white"),
        nf3: OpeningGraphNode(nf3, "black"),
        nf3_nf6: OpeningGraphNode(nf3_nf6, "white"),
        ng1: OpeningGraphNode(ng1, "black"),
    }
    for parent, uci, child in (
        (START_FEN, "g1f3", nf3),
        (nf3, "g8f6", nf3_nf6),
        (nf3_nf6, "f3g1", ng1),
    ):
        nodes[parent].children[uci] = child
        nodes[child].parents.add((parent, uci))
    graph = OpeningGraph(nodes, START_FEN)
    graph.freeze()

    # 2...Ng8 is legal and lands exactly on the start position, which is in the
    # graph — so the scan finds it and only the filter keeps it out.
    edges = compute_densified_edges(graph)
    assert (ng1, "f6g8", START_FEN) not in edges

    with (
        _install_overlay(graph, tmp_path, edges=edges),
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(nf3_nf6)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": nf3_nf6,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(),
        )
        session_id = start.json()["session_id"]
        # Shuffling back toward the start is off route, not an endless loop.
        resp = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": ng1,
                "previous_fen": nf3_nf6,
                "played_uci": "f3g1",
                "current_ply": 3,
            },
            headers=auth_headers(),
        )

    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["failure"]["reason"] == "off_route"


def test_unconverted_drill_blunder_feeds_srs_review_queue(client, auth_headers, db_session):
    """Regular evidence side effect: a blunder recorded during unconverted drill
    play feeds the SRS review queue (GET /api/blunder) like any normal game, even
    while the drill is still unconverted."""
    user_id = 4242
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=user_id),
        )
    session_id = start.json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "active"

    blunder_resp = client.post(
        "/api/blunder",
        json={
            "session_id": session_id,
            "pgn": "1. e4 e5 2. Qh5",
            "fen": "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
            "user_move": "Qh5",
            "best_move": "Nf3",
            "eval_before": 50,
            "eval_after": -100,
        },
        headers=auth_headers(user_id=user_id),
    )
    assert blunder_resp.status_code == 201
    blunder_id = blunder_resp.json()["blunder_id"]

    # The SRS review queue surfaces the blunder despite the drill being unconverted.
    listing = client.get("/api/blunder", headers=auth_headers(user_id=user_id))
    assert listing.status_code == 200
    body = listing.json()
    ids = [item["id"] for item in body["items"]]
    assert blunder_id in ids
    item = next(item for item in body["items"] if item["id"] == blunder_id)
    # Fresh evidence carries SRS scheduling fields and points back to the drill session.
    assert item["pass_streak"] == 0
    assert item["source_session_id"] == session_id


# ---------------------------------------------------------------------------
# Ad-hoc card drills (g-6aik): every /openings card is drillable. Non-root
# targets send the full UCI line; the backend validates by replay, persists the
# line, and synthesizes metadata to match the card.
# ---------------------------------------------------------------------------


def _replay_norm(line: list[str]) -> str:
    """Normalized 4-field FEN reached by replaying `line` from the start."""
    board = chess.Board()
    for uci in line:
        board.push(chess.Move.from_uci(uci))
    return " ".join(board.fen().split()[:4])


def _named_transposition_graph():
    """Graph where target T (1.d4 Nf6 2.Nf3) is reachable two ways, with a named
    ancestor on the d4 line so an ad-hoc card inherits its name."""
    def _node(b: chess.Board) -> str:
        return " ".join(b.fen().split()[:4])

    start = _node(chess.Board())
    ba = chess.Board()
    ba.push_uci("d2d4")
    a = _node(ba)
    bf = chess.Board()
    bf.push_uci("g1f3")
    f = _node(bf)
    bc = chess.Board()
    bc.push_uci("d2d4")
    bc.push_uci("g8f6")
    c = _node(bc)
    bd = chess.Board()
    bd.push_uci("g1f3")
    bd.push_uci("g8f6")
    d = _node(bd)
    bt = chess.Board()
    for uci in ("d2d4", "g8f6", "g1f3"):
        bt.push_uci(uci)
    t = _node(bt)
    # Sanity: the alternate move order reaches the same target.
    bt2 = chess.Board()
    for uci in ("g1f3", "g8f6", "d2d4"):
        bt2.push_uci(uci)
    assert _node(bt2) == t

    nodes = {
        start: OpeningGraphNode(start, "white"),
        a: OpeningGraphNode(a, "black"),
        f: OpeningGraphNode(f, "black"),
        c: OpeningGraphNode(c, "white"),
        d: OpeningGraphNode(d, "white"),
        t: OpeningGraphNode(t, "black"),
    }
    nodes[a].name = "Queen's Pawn Game"
    nodes[a].eco = "D00"
    nodes[start].children["d2d4"] = a
    nodes[a].parents.add((start, "d2d4"))
    nodes[start].children["g1f3"] = f
    nodes[f].parents.add((start, "g1f3"))
    nodes[a].children["g8f6"] = c
    nodes[c].parents.add((a, "g8f6"))
    nodes[f].children["g8f6"] = d
    nodes[d].parents.add((f, "g8f6"))
    nodes[c].children["g1f3"] = t
    nodes[t].parents.add((c, "g1f3"))
    nodes[d].children["d2d4"] = t
    nodes[t].parents.add((d, "d2d4"))
    graph = OpeningGraph(nodes, start)
    graph.freeze()
    return graph, {"start": start, "a": a, "f": f, "c": c, "d": d, "t": t}


def test_adhoc_inbook_drill_keeps_transposition_tolerant_routing(client, auth_headers, db_session):
    graph, pos = _named_transposition_graph()
    line = ["d2d4", "g8f6", "g1f3"]  # reaches T via the d4 order
    target = pos["t"]
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": target,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
                "line": line,
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        data = start.json()
        # Metadata synthesized from the line: deepest named book node inherited.
        assert data["opening_key"] == target
        assert data["opening_name"] == "Queen's Pawn Game"
        assert data["opening_family"] == "Queen's Pawn Game"
        assert data["eco"] == "D00"
        assert data["depth"] == 3
        session_id = data["session_id"]
        session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
        assert session.drill_line == "d2d4 g8f6 g1f3"

        # Alternate move order (1.Nf3) reaching an on-route in-book position is
        # still on_route — in-book targets keep BFS routing, not the strict line.
        rc = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": pos["f"],
                "previous_fen": pos["start"],
                "played_uci": "g1f3",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    assert rc.status_code == 200
    assert rc.json()["status"] == "on_route"


def test_adhoc_offbook_drill_reaches_root_by_line(client, auth_headers, db_session):
    graph = _steering_graph()  # only start/e4/e5 — deeper targets are off-book
    line = ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"]  # Ruy Lopez, off-book
    target = _replay_norm(line)
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": target,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
                "line": line,
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        data = start.json()
        assert data["opening_key"] == target
        # No named book node along the line → fallback name + derived family.
        assert data["opening_name"] == "Custom line"
        assert data["opening_family"] == "Custom line"
        assert data["eco"] is None
        assert data["depth"] == 5
        session_id = data["session_id"]
        session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
        assert session.drill_line == " ".join(line)

        rc = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": target,
                "previous_fen": _replay_norm(line[:-1]),
                "played_uci": line[-1],
                "current_ply": len(line),
            },
            headers=auth_headers(),
        )

    assert rc.status_code == 200
    body = rc.json()
    assert body["status"] == "root_reached"
    # The earlier drill_line read cached this row in db_session's identity map;
    # expire so the route-check's committed drill_state is re-read fresh.
    db_session.expire_all()
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"


def test_adhoc_offbook_offline_move_fails_with_line_suggestion(client, auth_headers, db_session):
    graph = _steering_graph()
    line = ["e2e4", "e7e5", "g1f3"]  # off-book target (Nf3 not in graph)
    target = _replay_norm(line)
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": target,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
                "line": line,
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]
        # The line's first move is e2e4; deviating with d2d4 leaves the route.
        rc = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": _replay_norm(["d2d4"]),
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )

    assert rc.status_code == 200
    body = rc.json()
    assert body["status"] == "failed"
    assert body["failure"]["reason"] == "off_route"
    # The only route-preserving suggestion is the next line move.
    assert [s["uci"] for s in body["suggestions"]] == ["e2e4"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "failed"


def test_next_opponent_move_steers_offbook_drill_by_line(client, auth_headers, db_session):
    from app.opponent_move_controller import ControllerMove

    graph = _steering_graph()
    line = ["e2e4", "e7e5", "g1f3"]  # off-book target
    target = _replay_norm(line)
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
        patch("app.api.drills.get_opening_graph", return_value=graph),
        patch("app.api.game.get_opening_graph", return_value=graph),
    ):
        start = client.post(
            "/api/drills/start",
            json={
                "opening_key": target,
                "player_color": "black",
                "engine_elo": 1500,
                "strictness": "standard",
                "line": line,
            },
            headers=auth_headers(),
        )
        assert start.status_code == 201
        session_id = start.json()["session_id"]
        # Opponent (white) to move at the start → the first line move.
        r1 = client.post(
            "/api/game/next-opponent-move",
            json={"session_id": session_id, "fen": START_FEN, "moves": []},
            headers=auth_headers(),
        )
        assert r1.status_code == 200
        assert r1.json()["move"] == {"uci": "e2e4", "san": "e4"}
        assert r1.json()["drill_route"]["status"] == "on_route"
        # White to move again after 1.e4 e5 → Nf3 reaches target → root_pending.
        r2 = client.post(
            "/api/game/next-opponent-move",
            json={
                "session_id": session_id,
                "fen": _replay_norm(["e2e4", "e7e5"]),
                "moves": ["e2e4", "e7e5"],
            },
            headers=auth_headers(),
        )

        # Once the ad-hoc target is reached, its key is still off graph, so the
        # ordinary Ghost/Maia pipeline resumes instead of structural steering.
        session = db_session.get(GameSession, uuid.UUID(session_id))
        session.drill_state = "root_reached"
        session.drill_root_reached_ply = 3
        db_session.commit()
        fallback = ControllerMove(uci="f1b5", san="Bb5", method="test")
        with patch(
            "app.opponent_move_controller.choose_move",
            return_value=fallback,
        ) as mock_maia:
            post_root = client.post(
                "/api/game/next-opponent-move",
                json={
                    "session_id": session_id,
                    "fen": _replay_norm(["e2e4", "e7e5", "g1f3", "g8f6"]),
                    "moves": ["e2e4", "e7e5", "g1f3", "g8f6"],
                },
                headers=auth_headers(),
            )

    assert r2.status_code == 200
    assert r2.json()["move"] == {"uci": "g1f3", "san": "Nf3"}
    assert r2.json()["drill_route"]["status"] == "root_pending"
    assert post_root.status_code == 200
    assert post_root.json()["mode"] == "engine"
    assert post_root.json()["move"] == {"uci": "f1b5", "san": "Bb5"}
    mock_maia.assert_called_once()
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "root_reached"


def _adhoc_start(client, auth_headers, *, opening_key, line=None):
    body = {
        "opening_key": opening_key,
        "player_color": "white",
        "engine_elo": 1500,
        "strictness": "standard",
    }
    if line is not None:
        body["line"] = line
    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        return client.post("/api/drills/start", json=body, headers=auth_headers())


def test_adhoc_start_rejects_illegal_move_in_line(client, auth_headers):
    # E4_E5_FEN is not a registered root → ad-hoc path; second e2e4 is illegal.
    r = _adhoc_start(client, auth_headers, opening_key=E4_E5_FEN, line=["e2e4", "e2e4"])
    assert r.status_code == 422


def test_adhoc_start_rejects_invalid_uci_in_line(client, auth_headers):
    r = _adhoc_start(client, auth_headers, opening_key=E4_E5_FEN, line=["e2e4", "zzzz"])
    assert r.status_code == 422


def test_adhoc_start_rejects_line_not_reaching_target(client, auth_headers):
    # Target is the position after 1.e4 e5, but the line only plays 1.e4.
    r = _adhoc_start(client, auth_headers, opening_key=E4_E5_FEN, line=["e2e4"])
    assert r.status_code == 422
    assert "does not reach" in r.json()["detail"]


def test_adhoc_start_rejects_overlong_line(client, auth_headers):
    r = _adhoc_start(client, auth_headers, opening_key=E4_E5_FEN, line=["e2e4"] * 81)
    assert r.status_code == 422


def test_adhoc_start_rejects_non_normalizable_target(client, auth_headers):
    r = _adhoc_start(client, auth_headers, opening_key="garbage", line=["e2e4"])
    assert r.status_code == 422


def test_adhoc_start_requires_line_for_non_root(client, auth_headers):
    # A valid, unregistered FEN target with no line is unidentifiable → 404.
    r = _adhoc_start(client, auth_headers, opening_key=E4_E5_FEN, line=None)
    assert r.status_code == 404


def test_adhoc_start_rejects_line_revisiting_a_position(client, auth_headers):
    # Knights out and back returns to the start position at ply 4. The strict
    # line map keys by normalized FEN, so a revisit is rejected outright to keep
    # is_target / route suggestions unambiguous.
    r = _adhoc_start(
        client,
        auth_headers,
        opening_key=E4_E5_FEN,
        line=["g1f3", "g8f6", "f3g1", "f6g8"],
    )
    assert r.status_code == 422
    assert "revisits" in r.json()["detail"]


# ---------------------------------------------------------------------------
# g-mxeo: opening-baseline capture moved OFF the /drills/start request path
# ---------------------------------------------------------------------------
def _seed_fresh_batch(db, *, user_id, player_color, computed_at, scores):
    snap = capture_freshness_snapshot(db, user_id, player_color)
    batch = OpeningScoreBatch(
        user_id=user_id, player_color=player_color, generation=1,
        registry_fingerprint=opening_score_inputs_fingerprint(
            get_opening_graph(), get_opening_roots()
        ),
        inputs_fingerprint=snap.inputs_fingerprint,
        evidence_seq=snap.evidence_seq,
        cache_epoch=snap.cache_epoch,
        scoped_shared_digest=snap.scoped_shared_digest,
        computed_at=computed_at,
    )
    db.add(batch)
    db.flush()
    for key, score in scores.items():
        db.add(UserOpeningScore(
            batch_id=batch.id, user_id=user_id, player_color=player_color,
            opening_key=key, opening_name="x", opening_family="x",
            opening_score=score, confidence=0.5, coverage=0.5, weighted_depth=1.0,
            sample_size=5, computed_at=computed_at,
        ))
    db.commit()


def test_drill_start_does_not_run_digest_on_request_path(client, auth_headers, db_session):
    # Mirrors the game-start acceptance: NO O(evidence) digest before the /start
    # response — and since g-jact none on the drained baseline job either (the
    # freshness verdict is the cheap partitioned signal). A dedicated user_id
    # isolates the counter from any background opening-score recompute thread a
    # sibling test may have left running.
    baseline_user = 990202
    _seed_fresh_batch(
        db_session, user_id=baseline_user, player_color="black",
        computed_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
        scores={"opening-x": 55.0},
    )
    calls = {"n": 0}
    real_digest = oc.raw_evidence_inputs_digest
    real_snapshot = oc.raw_evidence_inputs_snapshot

    def counting_digest(db, user_id, player_color, *args, **kwargs):
        if user_id == baseline_user:
            calls["n"] += 1
        return real_digest(db, user_id, player_color, *args, **kwargs)

    def counting_snapshot(db, user_id, player_color, *args, **kwargs):
        if user_id == baseline_user:
            calls["n"] += 1
        return real_snapshot(db, user_id, player_color, *args, **kwargs)

    sched = OpeningBaselineScheduler(
        session_factory=TestingSessionLocal, auto_start=False
    )

    def _enqueue(session_id, user_id, player_color):
        sched.enqueue(session_id, user_id, player_color)

    with (
        patch("app.opening_cache.raw_evidence_inputs_digest", counting_digest),
        patch("app.opening_cache.raw_evidence_inputs_snapshot", counting_snapshot),
        patch("app.api.drills.enqueue_baseline_snapshot", _enqueue),
        patch("app.api.drills.get_opening_roots", return_value=_roots()),
    ):
        resp = client.post(
            "/api/drills/start",
            json={
                "opening_key": ROOT_FEN, "player_color": "black",
                "engine_elo": 1500, "strictness": "standard",
            },
            headers=auth_headers(user_id=baseline_user),
        )
        assert resp.status_code == 201
        sid = uuid.UUID(resp.json()["session_id"])

        with sched._cond:
            assert len(sched._pending) == 1
        assert calls["n"] == 0

        # g-jact: the drained job proves freshness via the cheap signal — the
        # O(evidence) digest never runs, yet the baseline persists below.
        sched.run_due()
        assert calls["n"] == 0

    db_session.expire_all()
    session = db_session.get(GameSession, sid)
    import json
    assert session.baseline_watermark_seq is not None
    assert session.baseline_watermark_epoch is not None
    assert session.baseline_watermark_fingerprint is not None
    assert json.loads(session.opening_score_baseline) == {
        "schema_version": 3,
        "model_version": oc.SCORE_MODEL_VERSION,
        "root_calc_config_fingerprint": oc.root_calc_config_fingerprint(),
        "routing_edge_fingerprint": EMPTY_DENSIFIED_EDGES.fingerprint,
        "evidence_derivation_fingerprint": oc.evidence_derivation_fingerprint(),
        "scores": {"opening-x": 55.0},
    }


# ===========================================================================
# Evidence-cursor statement ordering (g-n6c2).
#
# ``bump_evidence_seq`` upserts the shared per-(user,color) opening_score_cursors
# row — the most contended row in the transaction — and its row lock is held from
# the bump until COMMIT. So the bump must be the transaction's LAST statement (a
# trailing read holds that lock exactly as long as a trailing write would) and
# must fire exactly ONCE. These drills sessions are started with
# player_color="black", so the cursor under test is (123, "black").
#
# Each test proves BOTH halves: the statement log proves the bump ran last, and a
# re-read from the DB proves it committed. Neither implies the other — every path
# here flushes before bumping, so a deleted db.commit() would leave the ordering
# assertions passing on a transaction that rolled back entirely.
# ===========================================================================
def test_fail_drill_terminal_write_precedes_cursor_which_is_last(
    client, auth_headers, db_session
):
    """Accuracy-fail: the terminal game_sessions UPDATE flushes before the
    evidence-cursor bump, which is the transaction's final statement — and it
    commits."""
    headers = auth_headers(user_id=123)  # seeds the users row OUTSIDE the capture
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()
    seq_before = current_evidence_seq(db_session, 123, "black")

    # /fail computes the opening-score delta post-commit, which lazily imports
    # request_recompute from its source module — past the autouse fixture's
    # bound-alias patches — so the real scheduler singleton would start a worker
    # thread against the CONFIGURED (non-test) database.
    with patch("app.opening_score_scheduler.request_recompute"), capture_statements() as log:
        response = client.post(
            f"/api/drills/{session_id}/fail",
            json={"terminal_reason": "accuracy"},
            headers=headers,
        )
    assert response.status_code == 200, response.text

    pre, cursor_idx = cursor_last_before_commit(log)
    terminal_idx = next(i for i, s in enumerate(pre) if s.startswith("update game_sessions"))
    assert terminal_idx < cursor_idx, pre

    db_session.expire_all()
    assert current_evidence_seq(db_session, 123, "black") == seq_before + 1


def test_natural_end_drill_terminal_write_precedes_cursor_which_is_last(
    client, auth_headers, db_session
):
    """Natural end: status->'ended' flips eligibility false->true. The terminal
    game_sessions UPDATE flushes before the evidence-cursor bump, which is the
    transaction's final statement — and it commits."""
    headers = auth_headers(user_id=123)
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    seq_before = current_evidence_seq(db_session, 123, "black")

    with patch("app.api.drills.get_opening_roots", return_value=_roots()), \
         patch("app.opening_score_scheduler.request_recompute"), \
         capture_statements() as log:
        response = client.post(
            f"/api/drills/{session_id}/natural-end",
            json={"result": "checkmate_win", "pgn": "1. e4 e5"},
            headers=headers,
        )
    assert response.status_code == 200, response.text

    pre, cursor_idx = cursor_last_before_commit(log)
    terminal_idx = next(i for i, s in enumerate(pre) if s.startswith("update game_sessions"))
    assert terminal_idx < cursor_idx, pre

    db_session.expire_all()
    assert current_evidence_seq(db_session, 123, "black") == seq_before + 1


def test_abandon_drill_terminal_write_precedes_cursor_which_is_last(
    client, auth_headers, db_session
):
    """Abandoning an active drill flips eligibility false->true. The terminal
    game_sessions UPDATE flushes before the evidence-cursor bump, which is the
    transaction's final statement — and it commits. Abandon computes no
    opening-score delta, so it needs no scheduler patch."""
    headers = auth_headers(user_id=123)
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    seq_before = current_evidence_seq(db_session, 123, "black")

    with capture_statements() as log:
        response = client.post(f"/api/drills/{session_id}/abandon", headers=headers)
    assert response.status_code == 200, response.text
    # DrillSessionContract carries no status field, so read drill_state from the
    # response and re-query game_sessions.status for the terminal check.
    assert response.json()["drill_state"] == "abandoned"

    pre, cursor_idx = cursor_last_before_commit(log)
    terminal_idx = next(i for i, s in enumerate(pre) if s.startswith("update game_sessions"))
    assert terminal_idx < cursor_idx, pre

    db_session.expire_all()
    assert current_evidence_seq(db_session, 123, "black") == seq_before + 1
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.status == "ended"


# ---------------------------------------------------------------------------
# Negative: the bump is CONDITIONAL on the eligibility TRUTH VALUE flipping.
#
# Without these, a future "fix" to a failing cursor assertion could make a bump
# unconditional — reintroducing exactly the per-move recompute churn
# SESSION_EVIDENCE_ELIGIBLE_SQL exists to prevent (the g-dmd1 CPU loop). Each also
# asserts its domain write persisted: abandon has a successful, write-free early
# return that would satisfy "no cursor write" vacuously.
# ---------------------------------------------------------------------------
def test_abandon_accuracy_failed_drill_does_not_bump_cursor(client, auth_headers, db_session):
    """An accuracy-failed drill is ALREADY evidence-eligible, so ending it is
    true->true: the terminal write lands, eligibility does not flip, nothing bumps.
    This is the case drills.py documents inline."""
    headers = auth_headers(user_id=123)
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    # Set the accuracy-failed state directly (status stays 'active', which abandon's
    # guard admits) rather than routing through POST /fail: the precondition is all
    # this test needs, and the direct form drags in no scheduler patch.
    session.drill_state = "failed"
    session.drill_terminal_reason = "accuracy"
    db_session.commit()
    seq_before = current_evidence_seq(db_session, 123, "black")

    with capture_statements() as log:
        response = client.post(f"/api/drills/{session_id}/abandon", headers=headers)
    assert response.status_code == 200, response.text
    # Abandon preserves the terminal outcome (g-drill-failed-overwrite); only the
    # eligibility/cursor behaviour is under test here and it is unchanged.
    assert response.json()["drill_state"] == "failed"

    pre = no_cursor_bump(log)
    assert any(s.startswith("update game_sessions") for s in pre), pre  # the write DID run

    db_session.expire_all()
    assert current_evidence_seq(db_session, 123, "black") == seq_before
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.status == "ended"


def test_abandon_accuracy_failed_drill_discards_stale_line_and_bumps_cursor(
    client, auth_headers, db_session
):
    """Deleting already-visible evidence is a cursor change even though the
    terminal mutation leaves eligibility true on both sides."""
    headers = auth_headers(user_id=123)
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session_uuid = uuid.UUID(session_id)
    session = db_session.get(GameSession, session_uuid)
    session.drill_state = "failed"
    session.drill_terminal_reason = "accuracy"
    session.move_line_revision = 1

    board = chess.Board()
    fen_before = board.fen()
    board.push_san("e4")
    db_session.add(
        SessionMove(
            session_id=session_uuid,
            move_number=1,
            color="white",
            move_san="e4",
            fen_before=fen_before,
            fen_after=board.fen(),
            segment="drill",
        )
    )
    db_session.commit()
    seq_before = current_evidence_seq(db_session, 123, "black")

    response = client.post(
        f"/api/drills/{session_id}/abandon",
        json={"line_revision": 0, "discard_move_evidence": False},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    session = db_session.get(GameSession, session_uuid)
    assert session.status == "ended"
    assert session.drill_state == "failed"
    assert session.move_line_revision == 2
    assert session.terminal_line_reconciled is False
    assert (
        db_session.query(SessionMove)
        .filter(SessionMove.session_id == session_uuid)
        .count()
        == 0
    )
    assert current_evidence_seq(db_session, 123, "black") == seq_before + 1


# ---------------------------------------------------------------------------
# Abandon preserves a terminal drill outcome (g-drill-failed-overwrite).
#
# drill_state is the OUTCOME record; status/result/ended_at are the LIFECYCLE
# record. Abandon writes the lifecycle unconditionally but must only claim the
# outcome slot when there is no outcome yet — the old unconditional write
# relabelled ~94% of real failures as 'abandoned'.
# ---------------------------------------------------------------------------
def test_abandon_preserves_accuracy_failed_outcome(client, auth_headers, db_session):
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()

    failed = client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "accuracy"},
        headers=auth_headers(),
    )
    assert failed.status_code == 200, failed.text

    response = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert response.status_code == 200, response.text
    assert response.json()["drill_state"] == "failed"
    assert response.json()["terminal_reason"] == "accuracy"

    db_session.expire_all()
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "failed"
    assert session.drill_terminal_reason == "accuracy"
    # The session still ENDS — that is what abandon is for.
    assert session.status == "ended"
    assert session.result == "drill_abandon"
    assert session.ended_at is not None
    assert session.is_rated is False


def test_abandon_preserves_off_route_failed_outcome_and_bumps_cursor(
    client, auth_headers, db_session
):
    """An off-route-failed drill is NOT evidence-eligible (the carve-out is
    accuracy-only), so ending it still flips false->true and must still bump."""
    graph = _steering_graph()
    with (
        patch("app.api.drills.get_opening_roots", return_value=_roots_for(E4_E5_FEN)),
        patch("app.api.drills.get_opening_graph", return_value=graph),
    ):
        start = _start_drill_cp(client, auth_headers, strictness_cp=50, root_fen=E4_E5_FEN)
        session_id = start.json()["session_id"]
        route = client.post(
            f"/api/drills/{session_id}/route-check",
            json={
                "current_fen": D4_FEN,
                "previous_fen": START_FEN,
                "played_uci": "d2d4",
                "current_ply": 1,
            },
            headers=auth_headers(),
        )
        assert route.json()["status"] == "failed"
        # _start_drill_cp plays white.
        seq_before = current_evidence_seq(db_session, 123, "white")

        response = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert response.status_code == 200, response.text
    assert response.json()["drill_state"] == "failed"
    assert response.json()["terminal_reason"] == "off_route"

    db_session.expire_all()
    assert current_evidence_seq(db_session, 123, "white") == seq_before + 1
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.drill_state == "failed"
    assert session.drill_terminal_reason == "off_route"
    assert session.status == "ended"
    assert session.result == "drill_abandon"


def test_second_abandon_of_failed_drill_is_a_noop(client, auth_headers, db_session):
    """Idempotency now rests on status='ended' alone, since drill_state no longer
    records the quit — exactly how the already-ended natural-end case works."""
    session_id = _start_drill(client, auth_headers).json()["session_id"]
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    session.drill_state = "root_reached"
    db_session.commit()
    client.post(
        f"/api/drills/{session_id}/fail",
        json={"terminal_reason": "accuracy"},
        headers=auth_headers(),
    )

    first = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert first.status_code == 200, first.text
    db_session.expire_all()
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    ended_at = session.ended_at

    second = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
    assert second.status_code == 200, second.text
    assert second.json()["drill_state"] == "failed"

    db_session.expire_all()
    session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
    assert session.ended_at == ended_at
    assert session.drill_state == "failed"


def test_abandon_of_unfailed_drill_still_records_abandoned(client, auth_headers, db_session):
    """Guards against over-broad preservation: a drill with no terminal outcome
    still gets one written by abandon, from both non-terminal states. Its moves become
    evidence at that point, so each abandon requests its scores once."""
    with patch("app.api.drills.compute_opening_score_delta", return_value=[]) as delta:
        for state in ("active", "root_reached"):
            session_id = _start_drill(client, auth_headers).json()["session_id"]
            session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
            session.drill_state = state
            db_session.commit()

            response = client.post(f"/api/drills/{session_id}/abandon", headers=auth_headers())
            assert response.status_code == 200, response.text
            assert response.json()["drill_state"] == "abandoned", state

            db_session.expire_all()
            session = db_session.query(GameSession).filter(GameSession.id == uuid.UUID(session_id)).one()
            assert session.drill_state == "abandoned", state
            assert session.drill_terminal_reason is None, state
            assert session.status == "ended", state
    assert delta.call_count == 2


# Preferred routes are local supplemental topology, not a required player script.
def _preferred_start(client, auth_headers, target, line, color='white'):
    return client.post('/api/drills/start', headers=auth_headers(), json={
        'opening_key': target, 'player_color': color, 'engine_elo': 1500,
        'strictness': 'standard', 'route_mode': 'prefer_line', 'line': line,
    })


def test_registered_preferred_route_validation_and_authoritative_metadata(client, auth_headers, db_session):
    from test_drill_steering import ENGLISH, _positions

    target = _positions(ENGLISH)[-1]
    with patch('app.api.drills.get_opening_roots', return_value=_roots_for(target)):
        response = _preferred_start(client, auth_headers, target, ENGLISH)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body['route_mode'] == 'prefer_line'
    assert body['depth'] == 1 and body['depth'] != len(ENGLISH)
    assert body['eco'] == 'T00' and body['opening_family'] == 'Test Root'
    session = db_session.get(GameSession, uuid.UUID(body['session_id']))
    assert session.drill_route_mode == 'prefer_line'
    assert session.drill_line.split() == ENGLISH


def test_invalid_preferred_requests_create_no_session(client, auth_headers, db_session):
    from test_drill_steering import ENGLISH, _positions

    target = _positions(ENGLISH)[-1]
    count = db_session.query(GameSession).count()
    for line in (None, [], ['0000'], ['bad'], ['e2e4', 'e2e4'], ['e2e4'],
                 ENGLISH * 14, ['g1f3', 'g8f6', 'f3g1', 'f6g8']):
        with patch('app.api.drills.get_opening_roots', return_value=_roots_for(target)):
            response = _preferred_start(client, auth_headers, target, line)
        assert response.status_code == 422, response.text
        assert db_session.query(GameSession).count() == count
    response = _preferred_start(client, auth_headers, 'invalid-target', ENGLISH)
    assert response.status_code == 422
    assert db_session.query(GameSession).count() == count


def test_preferred_english_guidance_both_sides_and_missing_edges(client, auth_headers, db_session):
    from test_drill_steering import ENGLISH, QGD, _positions, _routing_view

    # The English intermediate positions are missing from this graph. Its canonical
    # and c4/d5 branches still remain accepted; the saved English edges bridge them.
    reentry = ['g1f3', 'g8f6', 'f3g1', 'f6g8', 'c2c4']
    routing = _routing_view([QGD, reentry, ['c2c4', 'd7d5', 'd2d4', 'e7e6', 'b1c3', 'g8f6']])
    target = _positions(ENGLISH)[-1]
    with (
        patch('app.api.drills.get_opening_roots', return_value=_roots_for(target)),
        patch('app.api.drills.routing_view', return_value=routing),
        patch('app.api.game.routing_view', return_value=routing),
    ):
        for color, prefix, next_uci in [('white', ENGLISH[:1], 'e7e6'), ('black', [], 'c2c4')]:
            started = _preferred_start(client, auth_headers, target, ENGLISH, color)
            sid = started.json()['session_id']
            response = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
                'session_id': sid, 'fen': _positions(prefix)[-1], 'moves': prefix,
            })
            assert response.status_code == 200, response.text
            assert response.json()['move']['uci'] == next_uci
        # White's d4 alternative is accepted, and the opponent falls back to d5.
        started = _preferred_start(client, auth_headers, target, ENGLISH)
        sid = started.json()['session_id']
        checked = client.post(f'/api/drills/{sid}/route-check', headers=auth_headers(), json={
            'current_fen': _positions(QGD[:1])[-1], 'current_ply': 1,
        })
        assert checked.json()['status'] == 'on_route'
        response = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
            'session_id': sid, 'fen': _positions(QGD[:1])[-1], 'moves': QGD[:1],
        })
        assert response.json()['move']['uci'] == 'd7d5'
        resumed = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
            'session_id': sid, 'fen': _positions(reentry)[-1], 'moves': reentry,
        })
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()['move']['uci'] == 'e7e6'
        unreachable = client.post(f'/api/drills/{sid}/route-check', headers=auth_headers(), json={
            'current_fen': _positions(['a2a4'])[-1], 'current_ply': 1,
            'previous_fen': _positions([])[0], 'played_uci': 'a2a4',
        })
        assert unreachable.json()['status'] == 'failed'


def _preferred_alternate_arrival(client, auth_headers, db_session, *, player_arrival):
    from test_drill_steering import _positions, _routing_view

    # Both pawn two-step moves replace two saved one-step moves. Actual root ply
    # differs from the saved line for both arrival proofs (3 vs 5, and 2 vs 4).
    saved = ['d2d3', 'e7e6', 'd3d4', 'e6e5'] + (['c2c4'] if player_arrival else [])
    actual = ['d2d4', 'e7e5'] + (['c2c4'] if player_arrival else [])
    fens = _positions(actual)
    target = fens[-1]
    routing = _routing_view([actual])
    with (
        patch('app.api.drills.get_opening_roots', return_value=_roots_for(target)),
        patch('app.api.drills.routing_view', return_value=routing),
        patch('app.api.game.routing_view', return_value=routing),
    ):
        sid = _preferred_start(client, auth_headers, target, saved).json()['session_id']
        served = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
            'session_id': sid, 'fen': fens[1], 'moves': actual[:1],
        })
        assert served.status_code == 200, served.text
        decision = served.json()
        assert decision['move']['uci'] == 'e7e5'
        session = db_session.get(GameSession, uuid.UUID(sid))
        db_session.refresh(session)
        assert session.drill_state == 'active'
        assert session.drill_root_reached_ply is None
        payload = {'current_fen': target, 'current_ply': len(actual)}
        if player_arrival:
            payload.update(previous_fen=fens[-2], played_uci=actual[-1])
        else:
            assert decision['drill_route']['status'] == 'root_pending'
            payload['decision_id'] = decision['decision_id']
        confirmed = client.post(f'/api/drills/{sid}/route-check', headers=auth_headers(), json=payload)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['status'] == 'root_reached'
        assert confirmed.json()['drill_root_reached_ply'] == len(actual) != len(saved)


def test_preferred_player_alternate_arrival_uses_actual_boundary(client, auth_headers, db_session):
    _preferred_alternate_arrival(client, auth_headers, db_session, player_arrival=True)


def test_preferred_opponent_alternate_arrival_uses_actual_boundary(client, auth_headers, db_session):
    _preferred_alternate_arrival(client, auth_headers, db_session, player_arrival=False)


def test_preferred_preparation_precedes_lock_and_replay_skips_it(client, auth_headers, monkeypatch):
    from app.api import game as game_api
    from test_drill_steering import ENGLISH, _positions, _routing_view

    routing = _routing_view([ENGLISH])
    target = _positions(ENGLISH)[-1]
    events = []
    real_prepare = game_api.route_map_for_session
    real_lock = game_api.for_no_key_update
    def prepare(*args, **kwargs):
        events.append('prepare')
        return real_prepare(*args, **kwargs)
    def lock(query):
        events.append('lock')
        return real_lock(query)
    monkeypatch.setattr(game_api, 'route_map_for_session', prepare)
    monkeypatch.setattr(game_api, 'for_no_key_update', lock)
    monkeypatch.setattr(game_api, 'routing_view', lambda _: routing)
    with patch('app.api.drills.get_opening_roots', return_value=_roots_for(target)):
        sid = _preferred_start(client, auth_headers, target, ENGLISH).json()['session_id']
    payload = {'session_id': sid, 'fen': _positions(ENGLISH[:1])[-1], 'moves': ENGLISH[:1]}
    first = client.post('/api/game/next-opponent-move', headers=auth_headers(), json=payload)
    assert first.status_code == 200, first.text
    assert events == ['prepare', 'lock']
    events.clear()
    replay = client.post('/api/game/next-opponent-move', headers=auth_headers(), json=payload)
    assert replay.json() == first.json()
    assert events == []


def test_preferred_start_rejects_incomplete_target_fen(client, auth_headers, db_session):
    board = chess.Board()
    board.push_uci('e2e4')
    before = db_session.query(GameSession).count()
    # python-chess accepts placement-only input, but route normalization needs
    # the position fields. This must remain a controlled 4xx, not IndexError.
    response = _preferred_start(client, auth_headers, board.board_fen(), ['e2e4'])
    assert response.status_code == 422
    assert response.json()['detail'] == 'Invalid target position'
    assert db_session.query(GameSession).count() == before


def test_malformed_saved_preference_yields_controlled_route_errors(client, auth_headers, db_session):
    with patch('app.api.drills.get_opening_roots', return_value=_roots()):
        sid = _preferred_start(client, auth_headers, ROOT_FEN, ['e2e4'], 'black').json()['session_id']
    session = db_session.get(GameSession, uuid.UUID(sid))
    session.drill_line = 'illegal'
    db_session.commit()
    for endpoint, payload in [
        (f'/api/drills/{sid}/route-check', {'current_fen': START_FEN, 'current_ply': 0}),
        ('/api/game/next-opponent-move', {'session_id': sid, 'fen': START_FEN, 'moves': []}),
    ]:
        response = client.post(endpoint, headers=auth_headers(), json=payload)
        assert response.status_code == 400
        assert response.json()['detail'] == 'Drill route is unavailable'
    db_session.refresh(session)
    assert session.drill_state == 'active'
    assert session.drill_root_reached_ply is None


# --- Opening-tree picks (g-y19de) -------------------------------------------
# These run against the repository's real opening graph, roots, and routing
# overlay: the transpositions and tiebreaks below exist only in that data.
TREE_TRANSPOSITION = ['g1f3', 'g8f6', 'd2d4', 'd7d5']  # Queen's Pawn Game: Symmetrical Variation (D02)
TREE_REENTRY = ['g1f3', 'd7d5', 'd2d4', 'g8f6', 'c2c4', 'e7e6']  # QGD: 3.Nf3 Nf6 (D30)


def _fen_after(line: list[str]) -> str:
    board = chess.Board()
    for uci in line:
        board.push_uci(uci)
    return normalize_fen(board.fen())


def _tree_pick(client, auth_headers, color: str, line: list[str]) -> str:
    """The expanded tree card's target, exactly as the frontend confirms it."""
    response = client.get('/api/openings/tree', headers=auth_headers(), params={
        'player_color': color, 'move': line,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['canonical_line'] == line
    column = body['columns'][len(line) - 1]
    node = next(n for n in column['nodes'] if n['uci'] == column['selected_uci'])
    assert node['child_fen'] == _fen_after(line)
    return node['child_fen']


def _tree_drill(client, auth_headers, target: str, line: list[str], color: str, mode: str) -> str:
    payload = {
        'opening_key': target, 'player_color': color, 'engine_elo': 1500,
        'strictness': 'standard', 'route_mode': mode,
    }
    if mode == 'prefer_line':
        payload['line'] = line
    response = client.post('/api/drills/start', headers=auth_headers(), json=payload)
    assert response.status_code == 201, response.text
    assert response.json()['route_mode'] == mode
    return response.json()['session_id']


def _served(client, auth_headers, sid: str, moves: list[str]) -> str:
    response = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
        'session_id': sid, 'fen': _fen_after(moves), 'moves': moves,
    })
    assert response.status_code == 200, response.text
    return response.json()['move']['uci']


def _route_status(client, auth_headers, sid: str, moves: list[str]) -> str:
    response = client.post(f'/api/drills/{sid}/route-check', headers=auth_headers(), json={
        'current_fen': _fen_after(moves), 'current_ply': len(moves),
        'previous_fen': _fen_after(moves[:-1]), 'played_uci': moves[-1],
    })
    assert response.status_code == 200, response.text
    return response.json()['status']


def test_tree_transposition_is_registered_with_authoritative_metadata(client, auth_headers):
    target = _tree_pick(client, auth_headers, 'black', TREE_TRANSPOSITION)
    response = client.post('/api/drills/start', headers=auth_headers(), json={
        'opening_key': target, 'player_color': 'black', 'engine_elo': 1500,
        'strictness': 'standard', 'route_mode': 'prefer_line', 'line': TREE_TRANSPOSITION,
    })
    assert response.status_code == 201, response.text
    body = response.json()
    assert body['opening_key'] == target
    assert body['eco'] == 'D02'
    assert body['opening_name'] == "Queen's Pawn Game: Symmetrical Variation"


def test_tree_transposition_preferred_as_black(client, auth_headers):
    target = _tree_pick(client, auth_headers, 'black', TREE_TRANSPOSITION)
    auto = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'black', 'auto')
    assert _served(client, auth_headers, auto, []) == 'd2d4'

    preferred = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'black', 'prefer_line')
    assert _served(client, auth_headers, preferred, []) == 'g1f3'
    assert _served(client, auth_headers, preferred, ['g1f3', 'g8f6']) == 'd2d4'

    # An alternate known route stays valid; the opponent falls back to the target route.
    deviating = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'black', 'prefer_line')
    assert _served(client, auth_headers, deviating, []) == 'g1f3'
    assert _route_status(client, auth_headers, deviating, ['g1f3', 'd7d5']) == 'on_route'
    assert _served(client, auth_headers, deviating, ['g1f3', 'd7d5']) == 'd2d4'


def test_tree_transposition_preferred_as_white(client, auth_headers):
    target = _tree_pick(client, auth_headers, 'white', TREE_TRANSPOSITION)
    auto = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'white', 'auto')
    assert _served(client, auth_headers, auto, ['g1f3']) == 'd7d5'

    preferred = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'white', 'prefer_line')
    assert _served(client, auth_headers, preferred, ['g1f3']) == 'g8f6'
    assert _served(client, auth_headers, preferred, ['g1f3', 'g8f6', 'd2d4']) == 'd7d5'

    deviating = _tree_drill(client, auth_headers, target, TREE_TRANSPOSITION, 'white', 'prefer_line')
    assert _route_status(client, auth_headers, deviating, ['d2d4']) == 'on_route'
    assert _served(client, auth_headers, deviating, ['d2d4']) == 'd7d5'


def test_tree_route_preference_resumes_on_position_reentry(client, auth_headers):
    target = _tree_pick(client, auth_headers, 'white', TREE_REENTRY)
    reentry = ['d2d4', 'd7d5', 'g1f3']  # transposes to the saved position after 1.Nf3 d5 2.d4
    served = {}
    for mode in ('auto', 'prefer_line'):
        sid = _tree_drill(client, auth_headers, target, TREE_REENTRY, 'white', mode)
        assert _route_status(client, auth_headers, sid, ['d2d4']) == 'on_route'
        assert _served(client, auth_headers, sid, ['d2d4']) == 'd7d5'
        assert _route_status(client, auth_headers, sid, reentry) == 'on_route'
        served[mode] = _served(client, auth_headers, sid, reentry)
        if mode == 'prefer_line':
            assert _route_status(client, auth_headers, sid, reentry + ['g8f6', 'c2c4']) == 'on_route'
            assert _served(client, auth_headers, sid, reentry + ['g8f6', 'c2c4']) == 'e7e6'
    assert served == {'auto': 'e7e6', 'prefer_line': 'g8f6'}


TREE_IN_BOOK = ['g1f3', 'g8f6', 'e2e4', 'b8c6']  # in book, not a registered root; 1.e4 Nc6 2.Nf3 Nf6 is the auto route
TREE_OFF_BOOK = TREE_TRANSPOSITION + ['h2h3', 'h7h6']  # off-book tail after the D02 ancestor


def _arrive_by_opponent(client, auth_headers, sid: str, line: list[str]) -> None:
    """The opponent serves the line's last ply; its decision confirms the root."""
    served = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
        'session_id': sid, 'fen': _fen_after(line[:-1]), 'moves': line[:-1],
    })
    assert served.status_code == 200, served.text
    decision = served.json()
    assert decision['move']['uci'] == line[-1]
    assert decision['drill_route']['status'] == 'root_pending'
    confirmed = client.post(f'/api/drills/{sid}/route-check', headers=auth_headers(), json={
        'current_fen': _fen_after(line), 'current_ply': len(line), 'decision_id': decision['decision_id'],
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()['status'] == 'root_reached'
    assert confirmed.json()['drill_root_reached_ply'] == len(line)


def _post_root_reply(client, auth_headers, sid: str, moves: list[str], fallback):
    with patch('app.opponent_move_controller.choose_move', return_value=fallback) as maia:
        response = client.post('/api/game/next-opponent-move', headers=auth_headers(), json={
            'session_id': sid, 'fen': _fen_after(moves), 'moves': moves,
        })
    assert response.status_code == 200, response.text
    return response.json(), maia


def test_tree_non_registered_in_book_target_prefers_the_tree_route(client, auth_headers):
    from app.opponent_move_controller import ControllerMove

    target = _tree_pick(client, auth_headers, 'white', TREE_IN_BOOK)
    assert get_opening_roots().get_root(target) is None
    response = client.post('/api/drills/start', headers=auth_headers(), json={
        'opening_key': target, 'player_color': 'white', 'engine_elo': 1500,
        'strictness': 'standard', 'route_mode': 'prefer_line', 'line': TREE_IN_BOOK,
    })
    assert response.status_code == 201, response.text
    body = response.json()
    assert body['route_mode'] == 'prefer_line'
    assert body['depth'] == len(TREE_IN_BOOK)
    assert body['opening_name']

    sid = body['session_id']
    assert _served(client, auth_headers, sid, ['g1f3']) == 'g8f6'
    assert _route_status(client, auth_headers, sid, ['g1f3', 'g8f6', 'e2e4']) == 'on_route'
    _arrive_by_opponent(client, auth_headers, sid, TREE_IN_BOOK)

    alternate = _tree_drill(client, auth_headers, target, TREE_IN_BOOK, 'white', 'prefer_line')
    assert _route_status(client, auth_headers, alternate, ['e2e4']) == 'on_route'
    assert _served(client, auth_headers, alternate, ['e2e4']) == 'b8c6'

    # The target stays in the graph, so post-root play keeps structural guidance.
    fallback = ControllerMove(uci='a7a6', san='a6', method='maia3_local')
    reply, maia = _post_root_reply(client, auth_headers, sid, TREE_IN_BOOK + ['e4e5'], fallback)
    maia.assert_not_called()
    assert reply['mode'] == 'ghost'
    assert reply['move']['uci'] == 'f6g4'


def test_tree_off_book_target_follows_the_tail_then_plays_freely(client, auth_headers):
    from app.opponent_move_controller import ControllerMove

    target = _fen_after(TREE_OFF_BOOK)
    assert not routing_view(get_opening_graph()).has_position(target)
    response = client.post('/api/drills/start', headers=auth_headers(), json={
        'opening_key': target, 'player_color': 'white', 'engine_elo': 1500,
        'strictness': 'standard', 'route_mode': 'prefer_line', 'line': TREE_OFF_BOOK,
    })
    assert response.status_code == 201, response.text
    assert response.json()['route_mode'] == 'prefer_line'
    assert response.json()['opening_name']

    sid = response.json()['session_id']
    assert _served(client, auth_headers, sid, ['g1f3']) == 'g8f6'
    assert _served(client, auth_headers, sid, TREE_OFF_BOOK[:3]) == 'd7d5'
    assert _route_status(client, auth_headers, sid, TREE_OFF_BOOK[:5]) == 'on_route'
    _arrive_by_opponent(client, auth_headers, sid, TREE_OFF_BOOK)

    # A known route to the in-book ancestor is accepted; the off-book tail is still preferred.
    alternate = _tree_drill(client, auth_headers, target, TREE_OFF_BOOK, 'white', 'prefer_line')
    assert _route_status(client, auth_headers, alternate, ['d2d4']) == 'on_route'
    assert _served(client, auth_headers, alternate, ['d2d4']) == 'd7d5'
    assert _route_status(client, auth_headers, alternate, ['d2d4', 'd7d5', 'g1f3']) == 'on_route'
    assert _served(client, auth_headers, alternate, ['d2d4', 'd7d5', 'g1f3']) == 'g8f6'
    via_alternate = ['d2d4', 'd7d5', 'g1f3', 'g8f6', 'h2h3']
    assert _route_status(client, auth_headers, alternate, via_alternate) == 'on_route'
    assert _served(client, auth_headers, alternate, via_alternate) == 'h7h6'

    unreachable = _tree_drill(client, auth_headers, target, TREE_OFF_BOOK, 'white', 'prefer_line')
    assert _route_status(client, auth_headers, unreachable, ['a2a4']) == 'failed'

    fallback = ControllerMove(uci='a7a6', san='a6', method='maia3_local')
    reply, maia = _post_root_reply(client, auth_headers, sid, TREE_OFF_BOOK + ['e2e3'], fallback)
    maia.assert_called_once()
    assert reply['mode'] == 'engine'
    assert reply['move']['uci'] == 'a7a6'
