"""Maia3 chooses a drill's first reply where the book has none (g-drill-offbook)."""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import chess
import pytest
from sqlalchemy import text

from app import drill_first_reply, opponent_move_controller
from app.drill_first_reply import (
    FIRST_REPLY_TIME_LIMIT_S,
    FIRST_REPLY_TOP_P,
    MAX_DRAWS,
    choose_first_reply,
    recent_first_replies,
)
from app.fen import active_color, fen_hash
from app.maia3_client import Maia3Error
from app.models import (
    Blunder,
    DrillAssignment,
    GameSession,
    Move,
    OpponentDecision,
    Position,
    SessionMove,
)
from app.opponent_move_controller import ControllerMove
from conftest import TestingSessionLocal
from test_drill_scheduler import NAJDORF, USER, _fen, _full, _save, _ucis

# One opening with no book reply, reached by move orders of six and eight plies.
SCANDINAVIAN = _ucis("e4", "d5", "exd5", "Nf6", "Bc4", "Bg4")
SCANDINAVIAN_LONG = _ucis("e4", "d5", "exd5", "Nf6", "Bb5+", "Bd7", "Bc4", "Bg4")
# No book reply for Black either, but steering offers one transposition, 4...Nf6.
KNIGHTS = _ucis("Nc3", "e5", "e4", "Nc6", "Nf3", "Bc5", "Bb5")
OFF_BOOK = _ucis("Nf3", "Nf6", "d4", "d5", "h3", "h6")


def _then(line: list[str], *sans: str) -> list[str]:
    board = chess.Board(_full(line))
    return [*line, *(board.push_san(san).uci() for san in sans)]


# --- the recent replies ---------------------------------------------------------------


def _drill(db, line, *, hours, color="black", root=6, opening=SCANDINAVIAN, user=USER, **kwargs):
    session = _save(
        db, line, hours=hours, color=color, root=root, target=_fen(opening), **kwargs
    )
    session.user_id = user
    db.commit()
    return session


def _recent(db, line=SCANDINAVIAN, *, color="black", after=0, session_id=None) -> list[str]:
    return recent_first_replies(
        db, session_id=session_id or uuid.uuid4(), user_id=USER, player_color=color,
        opening_key=_fen(SCANDINAVIAN), fen=_full(line), plies_after_opening=after,
    )


def test_the_last_three_different_replies_newest_first(db_session):
    for hours, san in enumerate(("Nf3", "f3", "Ne2", "f3", "f3", "Be2")):
        _drill(db_session, _then(SCANDINAVIAN, san, "Nxd5"), hours=hours)
    expected = [_fen(_then(SCANDINAVIAN, san)) for san in ("Be2", "f3", "Ne2")]
    assert _recent(db_session) == expected


def test_only_earlier_drills_of_this_player_colour_and_opening_count(db_session):
    line = _then(SCANDINAVIAN, "f3")
    current = _drill(db_session, line, hours=9)
    _drill(db_session, line, hours=1, user=USER + 1)
    _drill(db_session, line, hours=2, color="white")
    _drill(db_session, line, hours=3, opening=SCANDINAVIAN[:5], root=5)
    _drill(db_session, line, hours=4, root=None)
    _drill(db_session, SCANDINAVIAN, hours=5)  # Stopped before any reply.
    assert _recent(db_session, session_id=current.id) == []
    _drill(db_session, line, hours=6)
    assert _recent(db_session, session_id=current.id) == [_fen(line)]


def test_a_reply_to_another_first_move_does_not_count(db_session):
    for hours, player_move in enumerate(("f3", "Be2")):
        _drill(
            db_session, _then(SCANDINAVIAN, player_move, "Bf5"), hours=hours, color="white"
        )
    asked = _then(SCANDINAVIAN, "f3")
    assert _recent(db_session, asked, color="white", after=1) == [_fen(_then(asked, "Bf5"))]


@pytest.mark.parametrize("color, extra", [("black", ["f3"]), ("white", ["f3", "Bf5"])])
def test_move_orders_of_another_length_count(db_session, color, extra):
    """Read at the current drill's ply, the longer game would show another position."""
    for hours, (order, reply) in enumerate(
        ((SCANDINAVIAN, extra), (SCANDINAVIAN_LONG, [*extra[:-1], "Be2" if color == "black" else "Bh5"]))
    ):
        assert _fen(order) == _fen(SCANDINAVIAN)
        _drill(db_session, _then(order, *reply), hours=hours, color=color, root=len(order))
    asked = _then(SCANDINAVIAN, *extra[:-1])
    assert len(_recent(db_session, asked, color=color, after=len(extra) - 1)) == 2


def test_only_the_newest_drills_are_searched(db_session, monkeypatch):
    monkeypatch.setattr(drill_first_reply, "LOOKBACK_DRILLS", 2)
    for hours, san in enumerate(("Nf3", "f3", "Ne2")):
        _drill(db_session, _then(SCANDINAVIAN, san), hours=hours)
    assert _recent(db_session) == [_fen(_then(SCANDINAVIAN, san)) for san in ("Ne2", "f3")]


# --- drawing --------------------------------------------------------------------------


class Engine:
    """Scripted draws on a fake clock. A draw over its limit fails there, as a stall does."""

    def __init__(self, monkeypatch, *draws, takes=0.1):
        self.draws = [draw if isinstance(draw, tuple) else (draw, takes) for draw in draws]
        self.now = 100.0
        self.calls: list[dict] = []
        monkeypatch.setattr(drill_first_reply, "monotonic", lambda: self.now)
        monkeypatch.setattr(opponent_move_controller, "choose_move", self.choose_move)

    def choose_move(self, **kwargs) -> ControllerMove:
        self.calls.append(kwargs)
        answer, takes = self.draws[len(self.calls) - 1]
        limit = kwargs["timeout_s"] if kwargs["timeout_s"] is not None else 5.0
        if takes > limit:
            self.now += limit
            raise Maia3Error("engine slow; move abandoned")
        self.now += takes
        if isinstance(answer, Exception):
            raise answer
        move = chess.Board(_full(SCANDINAVIAN)).parse_san(answer)
        return ControllerMove(uci=move.uci(), san=answer, method="maia3_local")


def _choose(*recent: str):
    """``recent`` is newest first."""
    return choose_first_reply(
        fen=_full(SCANDINAVIAN), moves=SCANDINAVIAN, target_elo=1300,
        recent=[_fen(_then(SCANDINAVIAN, san)) for san in recent],
    )


def _result(reply) -> tuple[str, int, bool]:
    return reply.move.san, reply.draws, reply.repeat


def test_a_first_draw_that_is_not_recent_is_played(monkeypatch):
    engine = Engine(monkeypatch, "f3")
    assert _result(_choose("Nf3", "Be2")) == ("f3", 1, False)
    assert engine.calls == [{
        "fen": _full(SCANDINAVIAN), "target_elo": 1300, "moves": SCANDINAVIAN,
        "top_p": FIRST_REPLY_TOP_P, "timeout_s": None,
    }]


def test_recent_draws_are_drawn_again(monkeypatch):
    Engine(monkeypatch, "f3", "Nf3", "Be2")
    assert _result(_choose("f3", "Nf3")) == ("Be2", 3, False)


def test_when_every_draw_is_recent_the_least_recent_one_drawn_is_played(monkeypatch):
    # Ne2 was played longest ago but is not drawn, so it is never put in.
    engine = Engine(monkeypatch, "f3", "Nf3", "f3", "f3", "f3", "Be2")
    assert _result(_choose("f3", "Nf3", "Ne2")) == ("Nf3", MAX_DRAWS, True)
    assert len(engine.calls) == MAX_DRAWS


def test_the_only_plausible_reply_is_repeated(monkeypatch):
    Engine(monkeypatch, *["f3"] * MAX_DRAWS)
    assert _result(_choose("f3")) == ("f3", MAX_DRAWS, True)


def test_each_redraw_gets_only_the_time_left(monkeypatch):
    engine = Engine(monkeypatch, "f3", "f3", "Be2", takes=0.4)
    assert _result(_choose("f3")) == ("Be2", 3, False)
    limits = [call["timeout_s"] for call in engine.calls]
    assert limits[0] is None
    assert limits[1:] == pytest.approx([1.1, 0.7])


def test_a_redraw_that_stalls_ends_at_the_limit_with_the_reply_in_hand(monkeypatch):
    engine = Engine(monkeypatch, ("f3", 0.2), ("Be2", 60.0))
    started = engine.now
    assert _result(_choose("f3")) == ("f3", 1, True)
    assert engine.now - started == pytest.approx(FIRST_REPLY_TIME_LIMIT_S)


def test_a_slow_first_draw_is_played_without_a_redraw(monkeypatch):
    engine = Engine(monkeypatch, ("f3", 3.0), "Be2")
    assert _result(_choose("f3")) == ("f3", 1, True)
    assert len(engine.calls) == 1


@pytest.mark.parametrize("error", [Maia3Error("down"), ValueError("illegal")])
def test_an_engine_error_matters_only_before_the_first_draw(monkeypatch, error):
    Engine(monkeypatch, error)
    with pytest.raises(type(error)):
        _choose("f3")
    Engine(monkeypatch, "Nf3", error, "Be2")
    assert _result(_choose("f3", "Nf3")) == ("Nf3", 1, True)


# --- the endpoint ---------------------------------------------------------------------


@pytest.fixture
def play(client, auth_headers, db_session):
    """Starts drills and asks for opponent moves, as one player."""

    def start(opening, *, color, elo=1500, schedule=True, at=None, **extra) -> uuid.UUID:
        body = {
            "opening_key": _fen(opening), "player_color": color, "engine_elo": elo,
            "strictness": "standard", "strictness_cp": 20, **extra,
        }
        if schedule:
            body["schedule"] = {"kind": "next"}
        response = client.post(
            "/api/drills/start", headers=auth_headers(user_id=USER), json=body
        )
        assert response.status_code == 201, response.text
        session_id = uuid.UUID(response.json()["session_id"])
        row = db_session.get(GameSession, session_id)
        row.drill_state = "root_reached"
        row.drill_root_reached_ply = len(at or opening)
        db_session.commit()
        return session_id

    def ask(session_id, moves, *, sent=None):
        return client.post(
            "/api/game/next-opponent-move", headers=auth_headers(user_id=USER),
            json={
                "session_id": str(session_id), "fen": _full(moves),
                "moves": moves if sent is None else sent,
            },
        )

    return SimpleNamespace(start=start, ask=ask)


@contextmanager
def _maia(moves: list[str], *answers):
    """Maia3 answers these SAN moves in turn. An exception is raised instead."""
    board = chess.Board(_full(moves))
    results = [
        answer if isinstance(answer, Exception)
        else ControllerMove(board.parse_san(answer).uci(), answer, "maia3_local")
        for answer in answers
    ]
    with patch("app.opponent_move_controller.choose_move", side_effect=results) as maia:
        yield maia


def _due_target(db, moves: list[str], san: str) -> int:
    """A Ghost target one opponent move, ``san``, away from the position after ``moves``."""
    line = _then(moves, san)
    ids = []
    for position in (_full(moves), _full(line)):
        row = db.query(Position).filter_by(user_id=USER, fen_hash=fen_hash(position)).first()
        if row is None:
            row = Position(
                user_id=USER, fen_hash=fen_hash(position), fen_raw=position,
                active_color=active_color(position),
            )
            db.add(row)
            db.flush()
        ids.append(row.id)
    db.add(Move(from_position_id=ids[0], move_san=san, to_position_id=ids[1]))
    blunder = Blunder(
        user_id=USER, position_id=ids[1], bad_move_san="bad", best_move_san="good",
        eval_loss_cp=300, created_at=datetime.now(timezone.utc) - timedelta(hours=8),
    )
    db.add(blunder)
    db.commit()
    return blunder.id


def _save_line(db, session_id, line: list[str]) -> None:
    board = chess.Board()
    for index, uci in enumerate(line):
        san = board.san(chess.Move.from_uci(uci))
        board.push_uci(uci)
        db.add(SessionMove(
            session_id=session_id, move_number=index // 2 + 1,
            color="white" if index % 2 == 0 else "black", move_san=san,
            fen_after=board.fen(), segment="drill",
        ))
    db.commit()


def _played(response) -> tuple[str, str, int | None]:
    assert response.status_code == 200, response.text
    body = response.json()
    return body["move"]["san"], body["mode"], body["target_blunder_id"]


def test_a_due_target_waits_for_the_second_reply(play, db_session):
    drill = play.start(SCANDINAVIAN, color="black", elo=1100)
    _due_target(db_session, SCANDINAVIAN, "f3")
    second = _then(SCANDINAVIAN, "Be2", "Bxe2")
    target = _due_target(db_session, second, "Qxe2")

    with _maia(SCANDINAVIAN, "Be2") as maia:
        assert _played(play.ask(drill, SCANDINAVIAN)) == ("Be2", "engine", None)
        assert _played(play.ask(drill, second)) == ("Qxe2", "ghost", target)
    maia.assert_called_once()
    assert maia.call_args.kwargs["target_elo"] == 1100
    assert maia.call_args.kwargs["top_p"] == FIRST_REPLY_TOP_P


@pytest.mark.parametrize(
    "opening, color, player_move, reply, reason",
    [
        (SCANDINAVIAN, "white", ["f3"], "Bh5", "no_book_replies"),
        (OFF_BOOK, "white", ["e3"], "e6", "anchor_off_book"),
        (OFF_BOOK[:5], "white", [], "g6", "anchor_off_book"),
        # Steering offers exactly one move here, 4...Nf6.
        (KNIGHTS, "white", [], "d6", "no_book_replies"),
        # The player's own move transposes into the book, and steering offers two.
        (KNIGHTS, "black", ["Nf6"], "d3", "no_book_replies"),
    ],
)
def test_maia_chooses_even_where_steering_would(
    play, db_session, opening, color, player_move, reply, reason
):
    drill = play.start(opening, color=color, line=opening, route_mode="prefer_line")
    assert db_session.get(DrillAssignment, drill).fallback_reason == reason
    asked = _then(opening, *player_move)
    with _maia(asked, reply):
        assert _played(play.ask(drill, asked)) == (reply, "engine", None)


def test_steering_resumes_at_the_second_reply(play):
    drill = play.start(KNIGHTS, color="white")
    with _maia(KNIGHTS, "Nf6") as maia:
        play.ask(drill, KNIGHTS)
        second = _then(KNIGHTS, "Nf6", "O-O")
        assert _played(play.ask(drill, second)) == ("O-O", "ghost", None)
    maia.assert_called_once()


def test_a_reply_from_an_earlier_drill_is_drawn_again(play, db_session):
    earlier = play.start(SCANDINAVIAN, color="black", at=SCANDINAVIAN_LONG)
    _save_line(db_session, earlier, _then(SCANDINAVIAN_LONG, "f3", "Bh5"))
    drill = play.start(SCANDINAVIAN, color="black")
    with patch("app.api.game.capture") as capture, _maia(SCANDINAVIAN, "f3", "Be2"):
        assert _played(play.ask(drill, SCANDINAVIAN))[0] == "Be2"
        play.ask(drill, SCANDINAVIAN)
    served, replayed = (call.args[2] for call in capture.call_args_list)
    assert (served["drill_first_reply_draws"], served["drill_first_reply_repeat"]) == (2, False)
    # The replay drew nothing.
    assert replayed["replayed"] and replayed["drill_first_reply_draws"] is None


def test_the_same_request_replays_and_a_takeback_draws_again(play, db_session):
    drill = play.start(SCANDINAVIAN, color="white")
    first, other = _then(SCANDINAVIAN, "f3"), _then(SCANDINAVIAN, "Be2")
    with _maia(first, "Bh5") as maia:
        answer = play.ask(drill, first).json()
        assert play.ask(drill, first).json() == answer
    maia.assert_called_once()
    with _maia(other, "Bxe2") as maia:
        assert _played(play.ask(drill, other)) == ("Bxe2", "engine", None)
    assert maia.call_args.kwargs["top_p"] == FIRST_REPLY_TOP_P
    assert db_session.query(OpponentDecision).filter_by(session_id=drill).count() == 2


def test_retry_replays_its_line_and_the_rule_applies_only_off_it(play, db_session):
    line = _then(SCANDINAVIAN, "f3", "Bh5", "g4", "Bg6")
    source = play.start(SCANDINAVIAN, color="white")
    _save_line(db_session, source, line)
    retry = play.start(
        SCANDINAVIAN, color="white", schedule=False, retry_of_session_id=str(source)
    )
    assert db_session.get(DrillAssignment, retry).fallback_reason == "no_book_replies"
    other = _then(SCANDINAVIAN, "Be2")
    with _maia(other, "Bxe2") as maia:
        assert _played(play.ask(retry, line[:7])) == ("Bh5", "ghost", None)
        assert _played(play.ask(retry, line[:9])) == ("Bg6", "ghost", None)
        maia.assert_not_called()
        assert _played(play.ask(retry, other)) == ("Bxe2", "engine", None)
    assert maia.call_args.kwargs["top_p"] == FIRST_REPLY_TOP_P


@pytest.mark.parametrize("case", ["no_known_move", "no_valid_route", "unscheduled", "no history"])
def test_other_drills_keep_the_ghost_first_order(play, db_session, case):
    drill = play.start(SCANDINAVIAN, color="black", schedule=case != "unscheduled")
    if case in ("no_known_move", "no_valid_route"):
        db_session.get(DrillAssignment, drill).fallback_reason = case
        db_session.commit()
    target = _due_target(db_session, SCANDINAVIAN, "f3")
    with _maia(SCANDINAVIAN) as maia:
        response = play.ask(drill, SCANDINAVIAN, sent=[] if case == "no history" else None)
    assert _played(response) == ("f3", "ghost", target)
    maia.assert_not_called()


def test_a_drill_with_a_scheduled_reply_is_unchanged(play, db_session):
    drill = play.start(NAJDORF, color="black")
    row = db_session.get(GameSession, drill)
    route = row.drill_line.split()
    row.drill_root_reached_ply = len(route)
    db_session.commit()
    assert db_session.get(DrillAssignment, drill).fallback_reason is None
    asked = [*route, sorted(m.uci() for m in chess.Board(_full(route)).legal_moves)[0]]
    with patch("app.api.game.choose_first_reply") as choose, _maia(asked, Maia3Error("down")):
        play.ask(drill, asked)
    choose.assert_not_called()


def test_with_maia_down_the_drill_goes_on_as_before(play, db_session):
    down = Maia3Error("engine unavailable (restarting)")
    steered = play.start(KNIGHTS, color="white")
    with _maia(KNIGHTS, down) as maia:
        assert _played(play.ask(steered, KNIGHTS)) == ("Nf6", "ghost", None)

    drill = play.start(SCANDINAVIAN, color="black")
    with _maia(SCANDINAVIAN, down) as maia:
        response = play.ask(drill, SCANDINAVIAN)
    # One wait for the engine, not two.
    maia.assert_called_once()
    assert response.status_code == 503
    assert "restarting" in response.text

    target = _due_target(db_session, SCANDINAVIAN, "f3")
    with _maia(SCANDINAVIAN, down):
        assert _played(play.ask(drill, SCANDINAVIAN)) == ("f3", "ghost", target)


def test_no_transaction_is_open_while_maia_draws(play):
    drill = play.start(SCANDINAVIAN, color="black")
    sessions = []

    def recent(db, **_kwargs):
        sessions.append(db)
        db.execute(text("SELECT 1"))
        return [_fen(_then(SCANDINAVIAN, "f3"))]

    def draw(**_kwargs):
        assert not sessions[0].in_transaction()
        san = "f3" if len(sessions) == 1 else "Be2"
        sessions.append(None)
        move = chess.Board(_full(SCANDINAVIAN)).parse_san(san)
        return ControllerMove(move.uci(), san, "maia3_local")

    with (
        patch("app.api.game.recent_first_replies", side_effect=recent),
        patch("app.opponent_move_controller.choose_move", side_effect=draw) as maia,
    ):
        assert _played(play.ask(drill, SCANDINAVIAN))[0] == "Be2"
    assert maia.call_count == 2


def test_a_target_confirmed_while_the_request_waits_still_counts(play, db_session):
    """The request saw an active drill; the arrival and its ply were saved meanwhile."""
    drill = play.start(SCANDINAVIAN, color="black")
    row = db_session.get(GameSession, drill)
    row.drill_state, row.drill_root_reached_ply = "active", None
    db_session.commit()

    def confirm(*_args):
        with TestingSessionLocal() as other:
            other.execute(
                text(
                    "UPDATE game_sessions SET drill_state = 'root_reached', "
                    "drill_root_reached_ply = 6 WHERE id = :id"
                ),
                {"id": drill.hex},
            )
            other.commit()
        raise ValueError("no route")

    _due_target(db_session, SCANDINAVIAN, "f3")
    with (
        patch("app.api.game.route_map_for_session", side_effect=confirm),
        _maia(SCANDINAVIAN, "Be2"),
    ):
        assert _played(play.ask(drill, SCANDINAVIAN)) == ("Be2", "engine", None)
