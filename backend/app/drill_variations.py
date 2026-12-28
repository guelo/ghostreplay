"""What a player has achieved against each book reply, across all their drills (g-6sdva).

A *variation* is the position after an opponent book reply at or after the drill's
target. Facing one starts a challenge: three accepted player moves in a row clear it. A
drill's own target has a history too, under the target position. The two share one key
exactly when the target is itself a book reply.

Two things are kept per position and they never undo each other. The accomplishment
(best run, clears) only advances. ``missed_last_time`` is a retry flag about the last
decisive result. Everything is derived from the saved drills and their surviving moves,
plus the permanent clear rows for what a takeback removed, so there is no progress table
to drift. The scheduler (g-acsr) must read the same functions.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Literal

import chess
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import Session, aliased

from app.drill_progress import (
    CLEAR_PLIES_AFTER_REPLY,
    CLEAR_RUN,
    accepted_moves_through,
    is_player_ply,
    run_from_line,
)
from app.drill_steering import book_moves_at
from app.fen import normalize_fen
from app.models import DrillVariationClear, GameSession, SessionMove
from app.opening_densify import RoutingView
from app.ply_coordinates import ply_after
from app.session_contracts import (
    DRILL_SESSION_MODE,
    VISIBLE_DRILL_STATE,
    ply_after_expr,
    resolve_drill_threshold,
)

START_POSITION_FEN = normalize_fen(chess.Board().fen())

# A display cooldown only. A clear inside it still counts and restarts the clock.
RETURN_AFTER = timedelta(hours=24)

ClearKind = Literal["first", "recovery", "return", "repeat"]


@dataclass(frozen=True)
class VariationHistory:
    """One position's history. ``best_run`` is capped at a clear."""

    best_run: int = 0
    clear_count: int = 0
    missed_last_time: bool = False
    # The standard for the retry flag: the limit of the most recent clear.
    last_clear_cp: int | None = None
    # None when that clear's time is unknown. An older time must not stand in for it.
    last_cleared_at: datetime | None = None
    # Start time of the drill that set the retry flag. None whenever the flag is off.
    missed_at: datetime | None = None


NO_HISTORY = VariationHistory()


@dataclass(frozen=True)
class DrillOutcome:
    """What one drill did, by position. Clears come before the miss that ended it."""

    limit_cp: int
    runs: dict[str, int] = field(default_factory=dict)
    # Clear time by position; None when unknown.
    clears: dict[str, datetime | None] = field(default_factory=dict)
    # The ply at which each book reply was cleared, for those the saved line proves.
    clear_plies: dict[str, int] = field(default_factory=dict)
    missed: frozenset[str] = frozenset()
    miss_loss_cp: int | None = None
    started_at: datetime | None = None


def as_utc(value: datetime) -> datetime:
    # SQLite hands stored timestamps back without their zone.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def session_order(session) -> tuple[datetime, uuid.UUID]:
    """Drills are ordered by start, never by end, clear time or arrival of a write."""
    return (as_utc(session.started_at), session.id)


def position_key(fen: str) -> str | None:
    """``normalize_fen`` for a stored FEN, without parsing a board when it can be avoided.

    Normalization changes only the en passant field, so a FEN without one is already
    normal once its clocks are dropped.
    """
    parts = fen.split(" ")
    if len(parts) >= 4 and parts[3] == "-":
        return " ".join(parts[:4])
    try:
        return normalize_fen(fen)
    except ValueError:
        return None


class BookReplies:
    """Recognizes book replies from the positions around them, remembering answers."""

    def __init__(self, routing: RoutingView) -> None:
        self._routing = routing
        self._known: dict[tuple[str, str], bool] = {}

    def contains(self, parent_fen: str, resulting_fen: str) -> bool:
        key = (parent_fen, resulting_fen)
        if key not in self._known:
            self._known[key] = self._lookup(parent_fen, resulting_fen)
        return self._known[key]

    def _lookup(self, parent_fen: str, resulting_fen: str) -> bool:
        return any(
            move.resulting_fen == resulting_fen
            for move in book_moves_at(self._routing, parent_fen)
        )


def drill_outcome(
    drill,
    fens: dict[int, str],
    saved_clears: dict[str, datetime | None],
    book: BookReplies,
) -> DrillOutcome:
    """Read one confirmed drill. ``fens`` maps each saved ply to its position key."""
    root_ply = drill.drill_root_reached_ply
    color = drill.player_color
    accepted_ply = drill.drill_accepted_ply
    target = drill.drill_opening_key
    plies = set(fens)

    def run_after(ply: int) -> int:
        if accepted_ply is not None:
            run = accepted_moves_through(ply, accepted_ply, color)
        else:
            run = run_from_line(
                plies,
                ply,
                color,
                natural_end=drill.drill_terminal_reason == "natural_end",
            )
        return min(run, CLEAR_RUN)

    def book_reply_at(ply: int) -> str | None:
        if ply < root_ply or is_player_ply(ply, color):
            return None
        parent = START_POSITION_FEN if ply == 1 else fens.get(ply - 1)
        position = fens.get(ply)
        if parent is None or position is None or not book.contains(parent, position):
            return None
        return position

    runs = {target: run_after(root_ply)}
    clear_plies: dict[str, int] = {}
    if drill.drill_cleared_at is not None:
        runs[target] = CLEAR_RUN
    for ply in sorted(plies):
        position = book_reply_at(ply)
        if position is None:
            continue
        run = run_after(ply)
        runs[position] = max(runs.get(position, 0), run)
        if run == CLEAR_RUN:
            clear_plies.setdefault(position, ply + CLEAR_PLIES_AFTER_REPLY)
    # The saved row stands even when a takeback has since removed the moves.
    for position in saved_clears:
        runs[position] = CLEAR_RUN

    clears = {
        position: saved_clears.get(position)
        for position, run in runs.items()
        if run == CLEAR_RUN
    }
    if drill.drill_cleared_at is not None:
        clears[target] = drill.drill_cleared_at

    missed: set[str] = set()
    if drill.drill_terminal_reason == "accuracy":
        if accepted_ply is not None:
            reply_ply = accepted_ply + 1
        else:
            reply_ply = max((p for p in plies if is_player_ply(p, color)), default=0) - 1
        immediate = book_reply_at(reply_ply)
        if immediate is not None:
            missed.add(immediate)
        if runs[target] < CLEAR_RUN:
            missed.add(target)

    limit_cp = resolve_drill_threshold(drill)
    assert limit_cp is not None  # the tier is CHECK-constrained to known values
    return DrillOutcome(
        limit_cp=limit_cp,
        runs=runs,
        clears=clears,
        clear_plies=clear_plies,
        missed=frozenset(missed),
        miss_loss_cp=drill.drill_miss_loss_cp,
        started_at=as_utc(drill.started_at),
    )


def miss_qualifies(history: VariationHistory, limit_cp: int, loss_cp: int | None) -> bool:
    """Whether a miss sets the retry flag, judged by the most recent clear's limit.

    A higher limit is looser. Missing at a tighter limit than the player has cleared is
    only a setback when the move would have failed the earlier limit too.
    """
    if history.last_clear_cp is None or limit_cp >= history.last_clear_cp:
        return True
    return loss_cp is not None and loss_cp > history.last_clear_cp


def fold_outcomes(outcomes: Iterable[DrillOutcome]) -> dict[str, VariationHistory]:
    """Combine drills given in session order."""
    histories: dict[str, VariationHistory] = {}
    for outcome in outcomes:
        for position, run in outcome.runs.items():
            history = histories.get(position, NO_HISTORY)
            history = replace(history, best_run=max(history.best_run, run))
            if position in outcome.clears:
                history = replace(
                    history,
                    clear_count=history.clear_count + 1,
                    missed_last_time=False,
                    last_clear_cp=outcome.limit_cp,
                    last_cleared_at=outcome.clears[position],
                    missed_at=None,
                )
            histories[position] = history
        for position in outcome.missed:
            history = histories.get(position, NO_HISTORY)
            if miss_qualifies(history, outcome.limit_cp, outcome.miss_loss_cp):
                histories[position] = replace(
                    history, missed_last_time=True, missed_at=outcome.started_at
                )
    # A reply that was faced and never answered well is the same as a new one.
    return {
        position: history
        for position, history in histories.items()
        if history != NO_HISTORY
    }


def _position_prefix(position: str) -> str:
    # Stored FENs may carry an en passant square that the key drops, so match only the
    # fields before it. Callers compare the exact key afterwards.
    return " ".join(position.split(" ")[:3]) + " "


# Everything ``drill_outcome`` reads from a session.
DRILL_COLUMNS = (
    GameSession.id,
    GameSession.started_at,
    GameSession.player_color,
    GameSession.drill_opening_key,
    GameSession.drill_root_reached_ply,
    GameSession.drill_accepted_ply,
    GameSession.drill_cleared_at,
    GameSession.drill_terminal_reason,
    GameSession.drill_miss_loss_cp,
    GameSession.drill_strictness,
    GameSession.drill_strictness_cp,
)


def confirmed_drill_conditions(user_id: int, player_color: str) -> list:
    """The drills that count: confirmed at their target and never converted."""
    return [
        GameSession.user_id == user_id,
        GameSession.session_mode == DRILL_SESSION_MODE,
        GameSession.player_color == player_color,
        GameSession.drill_opening_key.is_not(None),
        GameSession.drill_root_reached_ply.is_not(None),
        GameSession.drill_state != VISIBLE_DRILL_STATE,
    ]


def fold_drills(
    db: Session,
    routing: RoutingView,
    drills: Iterable,
    fens_by_session: dict[uuid.UUID, dict[int, str]],
    *,
    user_id: int,
    player_color: str,
    position: str | None = None,
) -> dict[str, VariationHistory]:
    """Histories from drills already read, given in session order.

    ``fens_by_session`` holds each drill's position keys from one ply before its target;
    earlier plies are harmless.
    """
    conditions = [
        DrillVariationClear.user_id == user_id,
        DrillVariationClear.player_color == player_color,
    ]
    if position is not None:
        conditions.append(DrillVariationClear.position_fen == position)
    clears_by_session: defaultdict[uuid.UUID, dict[str, datetime | None]] = defaultdict(dict)
    for session_id, position_fen, cleared_at in db.execute(
        select(
            DrillVariationClear.session_id,
            DrillVariationClear.position_fen,
            DrillVariationClear.cleared_at,
        ).where(*conditions)
    ):
        clears_by_session[session_id][position_fen] = cleared_at
    book = BookReplies(routing)
    return fold_outcomes(
        drill_outcome(
            drill,
            fens_by_session.get(drill.id, {}),
            clears_by_session.get(drill.id, {}),
            book,
        )
        for drill in drills
    )


def load_variation_histories(
    db: Session,
    routing: RoutingView,
    *,
    user_id: int,
    player_color: str,
    before: GameSession | None = None,
    position: str | None = None,
) -> dict[str, VariationHistory]:
    """Every position this player has history on, from their drills of one colour.

    ``before`` leaves out that drill and any that started after it. ``position`` reads
    only the drills that touched one position, and returns at most that entry.
    """
    conditions = confirmed_drill_conditions(user_id, player_color)
    if position is not None:
        # Aliased, because the same conditions also filter a join on session_moves.
        touching_move = aliased(SessionMove)
        conditions.append(
            or_(
                GameSession.drill_opening_key == position,
                GameSession.id.in_(
                    select(DrillVariationClear.session_id).where(
                        DrillVariationClear.user_id == user_id,
                        DrillVariationClear.player_color == player_color,
                        DrillVariationClear.position_fen == position,
                    )
                ),
                exists()
                .where(
                    touching_move.session_id == GameSession.id,
                    touching_move.fen_after.startswith(
                        _position_prefix(position), autoescape=True
                    ),
                )
                .correlate(GameSession),
            )
        )
    drills = db.execute(select(*DRILL_COLUMNS).where(*conditions)).all()
    drills = sorted(drills, key=session_order)
    if before is not None:
        limit = session_order(before)
        drills = [drill for drill in drills if session_order(drill) < limit]
    if not drills:
        return {}

    histories = fold_drills(
        db,
        routing,
        drills,
        _load_positions(db, conditions),
        user_id=user_id,
        player_color=player_color,
        position=position,
    )
    if position is None:
        return histories
    return {position: histories[position]} if position in histories else {}


def _load_positions(db: Session, conditions: list) -> dict[uuid.UUID, dict[int, str]]:
    """Each matching drill's saved positions, from one ply before its target."""
    ply = ply_after_expr(SessionMove.move_number, SessionMove.color)
    positions: defaultdict[uuid.UUID, dict[int, str]] = defaultdict(dict)
    for session_id, move_number, color, fen_after in db.execute(
        select(
            SessionMove.session_id,
            SessionMove.move_number,
            SessionMove.color,
            SessionMove.fen_after,
        )
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .where(and_(*conditions), ply >= GameSession.drill_root_reached_ply - 1)
    ):
        # An unreadable FEN keeps its ply, because the run counts plies.
        positions[session_id][ply_after(move_number, color)] = position_key(fen_after) or ""
    return positions


def classify_clear(
    history: VariationHistory, cleared_at: datetime | None
) -> tuple[ClearKind, timedelta | None]:
    """What a clear means against the history before it, and the gap since the last one."""
    elapsed: timedelta | None = None
    if cleared_at is not None and history.last_cleared_at is not None:
        elapsed = max(
            as_utc(cleared_at) - as_utc(history.last_cleared_at), timedelta(0)
        )
    if history.clear_count == 0:
        return "first", None
    if history.missed_last_time:
        return "recovery", elapsed
    if elapsed is not None and elapsed >= RETURN_AFTER:
        return "return", elapsed
    return "repeat", elapsed


def after_clear(
    history: VariationHistory, limit_cp: int, cleared_at: datetime | None
) -> VariationHistory:
    return VariationHistory(
        best_run=CLEAR_RUN,
        clear_count=history.clear_count + 1,
        missed_last_time=False,
        last_clear_cp=limit_cp,
        last_cleared_at=cleared_at,
    )


def add_missing_clears(db: Session, routing: RoutingView, session: GameSession) -> int:
    """Write the clear rows this drill's saved line proves and no request delivered.

    ``cleared_at`` stays NULL, because when they were earned is not known here. Safe to
    repeat. The caller holds the session lock and commits.
    """
    if (
        session.drill_opening_key is None
        or session.drill_root_reached_ply is None
        or session.drill_state == VISIBLE_DRILL_STATE
    ):
        return 0
    saved = {
        position_fen: cleared_at
        for position_fen, cleared_at in db.execute(
            select(DrillVariationClear.position_fen, DrillVariationClear.cleared_at).where(
                DrillVariationClear.session_id == session.id
            )
        )
    }
    fens = _load_positions(db, [GameSession.id == session.id]).get(session.id, {})
    outcome = drill_outcome(session, fens, saved, BookReplies(routing))
    missing = {p: ply for p, ply in outcome.clear_plies.items() if p not in saved}
    for position, cleared_ply in missing.items():
        db.add(
            DrillVariationClear(
                session_id=session.id,
                user_id=session.user_id,
                player_color=session.player_color,
                position_fen=position,
                cleared_ply=cleared_ply,
                cleared_at=None,
            )
        )
    return len(missing)
