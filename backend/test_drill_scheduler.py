"""Which reply a drill practises, and the route that must pass through it (g-acsr)."""
from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import chess
import pytest

from app.drill_practice import DrillStart, PracticeHistory, load_practice_history
from app.drill_scheduler import (
    Anchor,
    Candidate,
    Focus,
    InvalidSchedule,
    RecentAssignment,
    ReplyEdge,
    _least_recent_edge,
    _line_to_anchor,
    _need,
    _route_map,
    _shortest_line,
    build_reply_pool,
    candidate_weight,
    choose_candidate,
    plan_next_drill,
)
from app.drill_steering import (
    MAX_DRILL_LINE_PLY,
    DrillStructuralMove,
    guide_sans,
    opponent_route_move,
    reference_opening_reply,
    route_allows_history,
    route_preserving_moves,
)
from app.drill_variations import VariationHistory
from app.fen import active_color, normalize_fen
from app.models import DrillAssignment, GameSession, SessionMove
from app.opening_densify import RoutingView, routing_view
from app.opening_graph import OpeningGraph, OpeningGraphNode, get_opening_graph
from app.opening_roots import get_opening_roots

USER = 9611
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def _ucis(*sans: str) -> list[str]:
    board = chess.Board()
    return [board.push_san(san).uci() for san in sans]


def _full(line: list[str]) -> str:
    board = chess.Board()
    for uci in line:
        board.push_uci(uci)
    return board.fen()


def _fen(line: list[str]) -> str:
    return normalize_fen(_full(line))


START = _fen([])
ENGLISH = _ucis("c4", "e5")
NAJDORF = _ucis("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6")
BG5 = _ucis("e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", "Bg5")
# Small, and rich in transpositions.
CATALAN = _ucis("d4", "Nf6", "c4", "e6", "g3")
RUY = _ucis("e4", "e5", "Nf3", "Nc6", "Bb5")


def _routing() -> RoutingView:
    return routing_view(get_opening_graph())


def _edge(line: list[str]) -> ReplyEdge:
    parent = _fen(line[:-1])
    return ReplyEdge(parent, reference_opening_reply(_routing(), parent, line[-1]))


def _auto(line: list[str]) -> Anchor:
    return Anchor(_fen(line), None, "auto")


# --- the constrained route ------------------------------------------------------------


def test_a_transposition_cannot_skip_the_anchor_or_the_assigned_reply():
    routing = _routing()
    route = _ucis("c4", "e5", "Nc3", "Nf6")
    route_map = _route_map(routing, _auto(ENGLISH), None, _edge(route), route)
    after_c4 = _fen(route[:1])
    assert [m.san for m in route_preserving_moves(routing, route_map, after_c4)] == ["e5"]
    assert opponent_route_move(routing, route_map, after_c4).san == "e5"
    # 1.c4 Nf6 2.Nc3 e5 reaches the same position, and is neither served nor accepted.
    bypass = _ucis("c4", "Nf6", "Nc3", "e5")
    assert _fen(bypass) == _fen(route)
    assert route_allows_history(routing, route_map, route)
    assert not route_allows_history(routing, route_map, bypass)
    assert guide_sans(routing, route_map, START) == ["c4", "e5", "Nc3", "Nf6"]


def _check_every_path(routing, route_map, required: list[str]) -> None:
    """No allowed path misses a required position, and none gets stuck."""
    target = route_map.target_fen
    reaches: dict[tuple[str, int], bool] = {}

    def walk(fen: str, passed: int) -> None:
        if passed < len(required) and fen == required[passed]:
            passed += 1
        if (fen, passed) in reaches:
            return
        reaches[fen, passed] = True
        if fen == target:
            assert passed == len(required), "a required position was skipped"
            return
        moves = route_map.forward_moves[fen]
        assert moves, "dead end"
        for move in moves:
            walk(move.resulting_fen, passed)

    walk(START, 0)


def test_random_routes_always_pass_every_required_position():
    routing = _routing()
    rng = random.Random(20261228)
    roots = sorted(get_opening_roots()._roots)
    checked = with_focus = 0
    while checked < 60:
        anchor = Anchor(rng.choice(roots), None, "auto")
        color = rng.choice(("white", "black"))
        pool = build_reply_pool(routing, anchor.fen, color)
        if not pool.candidates:
            continue
        prefix = _line_to_anchor(routing, anchor)
        focus = None
        if rng.random() < 0.5:
            focus_fen = rng.choice(sorted(pool.distances))
            below = build_reply_pool(routing, focus_fen, color)
            if focus_fen != anchor.fen and below.candidates:
                focus = Focus(focus_fen, prefix + _shortest_line(pool, focus_fen, None, rng))
                pool, prefix = below, focus.line
        candidate = pool.candidates[rng.choice(sorted(pool.candidates))]
        edge = rng.choice(candidate.edges)
        route = [*prefix, *_shortest_line(pool, edge.parent_fen, None, rng), edge.reply.uci]
        route_map = _route_map(routing, anchor, focus, edge, route)
        required = [anchor.fen, *([focus.fen] if focus else []), edge.parent_fen]
        _check_every_path(routing, route_map, list(dict.fromkeys(required)))
        assert route_allows_history(routing, route_map, route)
        checked += 1
        with_focus += focus is not None
    assert with_focus >= 10


def test_a_player_transposition_through_every_required_position_is_accepted():
    routing = _routing()
    route = [*NAJDORF, *_ucis(*"e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Bg5".split())[10:]]
    route_map = _route_map(routing, _auto(NAJDORF), None, _edge(route), route)
    other = [m for m in route_map.forward_moves[_fen(NAJDORF[:1])] if m.uci != NAJDORF[1]]
    assert other, "the Najdorf has more than one move order"
    after = other[0].resulting_fen
    guide = guide_sans(routing, route_map, after)
    assert guide[-1] == "Bg5"
    board = chess.Board(f"{after} 0 1")
    positions = [normalize_fen(board.fen())]
    for san in guide:
        board.push_san(san)
        positions.append(normalize_fen(board.fen()))
    assert _fen(NAJDORF) in positions


def _tiny_graph(lines: list[list[str]]) -> OpeningGraph:
    nodes: dict[str, OpeningGraphNode] = {}

    def node(fen: str) -> OpeningGraphNode:
        return nodes.setdefault(fen, OpeningGraphNode(fen=fen, side_to_move=active_color(fen)))

    for line in lines:
        for ply, uci in enumerate(line):
            parent, child = node(_fen(line[:ply])), node(_fen(line[: ply + 1]))
            parent.children[uci] = child.fen
            child.parents.add((parent.fen, uci))
    graph = OpeningGraph(nodes, START)
    graph.freeze()
    return graph


def test_a_move_between_two_route_positions_is_refused_when_it_jumps_a_required_one():
    # Two orders of the same moves. A map of positions alone would accept the second.
    first = _ucis("Nf3", "Nf6", "g3", "g6", "Bg2")
    second = _ucis("g3", "g6", "Nf3", "Nf6", "Bg2")
    routing = RoutingView(_tiny_graph([first, second]))
    anchor = Anchor(_fen(first[:2]), first[:2], "prefer_line")
    edge = ReplyEdge(_fen(first[:4]), reference_opening_reply(routing, _fen(first[:4]), first[4]))
    route_map = _route_map(routing, anchor, None, edge, first)
    assert route_allows_history(routing, route_map, first)
    assert not route_allows_history(routing, route_map, second)
    assert not route_map.is_on_route(_fen(second[:1]))


def test_a_route_that_skips_the_anchor_or_repeats_a_stage_is_rejected():
    routing = _routing()
    bypass = _ucis("c4", "Nf6", "Nc3", "e5")
    route = _ucis("c4", "e5", "Nc3", "Nf6")
    with pytest.raises(ValueError):
        _route_map(routing, _auto(ENGLISH), None, _edge(route), bypass)


# --- the pool -------------------------------------------------------------------------


def test_najdorf_pool_matches_the_book():
    pool = build_reply_pool(_routing(), _fen(NAJDORF), "black")
    assert len(pool.candidates) == 123
    assert sum(c.is_first_reply for c in pool.candidates.values()) == 11
    assert _fen(BG5) in pool.candidates


def test_known_moves_limit_the_pool_and_each_opens_its_own_first_replies():
    routing = _routing()
    anchor = _fen(BG5[:0] + _ucis("e4", "c5"))  # White to move
    assert build_reply_pool(routing, anchor, "white", set()).candidates == {}
    nf3 = (anchor, _fen(_ucis("e4", "c5", "Nf3")))
    nc3 = (anchor, _fen(_ucis("e4", "c5", "Nc3")))
    one = build_reply_pool(routing, anchor, "white", {nf3})
    both = build_reply_pool(routing, anchor, "white", {nf3, nc3})
    assert one.candidates and set(one.candidates) < set(both.candidates)
    parents = {e.parent_fen for c in both.candidates.values() for e in c.edges}
    # No deeper move is known, so every reply answers one of the two.
    assert parents == {nf3[1], nc3[1]}
    assert all(c.is_first_reply for c in both.candidates.values())


def test_two_edges_to_one_target_are_one_candidate():
    pool = build_reply_pool(_routing(), _fen(CATALAN), "white")
    shared = [c for c in pool.candidates.values() if len(c.edges) > 1]
    assert shared
    assert all(e.reply.resulting_fen == c.position_fen for c in shared for e in c.edges)


# --- choosing -------------------------------------------------------------------------

ANCHOR = "anchor"


def _candidates(count: int, first: int = 0) -> dict[str, Candidate]:
    return {
        name: Candidate(
            name, (ReplyEdge("p", DrillStructuralMove("e7e5", "e5", name)),), index < first
        )
        for index, name in ((i, f"t{i:02d}") for i in range(count))
    }


def _order(hour: int):
    return (T0 + timedelta(hours=hour), uuid.UUID(int=hour + 1))


def _practice(*, variations=None, faced=None, last_faced=None, drills=()) -> PracticeHistory:
    return PracticeHistory(
        variations=variations or {}, known_moves={}, faced=faced or {},
        last_faced=last_faced or {}, last_faced_edge={}, drills=tuple(drills),
    )


def _missed(hour: int, clears: int = 0) -> VariationHistory:
    return VariationHistory(
        clear_count=clears, missed_last_time=True, missed_at=T0 + timedelta(hours=hour)
    )


def _recent(*targets: str, kind="next", draw="weighted", reached=True):
    """Newest first."""
    return [
        RecentAssignment(kind, draw if kind == "next" else None, t, reached, None)
        for t in targets
    ]


def test_need_falls_with_every_time_faced_down_to_a_floor():
    assert [round(_need(n), 2) for n in (0, 1, 3, 15, 16, 500)] == [1, 0.71, 0.5, 0.25, 0.25, 0.25]


def test_weights_for_every_mix_of_clear_and_miss():
    def weight(history, first=True):
        candidate = _candidates(1, first=int(first))["t00"]
        return candidate_weight(candidate, _practice(variations={"t00": history}), ANCHOR, 4)

    cleared = VariationHistory(best_run=3, clear_count=1)
    base = weight(cleared)
    assert weight(VariationHistory()) == 3 * base
    assert weight(_missed(0)) == 6 * base
    assert weight(_missed(0, clears=1)) == 2 * base
    assert weight(VariationHistory(), first=False) == base
    # Breadth outweighs the capped retry boost.
    assert weight(VariationHistory()) > weight(_missed(0, clears=1))


def test_recency_counts_drills_of_this_opening_since_the_reply_was_faced():
    candidate = _candidates(1)["t00"]
    drills = [DrillStart(_order(h), "x", ANCHOR if h % 2 else "other") for h in range(1, 9)]

    def weight(last):
        practice = _practice(last_faced={"t00": last} if last else {}, drills=drills)
        return candidate_weight(candidate, practice, ANCHOR, 4)

    assert weight(None) == 2
    assert weight(_order(8)) == 0.25
    assert weight(_order(4)) == 0.25 + 2 / 4
    assert weight(_order(0)) == 0.25 + 4 / 4


def _names_drawn(candidates, practice, recent, draws=300):
    return {
        choose_candidate(candidates, practice, recent, ANCHOR, random.Random(seed))[0].position_fen
        for seed in range(draws)
    }


def test_the_recent_half_and_the_last_three_are_left_out():
    recent = _recent("t00", "t01", "t02", "t03", "t04")
    drawn = _names_drawn(_candidates(10), _practice(), recent)
    assert drawn == {"t05", "t06", "t07", "t08", "t09"}


def test_a_target_that_was_never_reached_only_counts_among_the_last_three():
    recent = _recent("t00", "t01", "t02", "t03", "t04", reached=False)
    drawn = _names_drawn(_candidates(10), _practice(), recent)
    assert drawn == {f"t{i:02d}" for i in range(3, 10)}


def test_retries_and_picks_count_among_the_last_three():
    recent = _recent("t00", kind="retry", reached=False) + _recent(
        "t01", kind="explicit", reached=False
    )
    assert _names_drawn(_candidates(4), _practice(), recent) == {"t02", "t03"}


@pytest.mark.parametrize("size,expected", [(1, {"t00"}), (2, {"t01"}), (3, {"t02"})])
def test_small_pools_always_leave_the_least_recent_target(size, expected):
    recent = _recent(*[f"t{i:02d}" for i in range(size)])
    assert _names_drawn(_candidates(size), _practice(), recent, 40) == expected


@pytest.mark.parametrize("missed", [False, True])
@pytest.mark.parametrize("size", range(2, 9))
def test_skipping_a_reply_never_brings_it_straight_back(size, missed):
    """Whatever was reached before, four draws in a row differ when four replies exist."""
    candidates = _candidates(size)
    practice = _practice(variations={"t00": _missed(1)} if missed else {})
    for reached in range(1, size + 1):
        recent = _recent(*[f"t{i:02d}" for i in range(reached)])
        served = [recent[0].position_fen]
        for seed in range(12):
            chosen, draw = choose_candidate(
                candidates, practice, recent, ANCHOR, random.Random(seed)
            )
            served.append(chosen.position_fen)
            recent = _recent(chosen.position_fen, draw=draw, reached=False) + recent
        window = min(size, 4)
        assert all(
            len(set(served[i : i + window])) == window for i in range(len(served) - window + 1)
        ), served


def test_a_miss_returns_by_the_fourth_draw_and_ignores_the_recent_half():
    candidates = _candidates(12)
    practice = _practice(variations={"t03": _missed(1)})
    # Assigned four draws ago: outside the last three, inside the recent half.
    chosen, draw = choose_candidate(
        candidates, practice, _recent("t00", "t01", "t02", "t03"), ANCHOR, random.Random(1)
    )
    assert (chosen.position_fen, draw) == ("t03", "review")


def test_one_draw_in_four_is_a_review_and_only_next_draws_count():
    candidates = _candidates(12)
    practice = _practice(variations={"t09": _missed(1)})

    def draw(recent):
        return choose_candidate(candidates, practice, recent, ANCHOR, random.Random(3))[1]

    review = _recent("t05", draw="review")
    assert draw(_recent("t00", "t01") + review) == "weighted"
    assert draw(_recent("t00", "t01", "t02") + review) == "review"
    # A retry and a pick in between do not bring it forward.
    between = _recent("t03", kind="retry") + _recent("t04", kind="explicit")
    assert draw(between + _recent("t00", "t01") + review) == "weighted"


def test_the_miss_reviewed_least_recently_is_served_first():
    """Every outstanding miss is served before any returns, and new ones wait."""
    candidates = _candidates(12)
    variations = {f"t{i:02d}": _missed(i) for i in range(4)}
    drills: list[DrillStart] = []
    recent: list[RecentAssignment] = []
    served = []
    for step in range(8):
        hour = 100 + step
        # A steady flow of new misses.
        variations[f"t{4 + step % 8:02d}"] = _missed(hour)
        chosen, draw = choose_candidate(
            candidates, _practice(variations=variations, drills=drills), recent, ANCHOR,
            random.Random(step),
        )
        assert draw == "review"
        served.append(chosen.position_fen)
        # Served and left: it stays outstanding.
        drills.append(DrillStart(_order(hour), chosen.position_fen, ANCHOR))
        recent = _recent("x1", "x2", "x3")
    assert served[:4] == ["t00", "t01", "t02", "t03"]


def test_any_drill_of_the_target_counts_as_a_review():
    candidates = _candidates(8)
    variations = {"t00": _missed(1), "t01": _missed(2)}
    # An unscheduled drill of t00, under another opening.
    drills = [DrillStart(_order(5), "t00", "other")]
    chosen, _ = choose_candidate(
        candidates, _practice(variations=variations, drills=drills), [], ANCHOR, random.Random(0)
    )
    assert chosen.position_fen == "t01"


def test_the_edge_faced_least_recently_is_used():
    move = DrillStructuralMove("e7e5", "e5", "t")
    old, new, never = (ReplyEdge(p, move) for p in ("old", "new", "zz-never"))
    practice = PracticeHistory({}, {}, {}, {}, {old.key: _order(1), new.key: _order(2)}, ())
    assert _least_recent_edge([new, old], practice) == old
    assert _least_recent_edge([new, old, never], practice) == never


def test_tied_routes_vary_and_avoid_the_last_one():
    routing = _routing()
    pool = build_reply_pool(routing, _fen(CATALAN), "white")
    rng = random.Random(5)
    parent = next(
        fen for fen in sorted(pool.distances)
        if len({tuple(_shortest_line(pool, fen, None, rng)) for _ in range(12)}) > 1
    )
    last = _shortest_line(pool, parent, None, rng)
    for _ in range(12):
        line = _shortest_line(pool, parent, last, rng)
        assert line != last and _fen(CATALAN + line) == parent


# --- history from saved rows ----------------------------------------------------------


def _save(
    db, line, *, hours=0, mode="drill", root=None, target=None, accepted=None, reason=None,
    state="abandoned", status="ended", color="black", segment=None, cp=20, rated_ply=None,
) -> GameSession:
    is_drill = mode == "drill"
    converted = is_drill and state == "converted"
    started = T0 + timedelta(hours=hours)
    session = GameSession(
        id=uuid.uuid4(), user_id=USER, started_at=started, status=status,
        engine_elo=1500, blunder_recorded=False, is_rated=not is_drill or converted,
        player_color=color, session_mode=mode,
        ended_at=started if status == "ended" else None,
        drill_state=state if is_drill else None,
        drill_opening_key=target if is_drill else None,
        drill_root_reached_ply=root, drill_accepted_ply=accepted, drill_terminal_reason=reason,
        drill_strictness="standard" if is_drill else None,
        drill_strictness_cp=cp if is_drill else None,
        rated_start_ply=rated_ply,
        normal_started_at=started if converted else None,
        converted_at=started if converted else None,
    )
    db.add(session)
    db.flush()
    board = chess.Board()
    for index, uci in enumerate(line):
        san = board.san(chess.Move.from_uci(uci))
        board.push_uci(uci)
        if rated_ply is not None:
            row_segment = "normal" if index + 1 > rated_ply else "drill"
        else:
            row_segment = "drill" if is_drill else "normal"
        db.add(
            SessionMove(
                session_id=session.id, move_number=index // 2 + 1,
                color="white" if index % 2 == 0 else "black", move_san=san,
                fen_after=board.fen(), segment=segment or row_segment,
                # A small loss. The opening tree would count it as a pass.
                eval_delta=30,
            )
        )
    db.commit()
    return session


LINE = _ucis(
    "e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6", "Bg5", "e6", "f4", "Be7"
)


def _load(db) -> PracticeHistory:
    edges = {(_fen(LINE[:i]), _fen(LINE[: i + 1])) for i in range(len(LINE))}
    return load_practice_history(
        db, _routing(), user_id=USER, player_color="black", edges=edges
    )


def _known_sans(practice: PracticeHistory) -> dict[str, int]:
    names = {(_fen(LINE[:i]), _fen(LINE[: i + 1])): i + 1 for i in range(len(LINE))}
    return {names[edge]: count for edge, count in practice.known_moves.items() if edge in names}


DRILL = dict(root=5, target=_fen(LINE[:5]))


@pytest.mark.parametrize(
    "kwargs,known",
    [
        (dict(mode="normal"), {2, 4, 6, 8, 10, 12, 14}),
        (dict(mode="normal", status="active"), set()),
        # Guided up to ply 5; the last move is the miss.
        (dict(**DRILL, accepted=12, reason="accuracy", state="failed"), {6, 8, 10, 12}),
        # Older drills: a move counts once the opponent answered it.
        (dict(**DRILL, reason="accuracy", state="failed"), {6, 8, 10, 12}),
        (dict(**DRILL, reason="natural_end", state="failed"), {6, 8, 10, 12, 14}),
        # Never confirmed.
        (dict(target=_fen(LINE[:5]), root=None), set()),
        # Converted: only the normal part has a proven boundary.
        (dict(**DRILL, state="converted", rated_ply=9), {10, 12, 14}),
    ],
)
def test_known_moves(db_session, kwargs, known):
    _save(db_session, LINE, **kwargs)
    assert set(_known_sans(_load(db_session))) == known


def test_a_small_loss_in_a_strict_drill_is_not_a_known_move(db_session):
    _save(db_session, LINE[:6], **DRILL, accepted=None, reason="accuracy", state="failed", cp=20)
    assert _known_sans(_load(db_session)) == {}


def test_moves_count_once_per_session(db_session):
    for hours in range(3):
        _save(db_session, LINE[:7], hours=hours, mode="normal")
    _save(db_session, LINE[:7], hours=4, **DRILL, accepted=6)
    assert _known_sans(_load(db_session)) == {2: 3, 4: 3, 6: 4}


def test_faced_counts_replies_at_or_after_the_target(db_session):
    _save(db_session, LINE[:9], mode="normal")
    drill = _save(db_session, LINE[:9], hours=2, **DRILL, accepted=8)
    practice = _load(db_session)
    faced = {i: practice.faced.get(_fen(LINE[:i])) for i in (1, 3, 5, 7, 9)}
    assert faced == {1: 1, 3: 1, 5: 2, 7: 2, 9: 2}
    assert practice.last_faced[_fen(LINE[:5])][1] == drill.id
    assert practice.last_faced[_fen(LINE[:3])][1] != drill.id


def test_a_reply_cleared_in_passing_before_the_scheduler_is_not_new(db_session):
    _save(db_session, LINE[:12], **DRILL, accepted=12)
    practice = _load(db_session)
    assert practice.variations[_fen(LINE[:7])].clear_count == 1


# --- planning -------------------------------------------------------------------------


def _plan(db, anchor, *, color="black", focus=None, seed=0):
    return plan_next_drill(
        db, _routing(), user_id=USER, player_color=color, anchor=anchor, focus=focus,
        rng=random.Random(seed),
    )


def test_next_never_needs_an_unknown_move(db_session):
    _save(db_session, LINE, mode="normal")
    known = _load(db_session).known_moves
    anchor = _auto(NAJDORF)
    for seed in range(25):
        plan = _plan(db_session, anchor, seed=seed)
        assert plan.draw == "weighted"
        for ply in range(len(NAJDORF), len(plan.line)):
            if ply % 2:  # Black, the player
                assert (_fen(plan.line[:ply]), _fen(plan.line[: ply + 1])) in known
        assert _fen(plan.line) == plan.target_fen


@pytest.mark.parametrize(
    "anchor,color,reason",
    [
        (Anchor(_fen(_ucis("h4", "h5", "Rh3")), _ucis("h4", "h5", "Rh3"), "auto"), "white",
         "anchor_off_book"),
        (Anchor(_fen(NAJDORF[:2]), None, "auto"), "white", "no_known_move"),
    ],
)
def test_fallbacks_drill_the_anchor_and_say_why(db_session, anchor, color, reason):
    plan = _plan(db_session, anchor, color=color)
    assert (plan.draw, plan.fallback_reason) == ("fallback", reason)
    assert (plan.target_fen, plan.line, plan.route_mode) == (
        anchor.fen, anchor.line, anchor.route_mode
    )


def _leaf_opening() -> str:
    routing = _routing()
    return next(
        fen for fen in sorted(get_opening_roots()._roots)
        if not build_reply_pool(routing, fen, "white").candidates
    )


def test_a_leaf_opening_falls_back(db_session):
    plan = _plan(db_session, Anchor(_leaf_opening(), None, "auto"), color="white")
    assert plan.fallback_reason == "no_book_replies"


def test_an_unusable_route_is_dropped_and_drawn_again(db_session):
    real = _route_map
    tried = []

    def refuse_twice(routing, anchor, focus, edge, route):
        tried.append(edge)
        if len(tried) <= 2:
            raise ValueError("no")
        return real(routing, anchor, focus, edge, route)

    with patch("app.drill_scheduler._route_map", refuse_twice):
        plan = _plan(db_session, _auto(NAJDORF))
    assert plan.draw == "weighted" and len(set(tried)) == 3
    with patch("app.drill_scheduler._route_map", side_effect=ValueError("no")):
        assert _plan(db_session, _auto(NAJDORF)).fallback_reason == "no_valid_route"


def test_a_focus_narrows_the_pool_and_never_switches_lines(db_session):
    anchor = _auto(NAJDORF)
    focus = Focus(_fen(BG5), BG5)  # Black, the player, to move
    # No known move there: the focus itself is drilled, by a route through the anchor.
    plan = _plan(db_session, anchor, focus=focus)
    assert (plan.target_fen, plan.fallback_reason) == (focus.fen, "no_known_move")
    assert plan.route_mode == "prefer_line" and _fen(plan.line[:10]) == anchor.fen
    _save(db_session, LINE, mode="normal")
    plan = _plan(db_session, anchor, focus=focus)
    assert plan.fallback_reason is None and _fen(plan.line[:11]) == focus.fen
    with pytest.raises(InvalidSchedule):
        _plan(db_session, anchor, focus=Focus(_fen(RUY), RUY))


# --- the API --------------------------------------------------------------------------


def _start(client, auth_headers, *, target=None, color="black", user=USER, **extra):
    return client.post(
        "/api/drills/start",
        headers=auth_headers(user_id=user),
        json={
            "opening_key": target or _fen(NAJDORF), "player_color": color, "engine_elo": 1500,
            "strictness": "standard", "strictness_cp": 20, **extra,
        },
    )


NEXT = {"schedule": {"kind": "next"}}


def _pick(line: list[str], focus=None) -> dict:
    reply = {"parent_fen": _full(line[:-1]), "uci": line[-1], "line": line[:-1]}
    return {"schedule": {"kind": "explicit", "reply": reply, "focus": focus}}


def test_an_unscheduled_start_is_unchanged(client, auth_headers, db_session):
    body = _start(client, auth_headers).json()
    assert body["assignment"] is None and body["route_mode"] == "auto"
    assert db_session.query(DrillAssignment).count() == 0


def test_next_drills_a_full_route_under_the_same_opening(client, auth_headers, db_session):
    targets = []
    for _ in range(10):
        body = _start(client, auth_headers, **NEXT).json()
        assignment = body["assignment"]
        assert assignment["anchor"]["opening_key"] == _fen(NAJDORF)
        assert assignment["anchor"]["opening_name"] == "Sicilian Defense: Najdorf Variation"
        assert (assignment["anchor"]["line"], assignment["anchor"]["route_mode"]) == (None, "auto")
        assert assignment["anchor_ply"] == 10 and assignment["candidate_count"] == 11
        assert body["opening_key"] == assignment["target"]["position_fen"]
        assert _fen(assignment["route"]) == body["opening_key"]
        assert assignment["guide_sans"][-1] == assignment["target"]["san"]
        row = db_session.get(GameSession, uuid.UUID(body["session_id"]))
        assert row.drill_line.split() == assignment["route"]
        assert row.drill_route_mode == "prefer_line"
        targets.append(body["opening_key"])
    assert all(len(set(targets[i : i + 4])) == 4 for i in range(7))
    read = client.get(
        f"/api/drills/{body['session_id']}", headers=auth_headers(user_id=USER)
    ).json()
    assert read["assignment"] == assignment


def test_analytics_names_the_chosen_opening_and_never_the_reply(client, auth_headers):
    with patch("app.api.drills.capture") as capture:
        body = _start(client, auth_headers, **NEXT).json()
    _user, event, props = capture.call_args.args
    assert event == "drill_started"
    assert props["opening_key"] == _fen(NAJDORF)
    assert (props["schedule_kind"], props["draw"]) == ("next", body["assignment"]["draw"])
    assert body["opening_key"] not in props.values()


def test_analytics_says_only_whether_there_was_a_focus(client, auth_headers):
    focus = {"fen": _fen(BG5), "line": BG5}
    pick = _pick(LINE[:13], focus=focus)
    with patch("app.api.drills.capture") as capture:
        _start(client, auth_headers)
        _start(client, auth_headers, **NEXT)
        _start(client, auth_headers, schedule={"kind": "next", "focus": focus})
        picked = _start(client, auth_headers, **pick).json()
        _start(client, auth_headers, retry_of_session_id=picked["session_id"])
        _start(client, auth_headers, **_pick(BG5))
        # The opening itself is not a narrower focus, so none is saved.
        opening = {"fen": _fen(NAJDORF), "line": NAJDORF}
        _start(client, auth_headers, schedule={"kind": "next", "focus": opening})
    events = [call.args[2] for call in capture.call_args_list if call.args[1] == "drill_started"]
    assert [props["has_focus"] for props in events] == [
        False, False, True, True, True, False, False
    ]
    for props in events:
        assert props["opening_key"] == _fen(NAJDORF)
        assert _fen(BG5) not in props.values() and BG5 not in props.values()


def test_what_the_reply_tree_offers_can_be_started(client, auth_headers, db_session):
    main = _ucis(
        "e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6",
        "Bg5", "e6", "f4", "Qc7", "Qf3", "b5", "f5",
    )
    finished = _save(db_session, main, root=10, target=_fen(NAJDORF), accepted=16)
    tree = client.get(
        f"/api/drills/{finished.id}/reply-tree", headers=auth_headers(user_id=USER)
    ).json()
    groups = {group["id"]: group for group in tree["groups"]}
    played = [groups[i] for i in tree["played_group_ids"]]
    assert [group["total"] for group in played] == [11, 7, 2, 3]

    def start(**schedule):
        anchor = tree["anchor"]
        return _start(
            client, auth_headers, target=anchor["opening_key"], line=anchor["line"],
            route_mode=anchor["route_mode"], schedule=schedule,
        )

    # The first and last reply of each decision, so 8.Bxf6 is among them: a leaf.
    for group in played:
        for reply in (group["replies"][0], group["replies"][-1]):
            started = start(kind="explicit", reply=reply["pick"])
            assert started.status_code == 201, started.text
            assert started.json()["opening_key"] == reply["position_fen"]
    rows = {r["preview"]: r for g in tree["groups"] for r in g["replies"]}
    bg5, f4 = rows["6.Bg5"], rows["6.Bg5 e6 7.f4"]
    qf3, bf6 = (rows[f"6.Bg5 e6 7.f4 Qc7 {san}"] for san in ("8.Qf3", "8.Bxf6"))
    assert bf6["focus_option"] is None
    for reply in (bg5, f4, qf3):
        started = start(kind="next", focus=reply["focus_option"]).json()
        assert started["assignment"]["focus"] == reply["focus_option"]
        assert started["assignment"]["fallback_reason"] is None
        assert started["assignment"]["candidate_count"] > 0

    focus = f4["focus_option"]
    assert start(kind="explicit", reply=qf3["pick"], focus=focus).status_code == 201
    # The focused reply itself, and one beside it, are outside the focus.
    for outside in (f4, bg5):
        assert start(kind="explicit", reply=outside["pick"], focus=focus).status_code == 422
    # Only the start judges the route: one the tree never offered is refused there.
    skipping = {"parent_fen": _fen(RUY[:4]), "uci": RUY[4], "line": RUY[:4]}
    assert start(kind="explicit", reply=skipping).status_code == 422


def test_an_unregistered_target_can_be_drilled(client, auth_headers):
    assert get_opening_roots().get_root(_fen(BG5)) is None
    body = _start(client, auth_headers, **_pick(BG5)).json()
    assignment = body["assignment"]
    assert body["opening_key"] == _fen(BG5)
    assert (assignment["kind"], assignment["draw"]) == ("explicit", None)
    assert assignment["target"]["san"] == "Bg5"
    assert assignment["target"]["name"] == "Sicilian Defense: Najdorf Variation"


@pytest.mark.parametrize(
    "schedule",
    [
        _pick(_ucis("e4", "e5", "Nf3")),  # Skips the opening.
        _pick(NAJDORF + _ucis(*"e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Na4".split())[10:]),
        _pick(BG5 + ["e7e6"]),  # The player's own move.
        _pick(LINE[:13], focus={"fen": _full(NAJDORF + ["f2f4"]), "line": NAJDORF + ["f2f4"]}),
        {"schedule": {"kind": "explicit"}},
        {"schedule": {"kind": "next", "reply": _pick(BG5)["schedule"]["reply"]}},
        {"schedule": {"kind": "next", "focus": {"fen": "nonsense", "line": ["e2e4"]}}},
        {**NEXT, "retry_of_session_id": str(uuid.uuid4())},
    ],
)
def test_bad_schedules_are_refused(client, auth_headers, db_session, schedule):
    assert _start(client, auth_headers, **schedule).status_code == 422
    assert db_session.query(GameSession).count() == 0


@pytest.mark.parametrize("field", ["focus", "reply"])
def test_a_line_over_the_limit_is_refused_before_it_is_replayed(client, auth_headers, field):
    line = (_ucis("Nf3", "Nf6", "Ng1", "Ng8") * 21)[: MAX_DRILL_LINE_PLY + 1]
    schedule = {
        "focus": {"kind": "next", "focus": {"fen": START, "line": line}},
        "reply": {
            "kind": "explicit", "reply": {"parent_fen": START, "uci": "e2e4", "line": line}
        },
    }[field]
    with patch("app.drill_scheduler._replay") as replay:
        response = _start(client, auth_headers, schedule=schedule)
    assert response.status_code == 422
    replay.assert_not_called()


def test_an_exhausted_focus_says_so(client, auth_headers):
    routing = _routing()
    pool = build_reply_pool(routing, _fen(NAJDORF), "black")
    leaf = next(
        fen for fen in sorted(pool.distances)
        if not build_reply_pool(routing, fen, "black").candidates
    )
    line = NAJDORF + _shortest_line(pool, leaf, None, random.Random(0))
    response = _start(
        client, auth_headers, schedule={"kind": "next", "focus": {"fen": leaf, "line": line}}
    )
    assert response.status_code == 422
    assert "DRILL_FOCUS_EXHAUSTED" in response.text


def _check(client, auth_headers, sid, line, **extra):
    return client.post(
        f"/api/drills/{sid}/route-check",
        headers=auth_headers(user_id=USER),
        json={
            "previous_fen": _full(line[:-1]), "played_uci": line[-1],
            "current_fen": _full(line), "current_ply": len(line), **extra,
        },
    )


def _opponent(client, auth_headers, sid, line):
    return client.post(
        "/api/game/next-opponent-move",
        headers=auth_headers(user_id=USER),
        json={"session_id": sid, "fen": _full(line), "moves": line},
    )


def test_play_check_and_guidance_all_use_the_assigned_route(client, auth_headers):
    route = _ucis("c4", "e5", "Nc3", "Nf6")
    body = _start(client, auth_headers, target=_fen(ENGLISH), color="white", **_pick(route)).json()
    sid = body["session_id"]
    first = _check(client, auth_headers, sid, route[:1]).json()
    assert (first["status"], first["guide_sans"]) == ("on_route", ["e5", "Nc3", "Nf6"])
    assert [s["san"] for s in first["suggestions"]] == ["e5"]
    served = _opponent(client, auth_headers, sid, route[:1]).json()
    assert served["move"]["san"] == "e5"
    # The other order reaches a route position and is still refused.
    bypass = _ucis("c4", "Nf6", "Nc3")
    assert _opponent(client, auth_headers, sid, bypass).status_code == 400
    # Without the move there is nothing to judge.
    alone = client.post(
        f"/api/drills/{sid}/route-check", headers=auth_headers(user_id=USER),
        json={"current_fen": _full(route[:3]), "current_ply": 3},
    )
    assert alone.status_code == 400
    assert _check(client, auth_headers, sid, route[:3]).json()["status"] == "on_route"
    last = _opponent(client, auth_headers, sid, route[:3]).json()
    assert last["drill_route"]["status"] == "root_pending"
    root = _check(client, auth_headers, sid, route, decision_id=last["decision_id"]).json()
    assert (root["status"], root["drill_root_reached_ply"]) == ("root_reached", 4)


def test_guidance_follows_another_move_order_to_the_opening_itself(client, auth_headers):
    def drill(**extra):
        return _start(client, auth_headers, color="white", **extra).json()

    other_order = _ucis("Nf3")
    scheduled = drill(**NEXT)
    assert scheduled["assignment"]["fallback_reason"] == "no_known_move"
    assert scheduled["assignment"]["guide_sans"][0] != "Nf3"
    checked = _check(client, auth_headers, scheduled["session_id"], other_order).json()
    assert checked["status"] == "on_route"
    board = chess.Board(_full(other_order))
    for san in checked["guide_sans"]:
        board.push_san(san)
    assert normalize_fen(board.fen()) == _fen(NAJDORF)
    # An unscheduled drill still has no guide.
    checked = _check(client, auth_headers, drill()["session_id"], other_order).json()
    assert (checked["status"], checked["guide_sans"]) == ("on_route", None)


def test_leaving_the_assigned_route_fails_with_its_own_correction(client, auth_headers):
    route = _ucis("c4", "e5", "Nc3", "Nf6")
    sid = _start(
        client, auth_headers, target=_fen(ENGLISH), color="white", **_pick(route)
    ).json()["session_id"]
    failed = _check(client, auth_headers, sid, _ucis("c4", "e5", "g3")).json()
    assert failed["status"] == "failed" and failed["failure"]["reason"] == "off_route"
    assert "Nc3" in [s["san"] for s in failed["suggestions"]]


def test_retry_keeps_the_opening_the_reply_and_the_route(client, auth_headers, db_session):
    first = _start(client, auth_headers, **_pick(BG5)).json()
    retry = _start(client, auth_headers, retry_of_session_id=first["session_id"])
    assert retry.status_code == 201, retry.text
    again = retry.json()
    assert again["assignment"]["kind"] == "retry"
    for key in ("anchor", "focus", "target", "route", "guide_sans"):
        assert again["assignment"][key] == first["assignment"][key]
    assert (again["opening_key"], again["route_mode"]) == (_fen(BG5), "prefer_line")
    for bad in (
        dict(target=_fen(BG5), line=BG5, route_mode="prefer_line"),  # The target, not the anchor.
        dict(color="white"),
        dict(user=USER + 1),
    ):
        response = _start(client, auth_headers, retry_of_session_id=first["session_id"], **bad)
        assert response.status_code == 422


@pytest.mark.parametrize("reason", ["no_book_replies", "no_known_move"])
def test_every_retry_repeats_why_there_was_no_reply(client, auth_headers, reason):
    target = _leaf_opening() if reason == "no_book_replies" else _fen(NAJDORF)
    drill = _start(client, auth_headers, target=target, color="white", **NEXT).json()
    assert drill["assignment"]["fallback_reason"] == reason
    for _ in range(2):
        response = _start(
            client, auth_headers, target=target, color="white",
            retry_of_session_id=drill["session_id"],
        )
        assert response.status_code == 201, response.text
        drill = response.json()
        assignment = drill["assignment"]
        assert (assignment["kind"], assignment["draw"]) == ("retry", None)
        assert (assignment["fallback_reason"], assignment["target"]) == (reason, None)


def test_selection_never_touches_the_score_cache(client, auth_headers):
    with (
        patch("app.opening_score_scheduler.request_recompute") as recompute,
        patch("app.opening_cache.get_latest_opening_score_batch") as batch,
        patch("app.opening_cache.proven_fresh_opening_scores") as proof,
    ):
        assert _start(client, auth_headers, **NEXT).status_code == 201
    recompute.assert_not_called()
    batch.assert_not_called()
    proof.assert_not_called()


# --- leaving --------------------------------------------------------------------------


def _abandon(client, auth_headers, session):
    with patch("app.api.drills.compute_opening_score_delta", return_value=[]) as delta, patch(
        "app.api.drills.bump_evidence_seq"
    ) as bump:
        response = client.post(
            f"/api/drills/{session.id}/abandon", headers=auth_headers(user_id=USER),
            json={"line_revision": 0},
        )
        assert response.status_code == 200, response.text
        again = client.post(
            f"/api/drills/{session.id}/abandon", headers=auth_headers(user_id=USER)
        )
        assert again.status_code == 200
    return bump.call_count, delta.call_count


def test_leaving_a_live_drill_requests_its_scores_once(client, auth_headers, db_session):
    live = _save(db_session, LINE[:12], **DRILL, state="root_reached", status="active")
    assert _abandon(client, auth_headers, live) == (1, 1)


def test_leaving_after_a_miss_requests_nothing_more(client, auth_headers, db_session):
    missed = _save(
        db_session, LINE[:12], **DRILL, state="failed", reason="accuracy", status="active"
    )
    assert _abandon(client, auth_headers, missed) == (0, 0)
