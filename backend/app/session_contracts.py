from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import and_, case, or_

from app.models import GameSession, ImportedGame
from app.ply_coordinates import ply_after

SessionMode = Literal["normal", "drill"]
DrillState = Literal["active", "root_reached", "failed", "abandoned", "converted"]
MoveSegment = Literal["normal", "drill"]

NORMAL_SESSION_MODE = "normal"
DRILL_SESSION_MODE = "drill"
VISIBLE_DRILL_STATE = "converted"
PLAYED_SESSION_SOURCE = "ghostreplay"
LICHESS_SESSION_SOURCE = "lichess"
NORMAL_MOVE_SEGMENT = "normal"
DRILL_MOVE_SEGMENT = "drill"
DRILL_STRICTNESS_TIER_THRESHOLDS: dict[str, int] = {
    "strict": 15,
    "standard": 35,
    "lenient": 50,
}


# SECOND DEFINITION EXISTS. Alembic revision 20260719_01
# (backfill_session_player_accuracy) freezes a SQL copy of this predicate —
# `session_mode = 'normal' OR drill_state = 'converted'` — because a migration
# must not depend on live ORM code that can change under it. If you edit the
# visibility rule here, that frozen copy does NOT follow. The population-parity
# matrix in test_release_b_pg_matrix.py is what holds the two together: it
# asserts the migration's SQL predicate, its coverage assertion, and these two
# functions agree over 8 session shapes x 3 seeded versions.
def visible_session_filter():
    return or_(
        GameSession.session_mode == NORMAL_SESSION_MODE,
        GameSession.drill_state == VISIBLE_DRILL_STATE,
    )


def is_visible_game_session(session: GameSession) -> bool:
    return session.session_mode == NORMAL_SESSION_MODE or session.drill_state == VISIBLE_DRILL_STATE


def played_session_filter():
    """Visible sessions that were played here: the population of the play stats.

    An imported game is visible (History, opening scores, targets) but was not played
    against the bot.
    """
    return and_(visible_session_filter(), GameSession.source == PLAYED_SESSION_SOURCE)


def ensure_played_session(session: GameSession) -> None:
    """Refuse a write that only makes sense for a session played here.

    An import's moves are written once, by the importer. Call this right after the
    ownership check, so another user's session still answers 403.
    """
    if session.source != PLAYED_SESSION_SOURCE:
        raise HTTPException(
            status_code=409,
            detail={"error_code": "IMPORTED_SESSION_READ_ONLY"},
        )


def external_game_url(imported: ImportedGame | None, player_color: str) -> str | None:
    """The page of an imported game, seen from the player's side. None for a played game.

    This is Lichess's canonical URL; the shorter ``/{id}/{color}`` only redirects to it.
    """
    if imported is None:
        return None
    return f"https://lichess.org/game/{imported.external_id}/{player_color}"


def resolve_drill_threshold(session: GameSession) -> int | None:
    if session.drill_strictness_cp is not None:
        return session.drill_strictness_cp
    return DRILL_STRICTNESS_TIER_THRESHOLDS.get(session.drill_strictness or "standard")


def normal_play_started_at(session: GameSession) -> datetime:
    # Amended drill policy (2026-06-01): a converted drill is one full normal
    # game whose timeline anchors to the drill's actual start, not conversion
    # time. Pre-continue moves count, so recency/window/duration use started_at.
    return session.started_at


def normal_play_started_at_expr():
    return GameSession.started_at


def ply_after_expr(move_number, color):
    """SQLAlchemy rendering of :func:`ply_after` for persisted move rows.

    Keep deletion/ordering predicates on the same canonical coordinate as the
    Python proof instead of duplicating the white/black arithmetic in SQL.
    """
    return (move_number - 1) * 2 + case((color == "white", 1), else_=2)


def segment_for_move(session: GameSession, move_number: int, color: str) -> MoveSegment:
    if session.session_mode == NORMAL_SESSION_MODE:
        return NORMAL_MOVE_SEGMENT
    if session.drill_state != VISIBLE_DRILL_STATE:
        return DRILL_MOVE_SEGMENT
    rated_start_ply = session.rated_start_ply
    if rated_start_ply is None:
        return DRILL_MOVE_SEGMENT
    return DRILL_MOVE_SEGMENT if ply_after(move_number, color) <= rated_start_ply else NORMAL_MOVE_SEGMENT


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
