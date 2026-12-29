"""What a player has practised near one opening, from their saved games and drills (g-acsr).

Read once when a scheduled drill starts, and once when the replies below its opening are
listed afterwards (see drill_reply_tree). Every fact comes from saved rows, so none of it
depends on whether the opening scores are current. The opening tree's edge counters are
deliberately not used: they pass any move under 50 cp whatever the drill's limit was, and
they count guided moves.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.drill_progress import accepted_plies_from_line, is_player_ply
from app.drill_variations import (
    DRILL_COLUMNS,
    START_POSITION_FEN,
    VariationHistory,
    as_utc,
    confirmed_drill_conditions,
    fold_drills,
    position_key,
    session_order,
)
from app.models import DrillAssignment, GameSession, SessionMove
from app.opening_densify import RoutingView
from app.ply_coordinates import ply_after
from app.session_contracts import (
    DRILL_SESSION_MODE,
    NORMAL_MOVE_SEGMENT,
    visible_session_filter,
)

# (parent position, resulting position). Two moves never lead to the same position.
Edge = tuple[str, str]
# Sessions are ordered by start time, then id.
SessionOrder = tuple[datetime, uuid.UUID]


@dataclass(frozen=True)
class DrillStart:
    order: SessionOrder
    target_fen: str
    # The assignment's anchor, or the drill's own target when it was not scheduled.
    anchor_fen: str


@dataclass(frozen=True)
class PracticeHistory:
    # Clears, bests and the retry flag, from the one definition the display also uses.
    variations: dict[str, VariationHistory]
    # Sessions in which the player made each move on their own.
    known_moves: dict[Edge, int]
    # Sessions in which the opponent played each reply, by resulting position.
    faced: dict[str, int]
    last_faced: dict[str, SessionOrder]
    last_faced_edge: dict[Edge, SessionOrder]
    # Every drill of this colour, oldest first, including those that never reached
    # their target.
    drills: tuple[DrillStart, ...]


@dataclass(frozen=True)
class SessionPractice:
    """What one game or confirmed drill shows, in ``wanted`` edges only."""

    session_id: uuid.UUID
    order: SessionOrder
    # Moves the player made on their own: not guided, missed or never graded.
    known: frozenset[Edge]
    # Replies the opponent played, by ply. A drill's guided replies are left out.
    faced: dict[int, Edge]


def load_practice_history(
    db: Session,
    routing: RoutingView,
    *,
    user_id: int,
    player_color: str,
    edges: Collection[Edge],
) -> PracticeHistory:
    """Read the player's games and drills of one colour, keeping only ``edges``."""
    drills = _load_confirmed_drills(db, user_id, player_color)
    sessions, fens_by_drill = _read_sessions(db, user_id, player_color, drills, edges)

    known_moves: defaultdict[Edge, int] = defaultdict(int)
    faced: defaultdict[str, int] = defaultdict(int)
    last_faced: dict[str, SessionOrder] = {}
    last_faced_edge: dict[Edge, SessionOrder] = {}
    # Oldest first, so the last write is the latest.
    for session in sessions:
        for edge in session.known:
            known_moves[edge] += 1
        faced_here = set(session.faced.values())
        for edge in faced_here:
            last_faced_edge[edge] = session.order
        for position in {edge[1] for edge in faced_here}:
            faced[position] += 1
            last_faced[position] = session.order

    return PracticeHistory(
        variations=fold_drills(
            db,
            routing,
            drills,
            fens_by_drill,
            user_id=user_id,
            player_color=player_color,
        ),
        known_moves=dict(known_moves),
        faced=dict(faced),
        last_faced=last_faced,
        last_faced_edge=last_faced_edge,
        drills=_load_drill_starts(db, user_id, player_color),
    )


def load_session_practice(
    db: Session, *, user_id: int, player_color: str, edges: Collection[Edge]
) -> list[SessionPractice]:
    """The same reading, one entry per game or confirmed drill, oldest first."""
    drills = _load_confirmed_drills(db, user_id, player_color)
    return _read_sessions(db, user_id, player_color, drills, edges)[0]


def _load_confirmed_drills(db: Session, user_id: int, player_color: str) -> list:
    conditions = confirmed_drill_conditions(user_id, player_color)
    return sorted(
        db.execute(select(*DRILL_COLUMNS).where(*conditions)).all(), key=session_order
    )


def _read_sessions(
    db: Session, user_id: int, player_color: str, drills: list, edges: Collection[Edge]
) -> tuple[list[SessionPractice], dict[uuid.UUID, dict[int, str]]]:
    """Each session's practice, and the position keys the drill histories fold."""
    drills_by_id = {drill.id: drill for drill in drills}
    wanted = set(edges)
    # Normalizing a FEN is slow, and the piece placement alone rules most of them out.
    prefixes = {_prefix(fen) for edge in wanted for fen in edge}

    lines: defaultdict[uuid.UUID, dict[int, tuple[str, str]]] = defaultdict(dict)
    orders: dict[uuid.UUID, SessionOrder] = {}
    for session_id, started_at, move_number, color, segment, fen_after in db.execute(
        select(
            SessionMove.session_id,
            GameSession.started_at,
            SessionMove.move_number,
            SessionMove.color,
            SessionMove.segment,
            SessionMove.fen_after,
        )
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .where(
            GameSession.user_id == user_id,
            GameSession.player_color == player_color,
            or_(
                and_(visible_session_filter(), GameSession.status == "ended"),
                and_(*confirmed_drill_conditions(user_id, player_color)),
            ),
        )
    ):
        lines[session_id][ply_after(move_number, color)] = (segment, fen_after)
        if session_id not in orders:
            orders[session_id] = (as_utc(started_at), session_id)

    sessions: list[SessionPractice] = []
    fens_by_drill: dict[uuid.UUID, dict[int, str]] = {}
    for session_id in sorted(lines, key=orders.__getitem__):
        line = lines[session_id]
        drill = drills_by_id.get(session_id)
        if drill is None:
            own_plies = {ply for ply, row in line.items() if row[0] == NORMAL_MOVE_SEGMENT}
            faced_plies = own_plies
        else:
            root_ply = drill.drill_root_reached_ply
            own_plies = accepted_plies(drill, set(line))
            faced_plies = {ply for ply in line if ply >= root_ply}
            fens_by_drill[session_id] = {
                ply: position_key(fen) or ""
                for ply, (_segment, fen) in line.items()
                if ply >= root_ply - 1
            }

        known: set[Edge] = set()
        faced: dict[int, Edge] = {}
        for ply in sorted(line):
            if _prefix(line[ply][1]) not in prefixes:
                continue
            by_player = is_player_ply(ply, player_color)
            if ply not in (own_plies if by_player else faced_plies):
                continue
            edge = _edge_at(line, ply)
            if edge is None or edge not in wanted:
                continue
            if by_player:
                known.add(edge)
            else:
                faced[ply] = edge
        sessions.append(
            SessionPractice(session_id, orders[session_id], frozenset(known), faced)
        )
    return sessions, fens_by_drill


def _prefix(fen: str) -> str:
    # Stored FENs may carry an en passant square that the key drops.
    return " ".join(fen.split(" ", 3)[:3])


def _edge_at(line: dict[int, tuple[str, str]], ply: int) -> Edge | None:
    if ply == 1:
        parent: str | None = START_POSITION_FEN
    else:
        previous = line.get(ply - 1)
        parent = position_key(previous[1]) if previous is not None else None
    position = position_key(line[ply][1])
    return (parent, position) if parent is not None and position is not None else None


def accepted_plies(drill, plies: set[int]) -> set[int]:
    """The player's accepted plies among a confirmed drill's saved ``plies``."""
    root_ply = drill.drill_root_reached_ply
    if drill.drill_accepted_ply is None:
        return accepted_plies_from_line(
            plies,
            root_ply,
            drill.player_color,
            natural_end=drill.drill_terminal_reason == "natural_end",
        )
    return {
        ply
        for ply in plies
        if root_ply < ply <= drill.drill_accepted_ply
        and is_player_ply(ply, drill.player_color)
    }


def _load_drill_starts(
    db: Session, user_id: int, player_color: str
) -> tuple[DrillStart, ...]:
    rows = db.execute(
        select(
            GameSession.id,
            GameSession.started_at,
            GameSession.drill_opening_key,
            DrillAssignment.anchor_fen,
        )
        .outerjoin(DrillAssignment, DrillAssignment.session_id == GameSession.id)
        .where(
            GameSession.user_id == user_id,
            GameSession.player_color == player_color,
            GameSession.session_mode == DRILL_SESSION_MODE,
            GameSession.drill_opening_key.is_not(None),
        )
    ).all()
    return tuple(
        DrillStart(
            order=session_order(row),
            target_fen=row.drill_opening_key,
            anchor_fen=row.anchor_fen or row.drill_opening_key,
        )
        for row in sorted(rows, key=session_order)
    )
