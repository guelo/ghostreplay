"""The before-and-after report on replies actually played (g-acsr)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.fen import fen_hash
from app.models import Blunder, DrillAssignment, Position, SessionMove
from app.ply_coordinates import ply_after
from scripts.report_drill_variety import (
    BEFORE,
    EXPLICIT,
    FOCUSED,
    GHOST,
    LINE_CLEAR_LIVE,
    LOCAL,
    MAIA,
    NOTHING,
    RETRY,
    SCHEDULED,
    SINGLE,
    STEERED,
    UNFACED,
    UNKNOWN,
    UNREACHED,
    load_drills,
    load_first_replies,
    measure,
    render,
    render_first_replies,
)
from test_drill_scheduler import LINE, NAJDORF, T0, USER, _fen, _routing, _save, _ucis

LIVE = T0 + timedelta(hours=100)
REPLIES = ("Bg5", "Be2", "f3", "Be3", "g3")


def _line(reply: str) -> list[str]:
    return _ucis("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", reply)


def _unscheduled(db, reply, hours, **kwargs):
    """The opening is the target, and the opponent then plays ``reply``."""
    return _save(
        db, _line(reply), hours=hours, **{"root": 10, "target": _fen(NAJDORF), **kwargs}
    )


def _scheduled(db, reply, hours, *, kind="next", draw="weighted", reason=None, root=11):
    """The same moves, with the reply assigned as the target."""
    line = _line(reply)
    target = _fen(NAJDORF) if draw == "fallback" else _fen(line)
    session = _save(db, line, hours=hours, root=root, target=target)
    edge = {} if draw == "fallback" else dict(
        parent_fen=_fen(NAJDORF), reply_uci=line[-1], position_fen=target
    )
    db.add(DrillAssignment(
        session_id=session.id, user_id=USER, player_color="black", kind=kind, draw=draw,
        fallback_reason=reason, anchor_fen=_fen(NAJDORF), anchor_route_mode="auto",
        scheduler_version=1, created_at=session.started_at, **edge,
    ))
    db.commit()
    return session


def _load(db, live=LIVE):
    return load_drills(db, _routing(), since=T0 - timedelta(days=1), scheduler_live=live)


def _period(drills, name):
    return [drill for drill in drills if drill.period == name]


def test_identical_play_measures_the_same_in_both_periods(db_session):
    for index in range(13):
        reply = REPLIES[index % 4 if index < 9 else 0]
        _unscheduled(db_session, reply, index)
        _scheduled(db_session, reply, 100 + index)
    drills = _load(db_session)
    before, after = measure(_period(drills, BEFORE)), measure(_period(drills, SCHEDULED))
    assert before == after
    assert (before.drills, before.windows, before.first_per_window) == (13, 4, 4)
    assert before.repeats_last == (4, 12)


def test_the_period_starts_at_the_first_assignment_by_default(db_session):
    _unscheduled(db_session, "Bg5", 0)
    _scheduled(db_session, "Be2", 50)
    assert [d.period for d in _load(db_session, live=None)] == [BEFORE, SCHEDULED]


def test_drills_that_say_nothing_about_choice_are_separated(db_session):
    retry = _unscheduled(db_session, "Bg5", 0)
    retry.drill_replay_line = " ".join(_line("Bg5"))
    _scheduled(db_session, "Bg5", 101, kind="retry", draw=None)
    _unscheduled(db_session, "Bg5", 1, root=None)
    _scheduled(db_session, "Bg5", 102, root=None)
    drills = _load(db_session)
    for period in (BEFORE, SCHEDULED):
        assert [d.excluded for d in _period(drills, period)] == [RETRY, UNREACHED]
        assert measure(_period(drills, period)).drills == 0


def test_focused_practice_is_separate_and_still_teaches_moves(db_session):
    def focus(session):
        assignment = db_session.get(DrillAssignment, session.id)
        assignment.focus_fen, assignment.focus_line = _fen(NAJDORF), " ".join(NAJDORF)
        db_session.commit()

    for hours in range(12):
        _scheduled(db_session, REPLIES[hours % 5], 100 + hours)
    ordinary = measure(_load(db_session))
    # A retry and a pick keep their own reason. An unreached focused drill is still focused.
    focus(_scheduled(db_session, "Bg5", 105.5, kind="retry", draw=None))
    focus(_scheduled(db_session, "Bg5", 106.5, kind="explicit", draw=None))
    focus(_scheduled(db_session, "Bg5", 107.5))
    focus(_scheduled(db_session, "Bg5", 108.5, root=None))
    drills = _load(db_session)
    assert [d.excluded for d in drills if d.excluded] == [RETRY, EXPLICIT, FOCUSED, FOCUSED]
    # Neither the windows nor the repeat rates notice them; the totals do.
    assert measure(drills) == ordinary and ordinary.windows == 3
    output = render(drills)
    assert "left out: focused practice       2" in output
    assert "other drills: 15" in output

    # White needs a known move at this opening, and only the focused drill supplies one.
    line = _ucis("e4", "c5", "Nf3", "d6")
    white = dict(root=2, target=_fen(line[:2]), color="white", accepted=3)
    taught = _save(db_session, line, hours=200, **white)
    db_session.add(DrillAssignment(
        session_id=taught.id, user_id=USER, player_color="white", kind="next",
        draw="fallback", fallback_reason="no_known_move", anchor_fen=_fen(line[:2]),
        anchor_route_mode="auto", scheduler_version=1, created_at=taught.started_at,
    ))
    db_session.flush()
    focus(taught)
    _save(db_session, line, hours=201, **white)
    assert [d.excluded for d in _load(db_session) if d.group[1] == "white"] == [FOCUSED, None]


def test_guided_replies_never_count(db_session):
    deep = _save(db_session, LINE[:13], root=13, target=_fen(LINE[:13]))
    db_session.add(DrillAssignment(
        session_id=deep.id, user_id=USER, player_color="black", kind="next", draw="weighted",
        anchor_fen=_fen(NAJDORF), anchor_route_mode="auto", parent_fen=_fen(LINE[:12]),
        reply_uci=LINE[12], position_fen=_fen(LINE[:13]), scheduler_version=1,
        created_at=deep.started_at,
    ))
    db_session.commit()
    (drill,) = _load(db_session)
    # 6.Bg5 was played on the way, and only 7.f4 was practised.
    assert drill.faced == (_fen(LINE[:13]),)


@pytest.mark.parametrize("hours", [0, 100])
def test_pool_size_uses_the_moves_known_at_the_time(db_session, hours):
    """White to move at the opening, so what can be chosen depends on earlier play."""
    line = _ucis("e4", "c5", "Nf3", "d6")
    drill = dict(root=2, target=_fen(line[:2]), color="white", accepted=3)
    _save(db_session, line, hours=hours, **drill)
    _save(db_session, line, hours=hours + 1, **drill)
    first, second = _load(db_session)
    assert (first.excluded, second.excluded) == (NOTHING, None)


def test_one_choice_and_no_reply_are_named(db_session):
    from app.drill_scheduler import build_reply_pool
    from app.fen import active_color
    from app.opening_roots import get_opening_roots

    routing = _routing()
    only = next(
        fen for fen in sorted(get_opening_roots()._roots)
        if active_color(fen) == "white"
        and len(build_reply_pool(routing, fen, "black", set()).candidates) == 1
    )
    _save(db_session, NAJDORF, root=10, target=only)
    _save(db_session, NAJDORF, hours=1, root=10, target=_fen(NAJDORF))
    assert {d.excluded for d in _load(db_session)} == {SINGLE, UNFACED}


def test_report_prints_counts_only(db_session):
    for index in range(11):
        _unscheduled(db_session, REPLIES[index % 5], index, reason="accuracy", state="failed")
    output = render(_load(db_session))
    assert "different first replies per 10   5.0" in output
    assert "missed before a clear" in output
    assert str(USER) not in output and _fen(NAJDORF) not in output


# --- the first reply, whoever chose it (g-drill-offbook) ------------------------------

# In the book, with no book reply after it.
END = _ucis("e4", "d5", "exd5", "Nf6", "Bc4", "Bg4")


def _target(db, line: list[str]) -> int:
    fen = _fen(line)
    position = Position(user_id=USER, fen_hash=fen_hash(fen), fen_raw=fen, active_color="black")
    db.add(position)
    db.flush()
    blunder = Blunder(
        user_id=USER, position_id=position.id, bad_move_san="bad", best_move_san="good",
        eval_loss_cp=100, created_at=T0,
    )
    db.add(blunder)
    db.commit()
    return blunder.id


def _chosen(db, session, choices: dict[int, tuple[str | None, int | None]]):
    """Who chose the opponent's move at each ply."""
    for move in db.query(SessionMove).filter_by(session_id=session.id):
        source, target = choices.get(ply_after(move.move_number, move.color), (None, None))
        move.decision_source, move.target_blunder_id = source, target
    db.commit()
    return session


def _end(db, *sans, hours, source="backend_engine", target=None, version=None, **kwargs):
    """A drill of ``END`` as Black, with White's first reply chosen by ``source``."""
    line = _ucis("e4", "d5", "exd5", "Nf6", "Bc4", "Bg4", *sans)
    session = _save(db, line, hours=hours, **{"root": 6, "target": _fen(END), **kwargs})
    if version is not None:
        db.add(DrillAssignment(
            session_id=session.id, user_id=USER, player_color="black", kind="next",
            draw="fallback", fallback_reason="no_book_replies", anchor_fen=_fen(END),
            anchor_route_mode="auto", scheduler_version=version, created_at=session.started_at,
        ))
    return _chosen(db, session, {7: (source, target)})


def _replies(db):
    return load_first_replies(db, _routing(), since=T0 - timedelta(days=1))


def test_the_first_reply_names_who_chose_it(db_session):
    first, second = _target(db_session, LINE[:1]), _target(db_session, LINE[:3])
    ghost = _end(db_session, "f3", "Bh5", "g4", "Bg6", "Nc3", hours=0)
    # The same target twice, then another: one review on the first reply, one later.
    _chosen(db_session, ghost, {
        7: ("ghost_path", first), 9: ("ghost_path", first), 11: ("ghost_path", second),
    })
    for hours, source in enumerate(("ghost_path", "backend_engine", "local_fallback", None), 1):
        _end(db_session, "Be2", hours=hours, source=source)
    _end(db_session, hours=5)  # Left before the reply.
    replies = _replies(db_session)
    assert [r.source for r in replies] == [GHOST, STEERED, MAIA, LOCAL, UNKNOWN, None]
    assert [r.later_targets for r in replies] == [1, 0, 0, 0, 0, 0]
    assert replies[0].reply == _fen(_ucis("e4", "d5", "exd5", "Nf6", "Bc4", "Bg4", "f3"))
    assert not any(r.in_book for r in replies)


def test_a_scheduled_drills_first_reply_is_the_one_after_the_chosen_opening(db_session):
    """The target lies two replies past the opening, so its own ply would miss the first."""
    deep = _save(db_session, LINE[:13], root=13, target=_fen(LINE[:13]))
    db_session.add(DrillAssignment(
        session_id=deep.id, user_id=USER, player_color="black", kind="next", draw="weighted",
        anchor_fen=_fen(NAJDORF), anchor_route_mode="auto", parent_fen=_fen(LINE[:12]),
        reply_uci=LINE[12], position_fen=_fen(LINE[:13]), scheduler_version=2,
        created_at=deep.started_at,
    ))
    _chosen(db_session, deep, {11: ("ghost_path", None), 13: ("backend_engine", None)})
    (reply,) = _replies(db_session)
    assert (reply.reply, reply.source, reply.in_book) == (_fen(LINE[:11]), STEERED, True)
    assert reply.group == (USER, "black", _fen(NAJDORF))


def test_with_the_player_to_move_the_first_reply_answers_their_move(db_session):
    line = _ucis("e4", "d5", "exd5", "Nf6", "Bc4", "Bg4", "f3", "Bh5")
    _save(db_session, line, root=6, target=_fen(END), color="white")
    _save(db_session, line[:7], hours=1, root=6, target=_fen(END), color="white")
    assert [r.reply for r in _replies(db_session)] == [_fen(line), None]


def test_the_new_period_starts_at_the_first_version_2_assignment(db_session):
    _end(db_session, "f3", hours=0)
    _end(db_session, "f3", hours=1, version=1)
    assert [r.after for r in _replies(db_session)] == [False, False]
    _end(db_session, "Be2", hours=2, version=2)
    _end(db_session, "f3", hours=3)
    assert [r.after for r in _replies(db_session)] == [False, False, True, True]


def test_retries_are_left_out_and_early_clears_are_unknown(db_session):
    retry = _end(db_session, "f3", hours=0, version=2)
    db_session.get(DrillAssignment, retry.id).kind = "retry"
    db_session.get(DrillAssignment, retry.id).draw = None
    saved_line = _end(db_session, "f3", hours=1)
    saved_line.drill_replay_line = " ".join(END)
    early = _end(db_session, "f3", hours=2)
    cleared = _end(db_session, "f3", hours=3)
    cleared.started_at = LINE_CLEAR_LIVE + timedelta(hours=1)
    cleared.drill_cleared_at = cleared.started_at
    db_session.commit()
    assert early.started_at.replace(tzinfo=T0.tzinfo) < LINE_CLEAR_LIVE
    assert [r.cleared for r in _replies(db_session)] == [None, True]


def _section(output: str, title: str, label: str) -> dict[str, list[str]]:
    """One table of the output: each figure's before and after columns."""
    table = output.split(title)[1].split(f"  {label}")[1].splitlines()[1:]
    rows = {}
    for line in table:
        if not line.startswith("    "):
            break
        rows[line[4:36].strip()] = [line[36:56].strip(), line[56:].strip()]
    return rows


def test_the_table_compares_periods_without_pooling(db_session):
    # Before: one reply every time. After: two in turn, and one opening is new.
    for index in range(12):
        _end(db_session, "f3", hours=index, source="ghost_path")
        _end(db_session, ("f3", "Be2")[index % 2], hours=100 + index, version=2)
    other = _ucis("e4", "d5", "exd5", "Nf6", "Bc4")
    _save(db_session, other, hours=120, root=5, target=_fen(other), color="white")
    _unscheduled(db_session, "Bg5", 0)
    output = render_first_replies(_replies(db_session))

    everything = _section(output, "no book reply", "all openings")
    matched = _section(output, "no book reply", "drilled in both periods (1)")
    assert everything["drills"] == ["12", "13"]
    assert matched["drills"] == ["12", "12"]
    assert matched["different replies per 10"] == ["1.0 (3 windows)", "2.0 (3 windows)"]
    assert matched["same reply as last drill"] == ["11/11 (100%)", "0/11 (0%)"]
    assert matched[f"chosen by: {MAIA}"] == ["0/12 (0%)", "12/12 (100%)"]
    assert "most new drills of one opening drilled before too: 12" in output
    # The opening with book replies has its own table, and only one period.
    assert _section(output, "with book replies", "all openings")["drills"] == ["1", "0"]
    assert "drilled in both periods (0): no drills" in output
    assert str(USER) not in output and _fen(END) not in output
