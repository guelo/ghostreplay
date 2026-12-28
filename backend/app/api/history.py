from __future__ import annotations

import base64
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, func, literal, tuple_
from sqlalchemy.orm import Session

from app.accuracy import accuracy_for_sessions
from app.centipawn_loss import centipawn_loss_expr, round_half_up_cpl
from app.db import get_db
from app.models import GameSession, ImportedGame, SessionMove
from app.opening_roots import deepest_opening_name, get_opening_roots
from app.security import TokenPayload, get_current_user
from app.session_contracts import external_game_url, visible_session_filter

router = APIRouter(prefix="/api/history", tags=["history"])


class GameSummary(BaseModel):
    total_moves: int
    blunders: int
    mistakes: int
    inaccuracies: int
    # None IFF no player move has an eval_delta. 0 means perfect play, not missing
    # data. A partially analyzed game reports the average over the plies that
    # resolved (no completeness gate — unlike accuracy).
    average_centipawn_loss: int | None
    accuracy: int | None = None


class HistoryGame(BaseModel):
    session_id: uuid.UUID
    started_at: datetime
    ended_at: datetime | None
    result: str | None
    # 'ghostreplay' for a game played here, else where it was imported from.
    source: str
    # The game's page on the site it was imported from; None for a played game.
    external_url: str | None = None
    # None for an imported game, which has the opponent fields instead.
    engine_elo: int | None
    opponent_name: str | None = None
    opponent_rating: int | None = None
    player_color: str
    opening_name: str | None = None
    summary: GameSummary


class HistoryResponse(BaseModel):
    games: list[HistoryGame]
    # Pass it back as ``cursor`` for the next older page. None on the last page.
    next_cursor: str | None
    # Over all the user's games, not this page or the source filter.
    has_imported_games: bool


# ended_at is nullable and PostgreSQL and SQLite sort NULLs differently. Must match
# idx_game_sessions_user_history.
_sort_at = func.coalesce(GameSession.ended_at, GameSession.started_at)


def _encode_cursor(sort_at: datetime, session_id: uuid.UUID) -> str:
    # SQLite returns naive datetimes, which are UTC.
    aware = sort_at if sort_at.tzinfo else sort_at.replace(tzinfo=timezone.utc)
    stamp = aware.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return base64.urlsafe_b64encode(f"{stamp}|{session_id}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        stamp, session_id = (
            base64.b64decode(cursor, altchars=b"-_", validate=True).decode().split("|")
        )
        sort_at = datetime.fromisoformat(stamp)
        if sort_at.tzinfo is None:
            raise ValueError("cursor time has no zone")
        return sort_at.astimezone(timezone.utc), uuid.UUID(session_id)
    except (ValueError, OverflowError) as error:
        raise HTTPException(status_code=422, detail="Invalid cursor") from error


@router.get("", response_model=HistoryResponse)
def get_history(
    limit: int = Query(50, ge=1, le=100),
    source: Literal["all", "ghostreplay", "lichess"] = Query("all"),
    cursor: str | None = Query(None),
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> HistoryResponse:
    query = db.query(GameSession, _sort_at).filter(
        GameSession.user_id == user.user_id,
        GameSession.status == "ended",
        visible_session_filter(),
    )
    if source != "all":
        query = query.filter(GameSession.source == source)
    if cursor is not None:
        after_sort_at, after_id = _decode_cursor(cursor)
        query = query.filter(
            tuple_(_sort_at, GameSession.id)
            < tuple_(
                literal(after_sort_at, GameSession.ended_at.type),
                literal(after_id, GameSession.id.type),
            )
        )
    # One row more than the page tells whether there is a next one.
    rows = query.order_by(_sort_at.desc(), GameSession.id.desc()).limit(limit + 1).all()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last_session, last_sort_at = rows[-1]
        next_cursor = _encode_cursor(last_sort_at, last_session.id)
    sessions = [session for session, _ in rows]

    has_imported_games = db.query(
        db.query(ImportedGame).filter(ImportedGame.user_id == user.user_id).exists()
    ).scalar()

    if not sessions:
        return HistoryResponse(
            games=[], next_cursor=None, has_imported_games=has_imported_games
        )

    session_ids = [s.id for s in sessions]
    imports: dict[uuid.UUID, ImportedGame] = {}
    if has_imported_games:
        imports = {
            row.session_id: row
            for row in db.query(ImportedGame).filter(ImportedGame.session_id.in_(session_ids))
        }

    player_loss_expr = case(
        (
            SessionMove.color == GameSession.player_color,
            centipawn_loss_expr(SessionMove.eval_delta),
        ),
        else_=None,
    )
    player_move_expr = SessionMove.color == GameSession.player_color
    stats_rows = (
        db.query(
            SessionMove.session_id,
            func.count().label("total_moves"),
            func.sum(
                case((player_move_expr & (SessionMove.classification == "blunder"), 1), else_=0)
            ).label("blunders"),
            func.sum(
                case((player_move_expr & (SessionMove.classification == "mistake"), 1), else_=0)
            ).label("mistakes"),
            func.sum(
                case((player_move_expr & (SessionMove.classification == "inaccuracy"), 1), else_=0)
            ).label("inaccuracies"),
            func.avg(player_loss_expr).label("avg_cpl"),
        )
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .filter(SessionMove.session_id.in_(session_ids))
        .group_by(SessionMove.session_id)
        .all()
    )

    # Per-move FENs per session, for opening-name derivation only (counts come from
    # the GROUP BY above; accuracy comes from the cache; see
    # docs/session-accuracy-versioning.md).
    #
    # move_number and color have LEFT the select list but MUST stay in the ORDER BY:
    # deepest_opening_name walks the fens in play order, so dropping the ordering
    # would silently derive a different opening rather than fail. Ordering on
    # non-selected columns is legal in SQLite and Postgres for this non-DISTINCT
    # query.
    color_order = case((SessionMove.color == "white", 0), else_=1)
    move_rows = (
        db.query(SessionMove.session_id, SessionMove.fen_after)
        .filter(SessionMove.session_id.in_(session_ids))
        .order_by(SessionMove.move_number.asc(), color_order.asc())
        .all()
    )
    fens_by_session: dict[uuid.UUID, list[str | None]] = {}
    for row in move_rows:
        fens_by_session.setdefault(row.session_id, []).append(row.fen_after)

    deepest_by_session: dict[uuid.UUID, str | None] = {}
    if fens_by_session:
        # Only cold-load the opening registry when there are moves to classify.
        roots = get_opening_roots()
        deepest_by_session = {
            sid: deepest_opening_name(fens, roots) for sid, fens in fens_by_session.items()
        }

    # Keyed on ``sessions`` — the rows this response RETURNS — not on the grouped
    # move rows, so an ended-visible session with zero session_moves rows (absent
    # from the GROUP BY above) still gets its own cached accuracy.
    accuracy_by_session = accuracy_for_sessions(db, sessions)

    stats_by_session: dict[uuid.UUID, GameSummary] = {}
    for row in stats_rows:
        avg_cpl = round_half_up_cpl(row.avg_cpl) if row.avg_cpl is not None else None
        stats_by_session[row.session_id] = GameSummary(
            total_moves=int(row.total_moves),
            blunders=int(row.blunders or 0),
            mistakes=int(row.mistakes or 0),
            inaccuracies=int(row.inaccuracies or 0),
            average_centipawn_loss=avg_cpl,
            accuracy=accuracy_by_session.get(row.session_id),
        )

    return HistoryResponse(
        next_cursor=next_cursor,
        has_imported_games=has_imported_games,
        games=[
            HistoryGame(
                session_id=s.id,
                started_at=s.started_at,
                ended_at=s.ended_at,
                result=s.result,
                source=s.source,
                external_url=external_game_url(imports.get(s.id), s.player_color),
                engine_elo=s.engine_elo,
                opponent_name=imports[s.id].opponent_name if s.id in imports else None,
                opponent_rating=imports[s.id].opponent_rating if s.id in imports else None,
                player_color=s.player_color,
                opening_name=deepest_by_session.get(s.id),
                # The zero-move summary is built PER SESSION rather than shared: a
                # single hoisted instance cannot carry a per-session accuracy, and a
                # map wrongly scoped to the grouped move rows would go unnoticed.
                # Release A's hook stamps such a session (an eligible session with an
                # empty row set stamps a computed None), so this reads NULL today —
                # but it must READ, not hard-code None.
                summary=stats_by_session.get(
                    s.id,
                    GameSummary(
                        total_moves=0,
                        blunders=0,
                        mistakes=0,
                        inaccuracies=0,
                        average_centipawn_loss=None,
                        accuracy=accuracy_by_session.get(s.id),
                    ),
                ),
            )
            for s in sessions
        ]
    )
