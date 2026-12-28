"""What a player has already achieved on one drill target (g-drill-line-clear).

A *run* is the number of accepted player moves after the target in one drill; three of
them clear the line. Everything here is read from earlier drills when a new one starts.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass

import chess
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    DrillVariationClear,
    GameSession,
    SessionMove,
    decode_uci_line,
    encode_uci_line,
)
from app.ply_coordinates import ply_after
from app.session_contracts import (
    DRILL_SESSION_MODE,
    VISIBLE_DRILL_STATE,
    resolve_drill_threshold,
)

logger = logging.getLogger(__name__)

CLEAR_RUN = 3
# The opponent reply that starts a clear, then player/opponent/player/opponent/player:
# the third accepted move always lands this many plies after that reply.
CLEAR_PLIES_AFTER_REPLY = 2 * CLEAR_RUN - 1


@dataclass(frozen=True)
class DrillHistory:
    """``best_run`` is None when no earlier drill is comparable at this limit."""

    best_run: int | None
    previously_cleared: bool


def is_player_ply(ply: int, player_color: str) -> bool:
    return ply % 2 == (1 if player_color == "white" else 0)


def accepted_moves_through(root_ply: int, accepted_ply: int, player_color: str) -> int:
    """Player moves after the boundary, up to and including ``accepted_ply``."""
    first = root_ply + 1 if is_player_ply(root_ply + 1, player_color) else root_ply + 2
    return max(0, (accepted_ply - first) // 2 + 1)


def earliest_clear_ply(root_ply: int, player_color: str) -> int:
    """The player's third turn after the boundary."""
    first = root_ply + 1 if is_player_ply(root_ply + 1, player_color) else root_ply + 2
    return first + 2 * (CLEAR_RUN - 1)


def accepted_plies_from_line(
    plies: set[int], root_ply: int, player_color: str, *, natural_end: bool
) -> set[int]:
    """The accepted player plies of a drill that saved no accepted ply.

    The opponent only answers an accepted move, so a player move counts when the next ply
    exists. That leaves out a failing move without reading any evaluation. A game that
    ended naturally got there on an accepted move, so its last ply counts too.
    """
    last_ply = max(plies, default=0)
    return {
        ply
        for ply in plies
        if ply > root_ply
        and is_player_ply(ply, player_color)
        and (ply + 1 in plies or (natural_end and ply == last_ply))
    }


def run_from_line(
    plies: set[int], root_ply: int, player_color: str, *, natural_end: bool
) -> int:
    """The run of a drill that saved no accepted ply."""
    return len(
        accepted_plies_from_line(plies, root_ply, player_color, natural_end=natural_end)
    )


def load_drill_history(
    db: Session,
    *,
    user_id: int,
    player_color: str,
    opening_key: str,
    limit_cp: int,
) -> DrillHistory:
    """Read the player's earlier drills of this target and colour.

    ``best_run`` counts only drills played at ``limit_cp`` or tighter: a move that passes
    a tight limit passes a looser one too. ``previously_cleared`` ignores the limit.
    Drills with no confirmed boundary have no run, and converted ones are normal games.
    """
    drills = db.execute(
        select(
            GameSession.id,
            GameSession.drill_root_reached_ply,
            GameSession.drill_accepted_ply,
            GameSession.drill_cleared_at,
            GameSession.drill_terminal_reason,
            GameSession.drill_strictness,
            GameSession.drill_strictness_cp,
        ).where(
            GameSession.user_id == user_id,
            GameSession.session_mode == DRILL_SESSION_MODE,
            GameSession.player_color == player_color,
            GameSession.drill_opening_key == opening_key,
            GameSession.drill_root_reached_ply.is_not(None),
            GameSession.drill_state != VISIBLE_DRILL_STATE,
        )
    ).all()

    plies_by_session: defaultdict[uuid.UUID, set[int]] = defaultdict(set)
    without_accepted_ply = [d.id for d in drills if d.drill_accepted_ply is None]
    if without_accepted_ply:
        for session_id, move_number, color in db.execute(
            select(SessionMove.session_id, SessionMove.move_number, SessionMove.color).where(
                SessionMove.session_id.in_(without_accepted_ply)
            )
        ):
            plies_by_session[session_id].add(ply_after(move_number, color))

    best_run: int | None = None
    previously_cleared = False
    for drill in drills:
        root_ply = drill.drill_root_reached_ply
        if drill.drill_accepted_ply is not None:
            run = accepted_moves_through(root_ply, drill.drill_accepted_ply, player_color)
        else:
            run = run_from_line(
                plies_by_session[drill.id],
                root_ply,
                player_color,
                natural_end=drill.drill_terminal_reason == "natural_end",
            )
        if drill.drill_cleared_at is not None:
            run = max(run, CLEAR_RUN)
        previously_cleared = previously_cleared or run >= CLEAR_RUN
        threshold = resolve_drill_threshold(drill)
        if threshold is not None and threshold <= limit_cp:
            best_run = run if best_run is None else max(best_run, run)

    if not previously_cleared:
        # A drill of another target can clear this position on its way past.
        previously_cleared = (
            db.execute(
                select(DrillVariationClear.id)
                .where(
                    DrillVariationClear.user_id == user_id,
                    DrillVariationClear.player_color == player_color,
                    DrillVariationClear.position_fen == opening_key,
                )
                .limit(1)
            ).first()
            is not None
        )
    return DrillHistory(best_run=best_run, previously_cleared=previously_cleared)


def saved_accepted_ply(
    db: Session, session: GameSession, accepted_ply: int | None
) -> int | None:
    """``accepted_ply`` when it is a player turn after the boundary on the saved line."""
    root_ply = session.drill_root_reached_ply
    if (
        accepted_ply is None
        or root_ply is None
        or accepted_ply <= root_ply
        or not is_player_ply(accepted_ply, session.player_color)
    ):
        return None
    on_saved_line = db.execute(
        select(SessionMove.id).where(
            SessionMove.session_id == session.id,
            SessionMove.move_number == (accepted_ply + 1) // 2,
            SessionMove.color == session.player_color,
        )
    ).first()
    return accepted_ply if on_saved_line is not None else None


def replay_line_from_session(db: Session, session: GameSession) -> str | None:
    """The drill's saved moves up to its last opponent reply, in ``drill_line`` form.

    Only the unbroken, legal prefix from the first move is usable: a gap means the final
    upload never landed, and what follows it cannot be replayed. None when no opponent
    move survives, in which case a retry simply plays without a saved line.

    A drill that was itself a retry and stopped partway through its line passes on the
    whole of it, so missing earlier the second time does not lose the later replies.
    """
    rows = db.execute(
        select(SessionMove.move_number, SessionMove.color, SessionMove.move_san).where(
            SessionMove.session_id == session.id
        )
    ).all()
    san_by_ply = {ply_after(number, color): san for number, color, san in rows}
    board = chess.Board()
    line: list[str] = []
    opponent_end = 0
    for ply in range(1, len(san_by_ply) + 1):
        san = san_by_ply.get(ply)
        if san is None:
            break
        try:
            move = board.push_san(san)
        except ValueError:
            break
        line.append(move.uci())
        if not is_player_ply(ply, session.player_color):
            opponent_end = ply
    earlier_line = decode_uci_line(session.drill_replay_line) or []
    if (
        len(earlier_line) > opponent_end
        and earlier_line[:opponent_end] == line[:opponent_end]
    ):
        return session.drill_replay_line
    if opponent_end == 0:
        logger.warning("drill retry has no line to replay session_id=%s", session.id)
        return None
    return encode_uci_line(line[:opponent_end])
