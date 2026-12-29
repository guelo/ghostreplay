"""Chooses which opponent reply the next drill practises, and the route to it (g-acsr).

The *assigned edge* (a position and the opponent's move from it) decides what gets
practised. The *target* it leads to decides what progress is shared, so move orders that
transpose share clears, misses and repeats.

Selection happens once, when a drill starts, and reads saved rows only. It never looks at
an opening score, so it gives the same answer whatever state the score cache is in.
"""

from __future__ import annotations

import math
import random
from collections.abc import Collection, Container, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import chess
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.drill_practice import Edge, PracticeHistory, load_practice_history
from app.drill_steering import (
    DrillRouteMap,
    DrillStructuralMove,
    MAX_DRILL_LINE_PLY,
    assigned_route_map,
    book_moves_at,
    opponent_route_move,
    reference_opening_reply,
    route_map_for_target,
)
from app.drill_variations import NO_HISTORY
from app.fen import active_color, normalize_fen
from app.models import DrillAssignment, GameSession, decode_uci_line, encode_uci_line
from app.opening_densify import RoutingView

# Bump when the pool, the weights or the draw rules change, so telemetry can tell apart
# the drills each version chose. In version 2 Maia3 began to choose the first reply where
# the book has none (drill_first_reply.py). Book replies are drawn as in version 1.
SCHEDULER_VERSION = 2

# --- starting values, to be tuned from the drill variety report -----------------------
# A first reply never cleared. Kept larger than MISS_WEIGHT: breadth comes first.
BREADTH_WEIGHT = 3.0
MISS_WEIGHT = 2.0
RECENCY_FLOOR = 0.25
RECENCY_CAP = 2.0
NEED_FLOOR = 0.25
# Every book reply counts the same.
RELEVANCE_WEIGHT = 1.0
# Targets left out because they were assigned most recently.
RECENT_TARGETS = 3
# One draw in this many is kept for an outstanding miss.
REVIEW_EVERY = 4

# First key of the two-key advisory lock below. The one-key space belongs to graph
# writes, which can hold their lock for seconds.
ASSIGNMENT_LOCK_CLASSID = 0x44524C41  # "DRLA"

Draw = Literal["weighted", "review", "fallback"]
FallbackReason = Literal[
    "no_book_replies", "no_known_move", "anchor_off_book", "no_valid_route"
]


class InvalidSchedule(ValueError):
    """The requested focus or reply cannot be drilled under this anchor."""


class FocusExhausted(InvalidSchedule):
    """The book has no opponent reply below the focus."""


@dataclass(frozen=True)
class Anchor:
    """The opening the player chose, and the move order they chose it by."""

    fen: str
    line: list[str] | None
    route_mode: str


@dataclass(frozen=True)
class Focus:
    """A position below the anchor that narrows the pool. ``line`` starts at the start."""

    fen: str
    line: list[str]


@dataclass(frozen=True)
class ReplyEdge:
    parent_fen: str
    reply: DrillStructuralMove

    @property
    def key(self) -> Edge:
        return (self.parent_fen, self.reply.resulting_fen)


@dataclass(frozen=True)
class Candidate:
    position_fen: str
    edges: tuple[ReplyEdge, ...]
    is_first_reply: bool


@dataclass(frozen=True)
class ReplyPool:
    """Every reply reachable from one position, one entry per target."""

    start_fen: str
    candidates: dict[str, Candidate]
    # Shortest distance from the start, and the moves that achieve it, by position.
    distances: dict[str, int]
    shortest_into: dict[str, tuple[tuple[str, str], ...]]
    # Every book move passed on the way, for either side.
    edges: frozenset[Edge]


@dataclass(frozen=True)
class RecentAssignment:
    kind: str
    draw: str | None
    position_fen: str | None
    reached: bool
    route: list[str] | None


@dataclass(frozen=True)
class DrillPlan:
    """What to drill: the session's own target and route, and the assignment behind it."""

    anchor: Anchor
    focus: Focus | None
    edge: ReplyEdge | None
    kind: str
    target_fen: str
    line: list[str] | None
    route_mode: str
    draw: Draw | None = None
    fallback_reason: FallbackReason | None = None
    candidate_count: int | None = None

    def assignment(self, session: GameSession) -> DrillAssignment:
        return DrillAssignment(
            session_id=session.id,
            user_id=session.user_id,
            player_color=session.player_color,
            kind=self.kind,
            draw=self.draw,
            fallback_reason=self.fallback_reason,
            anchor_fen=self.anchor.fen,
            anchor_line=encode_uci_line(self.anchor.line),
            anchor_route_mode=self.anchor.route_mode,
            focus_fen=self.focus.fen if self.focus is not None else None,
            focus_line=encode_uci_line(self.focus.line) if self.focus is not None else None,
            parent_fen=self.edge.parent_fen if self.edge is not None else None,
            reply_uci=self.edge.reply.uci if self.edge is not None else None,
            position_fen=self.edge.reply.resulting_fen if self.edge is not None else None,
            candidate_count=self.candidate_count,
            scheduler_version=SCHEDULER_VERSION,
            created_at=session.started_at,
        )


# --- the pool -------------------------------------------------------------------------


def build_reply_pool(
    routing: RoutingView,
    start_fen: str,
    player_color: str,
    known_moves: Container[Edge] | None = None,
) -> ReplyPool:
    """Book replies reachable from ``start_fen`` while both sides stay in the opening.

    With ``known_moves``, the player's side only follows those.
    """
    distances = {start_fen: 0}
    into: dict[str, list[tuple[str, str]]] = {}
    found: dict[str, list[ReplyEdge]] = {}
    edges: set[Edge] = set()
    first_parents = {start_fen}
    queue = [start_fen]
    for fen in queue:
        player_to_move = active_color(fen) == player_color
        for move in book_moves_at(routing, fen):
            child = move.resulting_fen
            if player_to_move:
                if known_moves is not None and (fen, child) not in known_moves:
                    continue
                if fen == start_fen:
                    first_parents.add(child)
            else:
                found.setdefault(child, []).append(ReplyEdge(fen, move))
            edges.add((fen, child))
            if child not in distances:
                distances[child] = distances[fen] + 1
                queue.append(child)
            if distances[child] == distances[fen] + 1:
                into.setdefault(child, []).append((fen, move.uci))

    candidates: dict[str, Candidate] = {}
    for position, replies in found.items():
        first = tuple(edge for edge in replies if edge.parent_fen in first_parents)
        candidates[position] = Candidate(
            position_fen=position,
            edges=first or tuple(replies),
            is_first_reply=bool(first),
        )
    return ReplyPool(
        start_fen=start_fen,
        candidates=candidates,
        distances=distances,
        shortest_into={fen: tuple(moves) for fen, moves in into.items()},
        edges=frozenset(edges),
    )


# --- choosing a reply -----------------------------------------------------------------


def _need(times_faced: int) -> float:
    return max(NEED_FLOOR, 1 / math.sqrt(1 + times_faced))


def _recency(position: str, practice: PracticeHistory, anchor_fen: str, pool: int) -> float:
    last = practice.last_faced.get(position)
    if last is None:
        return RECENCY_CAP
    since = sum(
        1 for drill in practice.drills if drill.anchor_fen == anchor_fen and drill.order > last
    )
    return min(RECENCY_CAP, RECENCY_FLOOR + since / pool)


def candidate_weight(
    candidate: Candidate, practice: PracticeHistory, anchor_fen: str, pool_size: int
) -> float:
    """How strongly a weighted draw favours this reply. Never zero."""
    history = practice.variations.get(candidate.position_fen, NO_HISTORY)
    weight = RELEVANCE_WEIGHT
    if candidate.is_first_reply and history.clear_count == 0:
        weight *= BREADTH_WEIGHT
    if history.missed_last_time:
        weight *= MISS_WEIGHT
    weight *= _recency(candidate.position_fen, practice, anchor_fen, pool_size)
    return weight * _need(practice.faced.get(candidate.position_fen, 0))


def _last_reviewed(position: str, practice: PracticeHistory) -> datetime:
    """When this outstanding miss was last served or set, whichever is later."""
    missed_at = practice.variations[position].missed_at
    starts = [drill.order[0] for drill in practice.drills if drill.target_fen == position]
    return max([*starts, missed_at] if missed_at is not None else starts)


def _distinct(positions: Iterable[str | None], within: Container[str]) -> list[str]:
    seen: dict[str, None] = {}
    for position in positions:
        if position is not None and position in within:
            seen.setdefault(position)
    return list(seen)


def _without(available: Collection[str], left_out: Iterable[str]) -> set[str]:
    """Remove most recent first, always leaving at least one."""
    remaining = set(available)
    for position in left_out:
        if len(remaining) > 1:
            remaining.discard(position)
    return remaining


def choose_candidate(
    candidates: dict[str, Candidate],
    practice: PracticeHistory,
    recent: list[RecentAssignment],
    anchor_fen: str,
    rng: random.Random,
) -> tuple[Candidate, Draw]:
    """Pick one target. ``recent`` is this anchor's assignments, newest first."""
    last_targets: list[str] = []
    for item in recent:
        if item.position_fen is not None and item.position_fen not in last_targets:
            last_targets.append(item.position_fen)
        if len(last_targets) == RECENT_TARGETS:
            break

    draws = [item.draw for item in recent if item.kind == "next"][: REVIEW_EVERY - 1]
    if "review" not in draws:
        misses = [
            position
            for position in _without(candidates, last_targets)
            if practice.variations.get(position, NO_HISTORY).missed_last_time
        ]
        if misses:
            position = min(misses, key=lambda p: (_last_reviewed(p, practice), p))
            return candidates[position], "review"

    recent_half = _distinct(
        (item.position_fen for item in recent if item.reached), candidates
    )[: len(candidates) // 2]
    # The last targets go first. In a small pool the other order can leave only the reply
    # just skipped, and offer it again until it is reached.
    available = _without(_without(candidates, last_targets), recent_half)
    # Sorted, so a seeded draw does not depend on hash order.
    ordered = sorted(available)
    weights = [
        candidate_weight(candidates[p], practice, anchor_fen, len(candidates))
        for p in ordered
    ]
    return candidates[rng.choices(ordered, weights)[0]], "weighted"


def _least_recent_edge(edges: Iterable[ReplyEdge], practice: PracticeHistory) -> ReplyEdge:
    def order(edge: ReplyEdge):
        last = practice.last_faced_edge.get(edge.key)
        return (last is not None, *(last or ()), edge.parent_fen)

    return min(edges, key=order)


# --- routes ---------------------------------------------------------------------------


def _replay(line: list[str]) -> list[str]:
    """Positions of a line from the standard start, including the start."""
    board = chess.Board()
    fens = [normalize_fen(board.fen())]
    for uci in line:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError as exc:
            raise InvalidSchedule(f"Invalid move in drill line: {uci}") from exc
        if move not in board.legal_moves:
            raise InvalidSchedule(f"Illegal move in drill line: {uci}")
        board.push(move)
        fens.append(normalize_fen(board.fen()))
    return fens


def anchor_ply(line: list[str], anchor_fen: str) -> int:
    """The ply at which ``line`` passes the anchor."""
    fens = _replay(line)
    if anchor_fen not in fens:
        raise InvalidSchedule("The line does not pass the chosen opening")
    return fens.index(anchor_fen)


def _line_to_anchor(routing: RoutingView, anchor: Anchor) -> list[str]:
    """The anchor's own line, or the one today's opponent rule would choose."""
    if anchor.line:
        return list(anchor.line)
    route_map = route_map_for_target(routing, anchor.fen, None, anchor.route_mode)
    fen = normalize_fen(chess.Board().fen())
    line: list[str] = []
    while fen != anchor.fen and len(line) < MAX_DRILL_LINE_PLY:
        move = opponent_route_move(routing, route_map, fen)
        if move is None:
            raise ValueError("The chosen opening cannot be reached")
        line.append(move.uci)
        fen = move.resulting_fen
    return line


def _shortest_line(
    pool: ReplyPool, parent_fen: str, avoid: list[str] | None, rng: random.Random
) -> list[str]:
    """A random shortest line from the pool's start to ``parent_fen``.

    Every shortest line is equally likely, except ``avoid``, which is used only when
    there is no other.
    """
    counts: dict[str, int] = {pool.start_fen: 1}

    def count(fen: str) -> int:
        """Shortest lines into ``fen``. At most MAX_DRILL_LINE_PLY deep."""
        if fen not in counts:
            counts[fen] = sum(count(parent) for parent, _ in pool.shortest_into[fen])
        return counts[fen]

    count(parent_fen)

    while True:
        line: list[str] = []
        fen = parent_fen
        while fen != pool.start_fen:
            moves = pool.shortest_into[fen]
            fen, uci = rng.choices(moves, [counts[p] for p, _ in moves])[0]
            line.append(uci)
        line.reverse()
        if line != avoid or counts[parent_fen] == 1:
            return line


def _route_map(
    routing: RoutingView,
    anchor: Anchor,
    focus: Focus | None,
    edge: ReplyEdge | None,
    route: list[str],
) -> DrillRouteMap:
    return assigned_route_map(
        routing,
        anchor_fen=anchor.fen,
        anchor_line=anchor.line,
        anchor_route_mode=anchor.route_mode,
        focus_fen=focus.fen if focus is not None else None,
        parent_fen=edge.parent_fen if edge is not None else None,
        reply_uci=edge.reply.uci if edge is not None else None,
        route=route,
    )


def route_map_for_session(
    routing: RoutingView, session: GameSession, assignment: DrillAssignment | None
) -> DrillRouteMap:
    """The route of a drill, for every consumer: opponent play, checks and guidance.

    Raises ValueError when the saved route is unusable.
    """
    line = decode_uci_line(session.drill_line)
    if assignment is None or (
        assignment.position_fen is None and assignment.focus_fen is None
    ):
        return route_map_for_target(
            routing, session.drill_opening_key, line, session.drill_route_mode
        )
    return assigned_route_map(
        routing,
        anchor_fen=assignment.anchor_fen,
        anchor_line=decode_uci_line(assignment.anchor_line),
        anchor_route_mode=assignment.anchor_route_mode,
        focus_fen=assignment.focus_fen,
        parent_fen=assignment.parent_fen,
        reply_uci=assignment.reply_uci,
        route=line or [],
    )


# --- planning a drill -----------------------------------------------------------------


def _checked_focus(
    routing: RoutingView, anchor: Anchor, focus: Focus | None
) -> Focus | None:
    if focus is None or focus.fen == anchor.fen:
        return None
    if _replay(focus.line)[-1] != focus.fen:
        raise InvalidSchedule("The focus line does not reach the focus position")
    prefix = _line_to_anchor(routing, anchor)
    tail = focus.line[anchor_ply(focus.line, anchor.fen):]
    checked = Focus(focus.fen, prefix + tail)
    try:
        _route_map(routing, anchor, checked, None, checked.line)
    except ValueError as exc:
        raise InvalidSchedule(str(exc)) from exc
    return checked


def _lock_assignments(db: Session, user_id: int, player_color: str) -> None:
    """Serialize scheduled starts for one player and colour, until the commit.

    Two starts at once then see each other's assignment. The user id is folded into the
    second key; two users sharing one only wait for each other.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    objid = (user_id * 2 + (player_color == "black")) % (2**31)
    db.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:classid AS integer), CAST(:objid AS integer))"),
        {"classid": ASSIGNMENT_LOCK_CLASSID, "objid": objid},
    )


def _recent_assignments(
    db: Session, user_id: int, player_color: str, anchor_fen: str
) -> list[RecentAssignment]:
    rows = db.execute(
        select(
            DrillAssignment.kind,
            DrillAssignment.draw,
            DrillAssignment.position_fen,
            GameSession.drill_root_reached_ply,
            GameSession.drill_line,
        )
        .join(GameSession, GameSession.id == DrillAssignment.session_id)
        .where(
            DrillAssignment.user_id == user_id,
            DrillAssignment.player_color == player_color,
            DrillAssignment.anchor_fen == anchor_fen,
        )
        .order_by(DrillAssignment.created_at.desc(), DrillAssignment.session_id.desc())
    )
    return [
        RecentAssignment(
            kind=row.kind,
            draw=row.draw,
            position_fen=row.position_fen,
            reached=row.drill_root_reached_ply is not None,
            route=decode_uci_line(row.drill_line),
        )
        for row in rows
    ]


@dataclass
class _Eligible:
    """The pool as this player can reach it, shrinking as unusable edges are dropped."""

    pool: ReplyPool
    candidates: dict[str, Candidate] = field(init=False)

    def __post_init__(self) -> None:
        self.candidates = dict(self.pool.candidates)

    def drop(self, edge: ReplyEdge) -> None:
        position = edge.reply.resulting_fen
        candidate = self.candidates[position]
        edges = tuple(other for other in candidate.edges if other != edge)
        if edges:
            self.candidates[position] = Candidate(position, edges, candidate.is_first_reply)
        else:
            del self.candidates[position]


def plan_next_drill(
    db: Session,
    routing: RoutingView,
    *,
    user_id: int,
    player_color: str,
    anchor: Anchor,
    focus: Focus | None,
    rng: random.Random | None = None,
) -> DrillPlan:
    """Assign the next reply under ``anchor``, or fall back to drilling the anchor.

    On PostgreSQL this leaves the assignment lock held. The caller commits the session
    and its assignment in the same transaction.
    """
    rng = rng or random.SystemRandom()

    def fallback(reason: FallbackReason, count: int = 0) -> DrillPlan:
        # Under a focus the focus itself is drilled, never another line.
        return DrillPlan(
            anchor=anchor,
            focus=focus,
            edge=None,
            kind="next",
            target_fen=focus.fen if focus is not None else anchor.fen,
            line=focus.line if focus is not None else anchor.line,
            route_mode="prefer_line" if focus is not None else anchor.route_mode,
            draw="fallback",
            fallback_reason=reason,
            candidate_count=count,
        )

    if not routing.has_position(anchor.fen):
        if focus is not None:
            raise InvalidSchedule("The chosen opening is outside the book")
        return fallback("anchor_off_book")
    focus = _checked_focus(routing, anchor, focus)
    start_fen = focus.fen if focus is not None else anchor.fen
    every_reply = build_reply_pool(routing, start_fen, player_color)
    if not every_reply.candidates:
        if focus is not None:
            raise FocusExhausted("The book has no replies below this position")
        return fallback("no_book_replies")

    # Everything slow is read before the lock.
    practice = load_practice_history(
        db, routing, user_id=user_id, player_color=player_color, edges=every_reply.edges
    )
    eligible = _Eligible(
        build_reply_pool(routing, start_fen, player_color, practice.known_moves)
    )
    count = len(eligible.candidates)
    if count == 0:
        return fallback("no_known_move")
    try:
        prefix = focus.line if focus is not None else _line_to_anchor(routing, anchor)
    except ValueError:
        return fallback("no_valid_route", count)

    _lock_assignments(db, user_id, player_color)
    recent = _recent_assignments(db, user_id, player_color, anchor.fen)
    while eligible.candidates:
        candidate, draw = choose_candidate(
            eligible.candidates, practice, recent, anchor.fen, rng
        )
        edge = _least_recent_edge(candidate.edges, practice)
        last_route = next(
            (r.route for r in recent if r.position_fen == candidate.position_fen and r.route),
            None,
        )
        avoid = last_route[len(prefix):-1] if last_route is not None else None
        route = [
            *prefix,
            *_shortest_line(eligible.pool, edge.parent_fen, avoid, rng),
            edge.reply.uci,
        ]
        try:
            _route_map(routing, anchor, focus, edge, route)
        except ValueError:
            eligible.drop(edge)
            continue
        return DrillPlan(
            anchor=anchor,
            focus=focus,
            edge=edge,
            kind="next",
            target_fen=candidate.position_fen,
            line=route,
            route_mode="prefer_line",
            draw=draw,
            candidate_count=count,
        )
    return fallback("no_valid_route", count)


def plan_explicit_drill(
    routing: RoutingView,
    *,
    player_color: str,
    anchor: Anchor,
    focus: Focus | None,
    parent_fen: str,
    reply_uci: str,
    line: list[str],
) -> DrillPlan:
    """Drill the reply the player picked, by the line they picked it from.

    Raises InvalidSchedule when the line skips the anchor or the focus, or the move is
    not a book reply. The player's moves on the way may be ones they have never played.
    """
    if not routing.has_position(anchor.fen):
        raise InvalidSchedule("The chosen opening is outside the book")
    focus = _checked_focus(routing, anchor, focus)
    reply = reference_opening_reply(routing, parent_fen, reply_uci)
    if reply is None or active_color(parent_fen) == player_color:
        raise InvalidSchedule("The chosen move is not a book reply")
    if _replay(line)[-1] != parent_fen:
        raise InvalidSchedule("The line does not reach the chosen reply")
    edge = ReplyEdge(parent_fen, reply)
    route = [*line, reply_uci]
    try:
        _route_map(routing, anchor, focus, edge, route)
    except ValueError as exc:
        raise InvalidSchedule(str(exc)) from exc
    return DrillPlan(
        anchor=anchor,
        focus=focus,
        edge=edge,
        kind="explicit",
        target_fen=reply.resulting_fen,
        line=route,
        route_mode="prefer_line",
    )
