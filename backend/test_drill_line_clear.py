"""The drill finish: clears, best run, terminal fields and "Retry this line"."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import chess
import pytest

from app.fen import normalize_fen
from app.models import (
    DrillVariationClear,
    GameSession,
    OpponentDecision,
    SessionMove,
    encode_uci_line,
)
from app.opening_cache import current_evidence_seq
from app.opponent_move_controller import ControllerMove

# 1.e4 e5 2.Nf3 Nc6 3.Bb5, then the main line. Black is to move at the target, so the
# opponent moves first there for a White player and second for a Black one.
RUY = ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"]
MAIN = RUY + ["a7a6", "b5a4", "g8f6", "e1g1", "f8e7", "f1e1", "b7b5", "a4b3", "d7d6"]
ROOT_PLY = len(RUY)
FINISH = {"white": 11, "black": 10}
USER = 8421


def _full_fen(line: list[str]) -> str:
    board = chess.Board()
    for uci in line:
        board.push_uci(uci)
    return board.fen()


def _fen(line: list[str]) -> str:
    return normalize_fen(_full_fen(line))


TARGET = _fen(RUY)


def _start(client, auth_headers, *, color="white", cp=35, user=USER, target=TARGET, **extra):
    return client.post(
        "/api/drills/start",
        headers=auth_headers(user_id=user),
        json={
            "opening_key": target,
            "player_color": color,
            "engine_elo": 1500,
            "strictness": "standard",
            "strictness_cp": cp,
            **extra,
        },
    )


def _save_moves(db, sid: uuid.UUID, line: list[str]) -> None:
    board = chess.Board()
    for index, uci in enumerate(line):
        san = board.san(chess.Move.from_uci(uci))
        board.push_uci(uci)
        db.add(
            SessionMove(
                session_id=sid,
                move_number=index // 2 + 1,
                color="white" if index % 2 == 0 else "black",
                move_san=san,
                fen_after=board.fen(),
                segment="drill",
            )
        )
    db.commit()


def _drill(client, auth_headers, db, *, line=(), root_ply=ROOT_PLY, **kwargs) -> uuid.UUID:
    """A started drill whose target is confirmed, with ``line`` already saved."""
    response = _start(client, auth_headers, **kwargs)
    assert response.status_code == 201, response.text
    sid = uuid.UUID(response.json()["session_id"])
    row = db.get(GameSession, sid)
    row.drill_state = "root_reached"
    row.drill_root_reached_ply = root_ply
    db.commit()
    _save_moves(db, sid, list(line))
    return sid


def _reply(line: list[str], ply: int) -> dict:
    # The browser sends the board's own FEN, move counters included.
    return {"parent_fen": _full_fen(line[: ply - 1]), "uci": line[ply - 1]}


def _clear(client, auth_headers, sid, ply, reply=None, user=USER):
    body = {"cleared_ply": ply}
    if reply is not None:
        body["reply"] = reply
    return client.post(f"/api/drills/{sid}/clear", headers=auth_headers(user_id=user), json=body)


def _post(client, auth_headers, sid, action, **body):
    return client.post(
        f"/api/drills/{sid}/{action}", headers=auth_headers(user_id=USER), json=body
    )


def _row(db, sid) -> GameSession:
    db.expire_all()
    return db.get(GameSession, sid)


def _variations(db, sid) -> list[tuple[str, int]]:
    db.expire_all()
    rows = db.query(DrillVariationClear).filter(DrillVariationClear.session_id == sid)
    return sorted((r.position_fen, r.cleared_ply) for r in rows)


# --- clearing ---------------------------------------------------------------


@pytest.mark.parametrize("color", ["white", "black"])
def test_clear_is_a_milestone_and_records_its_variation(client, auth_headers, db_session, color):
    sid = _drill(client, auth_headers, db_session, color=color)
    seq = current_evidence_seq(db_session, USER, color)
    ply = FINISH[color]
    first = _clear(client, auth_headers, sid, ply, _reply(MAIN, ply - 5))
    assert first.status_code == 200, first.text
    row = _row(db_session, sid)
    cleared_at = row.drill_cleared_at
    assert cleared_at is not None
    assert (row.drill_state, row.status) == ("root_reached", "active")
    assert current_evidence_seq(db_session, USER, color) == seq
    # For Black the reply that starts the clear is the move into the target itself.
    assert _variations(db_session, sid) == [(_fen(MAIN[: ply - 5]), ply)]
    saved = db_session.query(DrillVariationClear).one()
    assert (saved.user_id, saved.player_color) == (USER, color)
    assert saved.cleared_at is not None

    again = _clear(client, auth_headers, sid, ply, _reply(MAIN, ply - 5))
    assert again.status_code == 200
    assert _row(db_session, sid).drill_cleared_at == cleared_at
    assert len(_variations(db_session, sid)) == 1


@pytest.mark.parametrize("color", ["white", "black"])
@pytest.mark.parametrize("offset", [-2, -1, 1])
def test_clear_refuses_early_or_opponent_plies(client, auth_headers, db_session, color, offset):
    sid = _drill(client, auth_headers, db_session, color=color)
    assert _clear(client, auth_headers, sid, FINISH[color] + offset).status_code == 422
    assert _row(db_session, sid).drill_cleared_at is None


def test_clear_refuses_unknown_boundary_other_users_and_ended_drills(
    client, auth_headers, db_session
):
    unknown = _drill(client, auth_headers, db_session, root_ply=None)
    assert _clear(client, auth_headers, unknown, 11).status_code == 400
    sid = _drill(client, auth_headers, db_session)
    assert _clear(client, auth_headers, sid, 11, user=USER + 1).status_code == 403
    assert _post(client, auth_headers, sid, "abandon").status_code == 200
    assert _clear(client, auth_headers, sid, 11).status_code == 400
    assert _row(db_session, sid).drill_cleared_at is None


def test_slow_clear_survives_an_accuracy_failure(client, auth_headers, db_session):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:13])
    assert _post(client, auth_headers, sid, "fail", terminal_reason="accuracy").status_code == 200
    seq = current_evidence_seq(db_session, USER, "white")
    assert _clear(client, auth_headers, sid, 11, _reply(MAIN, 6)).status_code == 200
    row = _row(db_session, sid)
    assert row.drill_cleared_at is not None
    assert (row.drill_state, row.drill_terminal_reason) == ("failed", "accuracy")
    assert current_evidence_seq(db_session, USER, "white") == seq


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {"parent_fen": TARGET, "uci": "h7h5"},  # legal, not in the book
        {"parent_fen": TARGET, "uci": "a7a4"},  # illegal
        {"parent_fen": "nonsense", "uci": "a7a6"},
        {"uci": 7},
        "a7a6",
        {"parent_fen": _fen(RUY[:4]), "uci": "f1b5"},  # the player's own move
    ],
)
def test_a_bad_reply_never_costs_the_finish(client, auth_headers, db_session, reply):
    sid = _drill(client, auth_headers, db_session)
    assert _clear(client, auth_headers, sid, 11, reply).status_code == 200
    assert _row(db_session, sid).drill_cleared_at is not None
    assert _variations(db_session, sid) == []


def test_reply_into_the_target_must_reach_the_target(client, auth_headers, db_session):
    sid = _drill(client, auth_headers, db_session, color="black")
    italian = {"parent_fen": _fen(RUY[:4]), "uci": "f1c4"}
    assert _clear(client, auth_headers, sid, 10, italian).status_code == 200
    assert _variations(db_session, sid) == []


def test_later_clears_add_rows_and_outlive_takebacks_but_not_the_session(
    client, auth_headers, db_session
):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:13])
    assert _clear(client, auth_headers, sid, 11, _reply(MAIN, 6)).status_code == 200
    cleared_at = _row(db_session, sid).drill_cleared_at
    assert _clear(client, auth_headers, sid, 13, _reply(MAIN, 8)).status_code == 200
    assert _row(db_session, sid).drill_cleared_at == cleared_at
    expected = sorted([(_fen(MAIN[:6]), 11), (_fen(MAIN[:8]), 13)])
    assert _variations(db_session, sid) == expected

    truncated = client.post(
        f"/api/session/{sid}/moves/truncate",
        headers=auth_headers(user_id=USER),
        json={"after_ply": 5, "line_revision": 0},
    )
    assert truncated.status_code == 200, truncated.text
    assert db_session.query(SessionMove).filter(SessionMove.session_id == sid).count() == 5
    assert _variations(db_session, sid) == expected

    db_session.delete(_row(db_session, sid))
    db_session.commit()
    assert _variations(db_session, sid) == []


# --- terminal fields --------------------------------------------------------

ENDINGS = {
    "fail": {"terminal_reason": "accuracy"},
    "natural-end": {"result": "draw"},
    "abandon": {},
}


@pytest.mark.parametrize("action", ENDINGS)
@pytest.mark.parametrize(
    "sent,stored",
    [(11, 11), (5, None), (12, None), (13, None), (-3, None), ("11", None), (None, None), (1e30, None)],
)
def test_terminal_requests_store_only_a_possible_accepted_ply(
    client, auth_headers, db_session, action, sent, stored
):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:12])
    response = _post(client, auth_headers, sid, action, **ENDINGS[action], accepted_ply=sent)
    assert response.status_code == 200, response.text
    assert _row(db_session, sid).drill_accepted_ply == stored


@pytest.mark.parametrize(
    "sent,stored", [(42, 42), (0, 0), (None, None), (-1, None), (1001, None), ("x", None), (True, None)]
)
def test_miss_loss_is_optional_and_survives_abandon(client, auth_headers, db_session, sent, stored):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:11])
    failed = _post(
        client, auth_headers, sid, "fail",
        terminal_reason="accuracy", accepted_ply=9, drill_miss_loss_cp=sent,
    )
    assert failed.status_code == 200, failed.text
    # The published move row disagrees; it must not become the drill's own measurement.
    move = db_session.query(SessionMove).filter_by(session_id=sid, move_number=6, color="white").one()
    move.eval_delta = 777
    db_session.commit()
    assert _post(client, auth_headers, sid, "abandon").status_code == 200
    row = _row(db_session, sid)
    assert (row.drill_miss_loss_cp, row.drill_accepted_ply) == (stored, 9)
    assert (row.drill_state, row.drill_terminal_reason) == ("failed", "accuracy")


def test_outcome_events_say_whether_the_line_was_cleared(client, auth_headers, db_session):
    with patch("app.api.drills.capture") as capture:
        for cleared in (True, False):
            sid = _drill(client, auth_headers, db_session, line=MAIN[:11])
            if cleared:
                assert _clear(client, auth_headers, sid, 11).status_code == 200
            assert _post(client, auth_headers, sid, "abandon").status_code == 200
            assert capture.call_args.args[1] == "drill_abandoned"
            assert capture.call_args.args[2]["cleared"] is cleared


# --- best run ---------------------------------------------------------------


def _history(client, auth_headers, **kwargs) -> tuple[int | None, bool]:
    response = _start(client, auth_headers, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()["best_run"], response.json()["previously_cleared"]


def test_first_drill_has_no_record(client, auth_headers):
    assert _history(client, auth_headers) == (None, False)


@pytest.mark.parametrize(
    "plies,fields,expected",
    [
        (11, {}, (2, False)),  # the last player move has no reply: it is the miss
        (12, {}, (3, True)),
        (11, {"drill_terminal_reason": "natural_end", "drill_state": "failed"}, (3, True)),
        (11, {"drill_cleared_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}, (3, True)),
        (13, {"drill_accepted_ply": 13}, (4, True)),
        (13, {"drill_accepted_ply": 9}, (2, False)),
        (13, {"drill_root_reached_ply": None}, (None, False)),
        (5, {}, (0, False)),
    ],
)
def test_best_run_from_one_earlier_drill(
    client, auth_headers, db_session, plies, fields, expected
):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:plies])
    row = db_session.get(GameSession, sid)
    for name, value in fields.items():
        setattr(row, name, value)
    db_session.commit()
    assert _history(client, auth_headers) == expected


def test_leaving_right_after_the_fifth_good_move_records_five(client, auth_headers, db_session):
    line = MAIN + ["c2c3"]
    sid = _drill(client, auth_headers, db_session, line=line)
    assert _post(client, auth_headers, sid, "abandon", accepted_ply=15).status_code == 200
    assert _history(client, auth_headers) == (5, True)


def test_best_run_uses_tighter_limits_but_first_clear_uses_all(client, auth_headers, db_session):
    _drill(client, auth_headers, db_session, cp=20, line=MAIN[:10])  # run 2, tighter
    _drill(client, auth_headers, db_session, cp=50, line=MAIN[:14])  # run 4, looser
    assert _history(client, auth_headers, cp=35) == (2, True)
    assert _history(client, auth_headers, cp=10) == (None, True)
    assert _history(client, auth_headers, cp=50) == (4, True)


def test_legacy_tier_limit_applies_when_cp_is_missing(client, auth_headers, db_session):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:10])
    row = db_session.get(GameSession, sid)
    row.drill_strictness, row.drill_strictness_cp = "strict", None  # 15 cp
    db_session.commit()
    assert _history(client, auth_headers, cp=15)[0] == 2
    assert _history(client, auth_headers, cp=14)[0] is None


def test_history_is_separate_by_player_colour_target_and_conversion(
    client, auth_headers, db_session
):
    sid = _drill(client, auth_headers, db_session, line=MAIN[:12])
    assert _history(client, auth_headers, color="black") == (None, False)
    assert _history(client, auth_headers, user=USER + 1) == (None, False)
    assert _history(client, auth_headers, target=_fen(RUY[:4] + ["f1c4"])) == (None, False)
    row = db_session.get(GameSession, sid)
    now = datetime.now(timezone.utc)
    row.drill_state, row.is_rated = "converted", True
    row.normal_started_at = row.converted_at = now
    row.rated_start_ply = 5
    db_session.commit()
    assert _history(client, auth_headers) == (None, False)


def test_a_clear_in_passing_counts_as_previously_cleared(client, auth_headers, db_session):
    # Clearing the Ruy Lopez as Black saves the position after 3.Bb5; a drill whose own
    # target is that position is therefore not a first clear.
    knights = RUY[:3]
    sid = _drill(client, auth_headers, db_session, color="black", root_ply=3, target=_fen(knights))
    assert _clear(client, auth_headers, sid, 10, _reply(MAIN, 5)).status_code == 200
    assert _history(client, auth_headers, color="black") == (None, True)


# --- retry ------------------------------------------------------------------


def _next(client, auth_headers, sid, moves):
    fallback = ControllerMove(uci="h7h5", san="h5", method="maia3_local")
    with (
        patch("app.api.game.find_ghost_move", return_value=(None,) * 5) as ghost,
        patch("app.opponent_move_controller.choose_move", return_value=fallback) as maia,
    ):
        response = client.post(
            "/api/game/next-opponent-move",
            headers=auth_headers(user_id=USER),
            json={"session_id": str(sid), "fen": _fen(moves), "moves": moves},
        )
    assert response.status_code == 200, response.text
    return response.json(), ghost, maia


def test_retry_replays_every_saved_reply_then_plays_on(client, auth_headers, db_session):
    # 4...h6 and 5...a5 are not book replies, so only the saved line can produce them.
    line = RUY + ["h7h6", "e1g1", "a7a5", "b1c3", "h6h5", "a2a3"]
    source = _drill(client, auth_headers, db_session, line=line)
    sid = _drill(client, auth_headers, db_session, retry_of_session_id=str(source))
    row = _row(db_session, sid)
    assert row.drill_replay_line == encode_uci_line(line[:10])

    # The copy is what is replayed, so the source drill's rows no longer matter.
    db_session.query(SessionMove).filter(SessionMove.session_id == source).delete()
    db_session.commit()
    for ply in (5, 7, 9):
        body, ghost, maia = _next(client, auth_headers, sid, line[:ply])
        assert body["move"]["uci"] == line[ply]
        assert (body["target_blunder_id"], body["target_blunder_srs"]) == (None, None)
        ghost.assert_not_called()
        maia.assert_not_called()
    decisions = db_session.query(OpponentDecision).filter_by(session_id=sid).all()
    assert len(decisions) == 3
    assert all(d.target_blunder_id is None for d in decisions)

    # Past the end of the saved line, and off it, normal selection takes over.
    for moves in (line, line[:6] + ["d2d3"]):
        _, ghost, _ = _next(client, auth_headers, sid, moves)
        ghost.assert_called_once()


def test_a_retry_that_stops_earlier_keeps_the_whole_line(client, auth_headers, db_session):
    source = _drill(client, auth_headers, db_session, line=MAIN[:12])
    whole = encode_uci_line(MAIN[:12])

    def retry(of, line=()):
        sid = _drill(
            client, auth_headers, db_session, line=line, retry_of_session_id=str(of)
        )
        return sid, _row(db_session, sid).drill_replay_line

    # Missed earlier on the retry, with a different move; then again with nothing saved.
    second, saved = retry(source, MAIN[:6] + ["a2a3"])
    assert saved == whole
    third, saved = retry(second)
    assert saved == whole
    # Another accepted move led to other replies, so the new line is the one to replay.
    other = MAIN[:6] + ["d2d3", "g8f6"]
    fourth, saved = retry(third, other)
    assert saved == whole
    assert retry(fourth)[1] == encode_uci_line(other)


def test_retry_leaves_pre_target_routing_alone(client, auth_headers, db_session):
    other_order = ["g1f3", "b8c6", "e2e4", "e7e5", "f1b5", "a7a6"]
    source = _drill(client, auth_headers, db_session, line=other_order)
    plain = _start(client, auth_headers).json()["session_id"]
    retry = _start(client, auth_headers, retry_of_session_id=str(source)).json()["session_id"]
    served = {_next(client, auth_headers, sid, ["g1f3"])[0]["move"]["uci"] for sid in (plain, retry)}
    assert len(served) == 1


def test_retry_uses_only_the_unbroken_saved_prefix(client, auth_headers, db_session):
    source = _drill(client, auth_headers, db_session, line=MAIN[:12])
    db_session.query(SessionMove).filter_by(session_id=source, move_number=5, color="white").delete()
    db_session.commit()
    sid = _start(client, auth_headers, retry_of_session_id=str(source)).json()["session_id"]
    assert _row(db_session, uuid.UUID(sid)).drill_replay_line == encode_uci_line(MAIN[:8])
    empty = _drill(client, auth_headers, db_session)
    sid = _start(client, auth_headers, retry_of_session_id=str(empty)).json()["session_id"]
    assert _row(db_session, uuid.UUID(sid)).drill_replay_line is None


@pytest.mark.parametrize(
    "mismatch",
    [
        {"user": USER + 1},
        {"color": "black"},
        {"target": _fen(RUY[:4] + ["f1c4"])},
        {"retry_of_session_id": str(uuid.uuid4())},
    ],
)
def test_retry_refuses_a_different_drill(client, auth_headers, db_session, mismatch):
    source = _drill(client, auth_headers, db_session, line=MAIN[:12])
    before = db_session.query(GameSession).count()
    response = _start(client, auth_headers, **{"retry_of_session_id": str(source), **mismatch})
    assert response.status_code == 422
    assert db_session.query(GameSession).count() == before


def test_retry_refuses_a_normal_game(client, auth_headers, create_game_session):
    sid = create_game_session(user_id=USER)
    assert _start(client, auth_headers, retry_of_session_id=sid).status_code == 422
