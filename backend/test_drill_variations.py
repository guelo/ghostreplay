"""Clears, bests and the retry flag for each book reply (g-6sdva)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import chess
import pytest
from sqlalchemy.exc import OperationalError

from app.api import drills
from app.drill_steering import reference_opening_reply
from app.drill_variations import (
    NO_HISTORY,
    DrillOutcome,
    VariationHistory,
    classify_clear,
    fold_outcomes,
    load_variation_histories,
)
from app.fen import normalize_fen
from app.models import DrillVariationClear, GameSession, SessionMove
from app.opening_densify import routing_view
from app.opening_graph import get_opening_graph
from scripts.backfill_drill_variation_clears import run_backfill

USER = 9417
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def _ucis(*sans: str) -> list[str]:
    board = chess.Board()
    return [board.push_san(san).uci() for san in sans]


# The design's example. White's 6.Bg5 delivers the target, so Black moves first there.
NAJDORF = _ucis(
    "e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6",
    "Bg5", "e6", "f4", "Qc7", "Qf3", "b5", "O-O-O", "b4", "e5", "Bb7", "Ncb5",
)
ROOT = 11


def _full(line: list[str]) -> str:
    board = chess.Board()
    for uci in line:
        board.push_uci(uci)
    return board.fen()


def _at(ply: int, line: list[str] = NAJDORF) -> str:
    return normalize_fen(_full(line[:ply]))


BG5, F4, QF3, CASTLES = (_at(ply) for ply in (11, 13, 15, 17))


def _routing():
    return routing_view(get_opening_graph())


def _drill(
    db, *, line=NAJDORF[:16], hours=0, target=BG5, root=ROOT, color="black", cp=20,
    accepted=None, reason=None, loss=None, cleared_at=None, state=None, user=USER,
) -> GameSession:
    session = GameSession(
        id=uuid.uuid4(), user_id=user, started_at=T0 + timedelta(hours=hours),
        status="active", engine_elo=1500, blunder_recorded=False, is_rated=False,
        player_color=color, session_mode="drill",
        drill_state=state or ("failed" if reason else "root_reached"),
        drill_opening_key=target, drill_root_reached_ply=root, drill_strictness="standard",
        drill_strictness_cp=cp, drill_accepted_ply=accepted, drill_terminal_reason=reason,
        drill_miss_loss_cp=loss, drill_cleared_at=cleared_at,
        drill_line=" ".join(line[:root]) if root else None,
    )
    db.add(session)
    db.flush()
    board = chess.Board()
    for index, uci in enumerate(line):
        san = board.san(chess.Move.from_uci(uci))
        board.push_uci(uci)
        db.add(
            SessionMove(
                session_id=session.id, move_number=index // 2 + 1,
                color="white" if index % 2 == 0 else "black", move_san=san,
                fen_after=board.fen(), segment="drill",
            )
        )
    db.commit()
    return session


def _histories(db, color="black", **kwargs) -> dict[str, VariationHistory]:
    return load_variation_histories(
        db, _routing(), user_id=USER, player_color=color, **kwargs
    )


def _summary(history: VariationHistory) -> tuple[int, int, bool]:
    return history.best_run, history.clear_count, history.missed_last_time


def _headers(auth_headers):
    return auth_headers(user_id=USER)


def _clear(client, auth_headers, session, ply, line=NAJDORF):
    response = client.post(
        f"/api/drills/{session.id}/clear",
        headers=_headers(auth_headers),
        json={
            "cleared_ply": ply,
            "reply": {"parent_fen": _full(line[: ply - 6]), "uci": line[ply - 6]},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- overlapping challenges ---------------------------------------------------


def test_example_line_stays_in_the_book_as_the_design_assumes():
    for ply in (11, 13, 15, 17):
        assert reference_opening_reply(_routing(), _full(NAJDORF[: ply - 1]), NAJDORF[ply - 1])


def test_each_reply_counts_the_same_moves_from_its_own_start(db_session):
    _drill(db_session, line=NAJDORF[:17], accepted=16)
    histories = _histories(db_session)
    assert {k: _summary(v) for k, v in histories.items()} == {
        BG5: (3, 1, False), F4: (2, 0, False), QF3: (1, 0, False),
    }


def test_later_moves_clear_the_next_replies(db_session):
    _drill(db_session, line=NAJDORF[:20], accepted=20)
    histories = _histories(db_session)
    assert [_summary(histories[k]) for k in (BG5, F4, QF3, CASTLES)] == [
        (3, 1, False), (3, 1, False), (3, 1, False), (2, 0, False),
    ]


def test_a_later_miss_belongs_only_to_the_reply_just_faced(db_session):
    _drill(db_session, line=NAJDORF[:18], accepted=16, reason="accuracy")
    assert {k: _summary(v) for k, v in _histories(db_session).items()} == {
        BG5: (3, 1, False), F4: (2, 0, False), QF3: (1, 0, False), CASTLES: (0, 0, True),
    }


def test_a_miss_before_the_finish_also_marks_the_target(db_session):
    _drill(db_session, line=NAJDORF[:14], accepted=12, reason="accuracy")
    assert {k: _summary(v) for k, v in _histories(db_session).items()} == {
        BG5: (1, 0, True), F4: (0, 0, True),
    }


def test_a_first_move_miss_marks_the_target_once(db_session):
    _drill(db_session, line=NAJDORF[:12], reason="accuracy")
    assert {k: _summary(v) for k, v in _histories(db_session).items()} == {BG5: (0, 0, True)}


def test_partial_runs_never_combine(db_session):
    _drill(db_session, line=NAJDORF[:14], accepted=14)
    _drill(db_session, line=NAJDORF[:12], accepted=12, hours=1)
    assert _summary(_histories(db_session)[BG5]) == (2, 0, False)


def test_an_opponent_first_target_is_separate_from_the_first_reply(db_session):
    # After 5...a6 White moves first, so the finish needs one more ply.
    a6 = _at(10)
    _drill(db_session, line=NAJDORF[:14], target=a6, root=10, accepted=14)
    histories = _histories(db_session)
    assert _summary(histories[a6]) == (2, 0, False)
    assert _summary(histories[BG5]) == (2, 0, False)
    _drill(db_session, line=NAJDORF[:14], hours=1, accepted=12, reason="accuracy")
    histories = _histories(db_session)
    assert histories[BG5].missed_last_time and not histories[a6].missed_last_time


def test_transposed_routes_share_history_within_one_colour(db_session):
    other = _ucis(
        "Nf3", "c5", "e4", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", "Bg5", "e6", "f4", "Qc7",
    )
    longer_target = _at(11, other)
    assert longer_target == BG5
    _drill(db_session, line=other, accepted=14)
    _drill(db_session, line=NAJDORF[:12], accepted=12, reason=None, hours=1)
    assert _summary(_histories(db_session)[BG5]) == (2, 0, False)
    assert _histories(db_session, color="white") == {}


def test_past_the_book_starts_nothing_but_an_open_challenge_finishes(db_session):
    # 7.a3 is not a book reply; 6.Bg5 is still cleared by the moves around it.
    line = NAJDORF[:12] + ["a2a3", "h7h6", "a3a4", "b7b6"]
    assert reference_opening_reply(_routing(), _full(line[:12]), "a2a3") is None
    _drill(db_session, line=line, accepted=16)
    assert {k: _summary(v) for k, v in _histories(db_session).items()} == {BG5: (3, 1, False)}


def test_older_drills_count_answered_moves(db_session):
    _drill(db_session, line=NAJDORF[:17])
    _drill(db_session, line=NAJDORF[:16], hours=1, reason="natural_end")
    history = _histories(db_session)[BG5]
    assert (_summary(history), history.last_cleared_at) == ((3, 2, False), None)


def test_unconfirmed_and_converted_drills_are_skipped(db_session):
    _drill(db_session, root=None)
    row = _drill(db_session, accepted=16)
    row.drill_state, row.is_rated = "converted", True
    row.normal_started_at = row.converted_at = T0
    row.rated_start_ply = ROOT
    db_session.commit()
    assert _histories(db_session) == {}


def test_reading_one_position_matches_the_whole_history(db_session):
    _drill(db_session, line=NAJDORF[:18], accepted=16, reason="accuracy")
    _drill(db_session, line=NAJDORF[:14], accepted=12, reason="accuracy", cp=50, hours=1)
    a6 = _at(10)
    _drill(db_session, line=NAJDORF[:16], target=a6, root=10, accepted=16, hours=2)
    whole = _histories(db_session)
    assert a6 in whole
    for position, history in whole.items():
        assert _histories(db_session, position=position) == {position: history}
    assert _histories(db_session, position=_at(1)) == {}


# --- the retry flag -----------------------------------------------------------


def _cleared(cp: int) -> DrillOutcome:
    return DrillOutcome(limit_cp=cp, runs={"p": 3}, clears={"p": None})


def _missed(cp: int, loss: int | None) -> DrillOutcome:
    return DrillOutcome(limit_cp=cp, missed=frozenset({"p"}), miss_loss_cp=loss)


@pytest.mark.parametrize(
    "clears,cp,loss,flagged",
    [
        ([], 20, None, True),
        ([50], 20, 30, False),
        ([50], 20, 50, False),
        ([50], 20, 51, True),
        ([50], 20, 500, True),
        ([50], 0, None, False),
        ([50, 20], 20, 30, True),
        ([20, 50], 20, 30, False),
        ([20], 20, None, True),
        ([20], 50, None, True),
    ],
)
def test_a_miss_is_judged_by_the_most_recent_clear(clears, cp, loss, flagged):
    outcomes = [_cleared(limit) for limit in clears] + [_missed(cp, loss)]
    history = fold_outcomes(outcomes)["p"]
    assert history.missed_last_time is flagged
    assert history.clear_count == len(clears)
    # Any later clear resolves it, whatever its limit.
    assert not fold_outcomes([*outcomes, _cleared(50)])["p"].missed_last_time


def test_a_miss_that_does_not_qualify_leaves_an_earlier_flag():
    outcomes = [_cleared(50), _missed(50, 80), _missed(20, 30)]
    assert fold_outcomes(outcomes)["p"].missed_last_time


def test_the_legacy_tier_supplies_a_missing_limit(db_session):
    row = _drill(db_session, accepted=16)
    row.drill_strictness, row.drill_strictness_cp = "strict", None
    db_session.commit()
    assert _histories(db_session)[BG5].last_clear_cp == 15


@pytest.mark.parametrize("reason", [None, "natural_end"])
def test_quits_and_natural_ends_raise_the_best_and_keep_the_flag(db_session, reason):
    _drill(db_session, line=NAJDORF[:12], reason="accuracy")
    _drill(db_session, line=NAJDORF[:14], accepted=14, reason=reason, hours=1)
    assert _summary(_histories(db_session)[BG5]) == (2, 0, True)


def test_order_is_by_start_even_when_an_old_drill_ends_last(db_session):
    missed = _drill(db_session, line=NAJDORF[:12], reason="accuracy")
    _drill(db_session, accepted=16, hours=1)
    missed.status, missed.result = "ended", "drill_abandon"
    missed.ended_at = T0 + timedelta(hours=9)
    db_session.commit()
    assert _summary(_histories(db_session)[BG5]) == (3, 1, False)


def test_a_clear_then_a_miss_at_one_position_in_one_drill_ends_missed():
    outcome = DrillOutcome(
        limit_cp=20, runs={"p": 3}, clears={"p": None}, missed=frozenset({"p"})
    )
    assert _summary(fold_outcomes([outcome])["p"]) == (3, 1, True)


# --- what a clear means -------------------------------------------------------

DAY = timedelta(hours=24)


@pytest.mark.parametrize(
    "history,gap,kind",
    [
        (NO_HISTORY, None, "first"),
        (VariationHistory(best_run=1, missed_last_time=True), None, "first"),
        (VariationHistory(3, 1, True, 20, T0), timedelta(minutes=1), "recovery"),
        (VariationHistory(3, 1, True, 20, T0), 7 * DAY, "recovery"),
        (VariationHistory(3, 1, True, 20, None), DAY, "recovery"),
        (VariationHistory(3, 1, False, 20, T0), DAY - timedelta(minutes=1), "repeat"),
        (VariationHistory(3, 1, False, 20, T0), DAY, "return"),
        (VariationHistory(3, 1, False, 20, None), 9 * DAY, "repeat"),
    ],
)
def test_clear_kinds_in_priority_order(history, gap, kind):
    assert classify_clear(history, T0 + (gap or timedelta(0)))[0] == kind


def test_an_unknown_time_never_borrows_an_older_one(db_session):
    _drill(db_session, accepted=16, cleared_at=T0)
    _drill(db_session, accepted=16, hours=200)
    assert _histories(db_session)[BG5].last_cleared_at is None


def test_clear_response_reports_the_change_once(client, auth_headers, db_session):
    first = _drill(db_session, line=NAJDORF[:16])
    body = _clear(client, auth_headers, first, 16)
    assert body["finish"] == body["variation"]
    assert body["finish"] == {
        "position_fen": BG5, "is_new": True, "kind": "first", "elapsed_seconds": None,
        "progress": {"best_run": 3, "clear_count": 1, "missed_last_time": False},
    }
    again = _clear(client, auth_headers, first, 16)
    assert again["finish"] == {**body["finish"], "is_new": False}

    deeper = _clear(client, auth_headers, first, 18)
    assert deeper["finish"] is None
    assert (deeper["variation"]["position_fen"], deeper["variation"]["kind"]) == (F4, "first")

    second = _drill(db_session, line=NAJDORF[:16], hours=1)
    body = _clear(client, auth_headers, second, 16)
    assert body["finish"]["kind"] == "repeat"
    assert body["finish"]["progress"]["clear_count"] == 2


def test_a_finish_that_is_also_a_variation_reads_history_once(
    client, auth_headers, db_session, monkeypatch
):
    reads = []

    def counted(*args, **kwargs):
        reads.append(kwargs["position"])
        return load_variation_histories(*args, **kwargs)

    monkeypatch.setattr(drills, "load_variation_histories", counted)
    body = _clear(client, auth_headers, _drill(db_session, line=NAJDORF[:16]), 16)
    assert body["finish"] == body["variation"]
    assert reads == [BG5]


def test_a_failed_history_read_still_reports_the_saved_clear(
    client, auth_headers, db_session, monkeypatch
):
    def broken(*_args, **_kwargs):
        raise OperationalError("select", {}, Exception("timeout"))

    session = _drill(db_session, line=NAJDORF[:16])
    with monkeypatch.context() as patched:
        patched.setattr(drills, "load_variation_histories", broken)
        body = _clear(client, auth_headers, session, 16)
    assert body["drill_cleared_at"] is not None
    assert (body["finish"], body["variation"]) == (None, None)
    db_session.expire_all()
    assert db_session.get(GameSession, session.id).drill_cleared_at is not None
    assert list(_rows(db_session, session)) == [BG5]


def test_recovery_and_return_come_from_the_drills_before(client, auth_headers, db_session):
    long_ago = datetime.now(timezone.utc) - timedelta(days=8, minutes=5)
    _drill(db_session, accepted=16, cleared_at=long_ago)
    body = _clear(client, auth_headers, _drill(db_session, hours=1), 16)
    assert body["finish"]["kind"] == "return"
    assert body["finish"]["elapsed_seconds"] // 86400 == 8

    _drill(db_session, line=NAJDORF[:12], reason="accuracy", hours=2)
    body = _clear(client, auth_headers, _drill(db_session, hours=3), 16)
    assert body["finish"]["kind"] == "recovery"
    assert not body["finish"]["progress"]["missed_last_time"]


def test_a_clear_in_passing_is_not_a_later_targets_first(client, auth_headers, db_session):
    # Reconstructed from an older drill of another target, with no saved row or time.
    _drill(db_session, line=NAJDORF[:17], target=_at(9), root=9)
    body = _clear(client, auth_headers, _drill(db_session, hours=1), 16)
    assert body["finish"]["kind"] == "repeat"


def test_a_target_outside_the_book_still_has_a_finish(client, auth_headers, db_session):
    line = ["a2a3", "h7h5", "a3a4", "h5h4", "a1a3", "h8h5", "a3h3", "h5a5", "b1c3"]
    target = _at(3, line)
    assert reference_opening_reply(_routing(), _full(line[:2]), "a3a4") is None
    body = _clear(
        client, auth_headers,
        _drill(db_session, line=line[:8], target=target, root=3), 8, line,
    )
    assert body["variation"] is None
    assert (body["finish"]["position_fen"], body["finish"]["kind"]) == (target, "first")


def test_progress_covers_earlier_drills_only(client, auth_headers, db_session):
    _drill(db_session, line=NAJDORF[:18], accepted=16, reason="accuracy")
    current = _drill(db_session, line=NAJDORF[:12], accepted=12, hours=1)
    _drill(db_session, accepted=16, hours=2)
    url = f"/api/drills/{current.id}/progress"
    response = client.get(url, headers=_headers(auth_headers))
    assert response.status_code == 200, response.text
    assert response.json()["variations"] == {
        BG5: {"best_run": 3, "clear_count": 1, "missed_last_time": False},
        F4: {"best_run": 2, "clear_count": 0, "missed_last_time": False},
        QF3: {"best_run": 1, "clear_count": 0, "missed_last_time": False},
        CASTLES: {"best_run": 0, "clear_count": 0, "missed_last_time": True},
    }
    assert client.get(url, headers=auth_headers(user_id=USER + 1)).status_code == 403


# --- lost requests and older drills -------------------------------------------


def _rows(db, session) -> dict[str, tuple[int, datetime | None]]:
    db.expire_all()
    rows = db.query(DrillVariationClear).filter_by(session_id=session.id)
    return {row.position_fen: (row.cleared_ply, row.cleared_at) for row in rows}


@pytest.mark.parametrize(
    "action,body",
    [("fail", {"terminal_reason": "accuracy"}), ("natural-end", {"result": "draw"}), ("abandon", {})],
)
def test_ending_a_drill_saves_the_clears_that_were_lost(
    client, auth_headers, db_session, action, body
):
    session = _drill(db_session, line=NAJDORF[:20])
    _clear(client, auth_headers, session, 16)
    response = client.post(
        f"/api/drills/{session.id}/{action}",
        headers=_headers(auth_headers), json={**body, "accepted_ply": 18},
    )
    assert response.status_code == 200, response.text
    rows = _rows(db_session, session)
    assert {position: ply for position, (ply, _) in rows.items()} == {BG5: 16, F4: 18}
    assert rows[BG5][1] is not None
    # When the lost one was earned is unknown, so it stays that way.
    assert rows[F4][1] is None


def test_a_takeback_keeps_the_clear_and_replaying_it_adds_nothing(
    client, auth_headers, db_session
):
    session = _drill(db_session, line=NAJDORF[:18])
    _clear(client, auth_headers, session, 16)
    _clear(client, auth_headers, session, 18)
    db_session.query(SessionMove).filter(
        SessionMove.session_id == session.id, SessionMove.move_number > 6
    ).delete()
    db_session.commit()
    assert _summary(_histories(db_session)[F4]) == (3, 1, False)
    replayed = _clear(client, auth_headers, session, 18)
    assert replayed["variation"]["is_new"] is False
    assert _summary(_histories(db_session)[F4]) == (3, 1, False)


def test_backfill_is_dry_by_default_and_repeatable(db_session):
    timed = _drill(db_session, line=NAJDORF[:17], cleared_at=T0)
    db_session.add(
        DrillVariationClear(
            session_id=timed.id, user_id=USER, player_color="black",
            position_fen=BG5, cleared_ply=16, cleared_at=T0,
        )
    )
    old = _drill(db_session, line=NAJDORF[:19], hours=1)
    recent = _drill(db_session, line=NAJDORF[:19], hours=50)
    before = _histories(db_session)
    cutoff = T0 + timedelta(hours=40)
    assert run_backfill(db_session, started_before=cutoff, apply=False) == (2, 1, 2)
    assert _rows(db_session, old) == {}
    assert run_backfill(db_session, started_before=cutoff, apply=True) == (2, 1, 2)
    assert run_backfill(db_session, started_before=cutoff, apply=True) == (2, 0, 0)
    assert _rows(db_session, old) == {BG5: (16, None), F4: (18, None)}
    assert len(_rows(db_session, timed)) == 1 and _rows(db_session, recent) == {}
    # The rows only repeat what reading already reconstructed.
    assert _histories(db_session) == before


# --- the book reply the browser is told about ---------------------------------


def test_opponent_moves_name_the_book_reply_and_replay_the_same(
    client, auth_headers, db_session
):
    # A saved line decides the replies, so both kinds are certain.
    line = NAJDORF[:13] + ["h7h6", "a2a3"]
    session = _drill(db_session, line=NAJDORF[:12])
    session.drill_replay_line = " ".join(line)
    db_session.commit()

    def move(moves):
        response = client.post(
            "/api/game/next-opponent-move",
            headers=_headers(auth_headers),
            json={"session_id": str(session.id), "fen": _full(moves), "moves": moves},
        )
        assert response.status_code == 200, response.text
        return response.json()

    served = move(line[:12])
    assert (served["move"]["uci"], served["book_reply_fen"]) == ("f2f4", F4)
    assert move(line[:12]) == served
    off_book = move(line[:14])
    assert (off_book["move"]["uci"], off_book["book_reply_fen"]) == ("a2a3", None)
