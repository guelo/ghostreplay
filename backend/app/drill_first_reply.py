"""Maia3 chooses a drill's first reply where the book has none (g-drill-offbook).

Such a drill has no reply to schedule, and a due Ghost target would otherwise answer first
every time. Plausibility comes before novelty: only moves Maia3 itself draws inside
``FIRST_REPLY_TOP_P`` are played, so a repeat is accepted when it offers nothing else.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from time import monotonic

import chess
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import opponent_move_controller
from app.drill_variations import confirmed_drill_conditions, position_key
from app.fen import normalize_fen
from app.maia3_client import Maia3Error
from app.models import DrillAssignment, GameSession, SessionMove
from app.opponent_move_controller import ControllerMove
from app.ply_coordinates import ply_after
from app.session_contracts import ply_after_expr

# Measured on 2026-12-28 with the production temperature curve; the table is in the bead.
# The pinned engine also drops the move that crosses the limit, so this is stricter than
# Top-P usually is. Published values do not carry over: 0.90 dropped replies Maia3 plays a
# third of the time and more often left only one.
FIRST_REPLY_TOP_P = 0.95
MAX_DRAWS = 5
# Different replies avoided, and how many earlier drills are searched for them.
RECENT_REPLIES = 3
LOOKBACK_DRILLS = 20
# Counted from the start of the first draw. No redraw runs past it.
FIRST_REPLY_TIME_LIMIT_S = 1.5

FALLBACK_REASONS = frozenset({"no_book_replies", "anchor_off_book"})


@dataclass(frozen=True)
class FirstReply:
    move: ControllerMove
    draws: int
    # The reply is one of the recent ones.
    repeat: bool


def first_reply_applies(
    db: Session, session_id: uuid.UUID, root_reached_ply: int | None, moves_played: int
) -> bool:
    """Whether the opponent's move now is the first one after an opening with no book reply.

    A history too short to have reached the opening is not trusted to say so.
    """
    if root_reached_ply is None or moves_played - root_reached_ply not in (0, 1):
        return False
    reason = db.execute(
        select(DrillAssignment.fallback_reason).where(
            DrillAssignment.session_id == session_id
        )
    ).scalar()
    return reason in FALLBACK_REASONS


def recent_first_replies(
    db: Session,
    *,
    session_id: uuid.UUID,
    user_id: int,
    player_color: str,
    opening_key: str,
    fen: str,
    plies_after_opening: int,
) -> list[str]:
    """The last different replies this player got in ``fen``, newest first, as positions.

    Read from saved moves, because recorded decisions expire. Each earlier drill is read
    at its own arrival ply: move orders of different length reach the same opening.
    """
    drills = (
        select(GameSession.id, GameSession.started_at, GameSession.drill_root_reached_ply)
        .where(
            *confirmed_drill_conditions(user_id, player_color),
            GameSession.drill_opening_key == opening_key,
            GameSession.id != session_id,
        )
        .order_by(GameSession.started_at.desc(), GameSession.id.desc())
        .limit(LOOKBACK_DRILLS)
        .subquery()
    )
    ply = ply_after_expr(SessionMove.move_number, SessionMove.color)
    asked_at = drills.c.drill_root_reached_ply + plies_after_opening
    # Newest drill first, and dicts keep that order.
    lines: defaultdict[uuid.UUID, dict[int, str]] = defaultdict(dict)
    for row in db.execute(
        select(
            SessionMove.session_id,
            SessionMove.move_number,
            SessionMove.color,
            SessionMove.fen_after,
            asked_at.label("asked_at"),
        )
        .join(drills, drills.c.id == SessionMove.session_id)
        .where(ply.between(asked_at, asked_at + 1))
        .order_by(drills.c.started_at.desc(), drills.c.id.desc())
    ):
        lines[row.session_id][ply_after(row.move_number, row.color) - row.asked_at] = (
            row.fen_after
        )

    position = normalize_fen(fen)
    replies: dict[str, None] = {}
    for line in lines.values():
        if len(line) < 2 or position_key(line[0]) != position:
            continue
        reply = position_key(line[1])
        if reply is not None:
            replies.setdefault(reply)
    return list(replies)[:RECENT_REPLIES]


def choose_first_reply(
    *, fen: str, moves: list[str], target_elo: int, recent: Sequence[str]
) -> FirstReply:
    """Draw until a reply is not in ``recent``, or settle for the least recent one drawn.

    Raises what the first draw raised. A later failure only ends the redraws.
    """
    deadline = monotonic() + FIRST_REPLY_TIME_LIMIT_S
    drawn: dict[str, ControllerMove] = {}
    draws = 0
    # The first draw gets the engine's normal limit: there is nothing to play yet.
    timeout_s: float | None = None
    while draws < MAX_DRAWS and (timeout_s is None or timeout_s > 0):
        try:
            move = opponent_move_controller.choose_move(
                fen=fen,
                target_elo=target_elo,
                moves=moves,
                top_p=FIRST_REPLY_TOP_P,
                timeout_s=timeout_s,
            )
        except (Maia3Error, ValueError):
            if not drawn:
                raise
            break
        draws += 1
        board = chess.Board(fen)
        board.push_uci(move.uci)
        position = normalize_fen(board.fen())
        if position not in recent:
            return FirstReply(move, draws, repeat=False)
        drawn[position] = move
        timeout_s = deadline - monotonic()
    # ``recent`` is newest first.
    least_recent = max(drawn, key=recent.index)
    return FirstReply(drawn[least_recent], draws, repeat=True)
