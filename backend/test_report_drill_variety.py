"""The before-and-after report on replies actually played (g-acsr)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import DrillAssignment
from scripts.report_drill_variety import (
    BEFORE,
    NOTHING,
    RETRY,
    SCHEDULED,
    SINGLE,
    UNFACED,
    UNREACHED,
    load_drills,
    measure,
    render,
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
