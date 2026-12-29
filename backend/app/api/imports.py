"""Import games that Lichess has already analysed, and remove them again.

The browser downloads the games and uploads them in chunks. Each game is written in its
own transaction, so one that fails cannot take the others of its chunk with it. A removal
takes all games of one Lichess account in a single transaction (app.import_removal).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import opening_score_scheduler
from app.accuracy import recompute_session_accuracy
from app.api.blunder import _upsert_blunder_target
from app.api.session import _upsert_session_position_graph, graph_moves_for_source
from app.db import get_db
from app.fen import fen_hash
from app.graph_write_lock import acquire_graph_write_lock
from app.import_removal import remove_imported_games
from app.lichess_import import (
    USERNAME_PATTERN,
    MappedGame,
    MappedMove,
    SkipReason,
    external_id_of,
    map_lichess_game,
)
from app.models import GameSession, ImportedGame, Position, RatingHistory, SessionMove, User
from app.opening_cache import bump_evidence_seq
from app.opening_roots import get_opening_roots
from app.opening_score_scheduler import OpeningScoreTrigger
from app.rating_chain import rate_pending_imports
from app.rating_scores import latest_rating_order
from app.row_locks import for_no_key_update
from app.security import TokenPayload, get_current_user
from app.session_contracts import LICHESS_SESSION_SOURCE, NORMAL_SESSION_MODE, utcnow
from app.srs_math import BASE_INTERVAL_HOURS
from app.srs_opportunity import detect_opening_family

router = APIRouter(prefix="/api/imports", tags=["imports"])
logger = logging.getLogger(__name__)

MAX_GAMES_PER_REQUEST = 10
# A new target is due when MORE than the base interval has passed, hence the minute.
_DUE_AT_ONCE = timedelta(hours=BASE_INTERVAL_HOURS, minutes=1)

TargetOutcome = Literal["new", "existing", "none"]


class LichessAccountImports(BaseModel):
    username: str = Field(..., description="As written in the account's latest import.")
    games: int


class LichessImportsResponse(BaseModel):
    last_username: str | None
    external_ids: list[str]
    accounts: list[LichessAccountImports] = Field(
        ..., description="The accounts with imported games, latest import first."
    )


class LichessImportRequest(BaseModel):
    username: str = Field(..., pattern=f"^{USERNAME_PATTERN}$")
    # Any, so that one bad game is skipped instead of failing its whole chunk with 422.
    games: list[Any] = Field(default_factory=list, max_length=MAX_GAMES_PER_REQUEST)
    final: bool = Field(
        False,
        description="Finish the import: rate its games and update the opening scores. Repeatable.",
    )


class ImportResult(BaseModel):
    external_id: str | None = Field(..., description="Null when the item has no valid id.")
    status: Literal["imported", "duplicate", "skipped", "failed"]
    reason: SkipReason | None = Field(None, description="Why a skipped game was skipped.")
    session_id: uuid.UUID | None = None
    target: TargetOutcome = "none"


class ImportRating(BaseModel):
    rating: int
    is_provisional: bool
    games_played: int


class LichessImportResponse(BaseModel):
    results: list[ImportResult] = Field(..., description="One per game, in request order.")
    rating: ImportRating | None = Field(
        None,
        description=(
            "The Elo after a final request. Null otherwise, without a rated game, or when "
            "the games could not be rated yet."
        ),
    )


class LichessRemovalResponse(BaseModel):
    removed_games: int
    removed_targets: int
    kept_targets: int = Field(
        ...,
        description=(
            "Targets the account's games created that stay, because another game recorded "
            "the same mistake or holds a failed review of it."
        ),
    )
    rating: ImportRating | None = Field(
        ..., description="The Elo from the remaining games; null without a rated game."
    )


@router.get("/lichess", response_model=LichessImportsResponse)
def get_lichess_imports(
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> LichessImportsResponse:
    """The Lichess games this user already imported, and the accounts they came from."""
    rows = (
        db.query(ImportedGame.external_id, ImportedGame.source_username)
        .filter(
            ImportedGame.user_id == user.user_id,
            ImportedGame.source == LICHESS_SESSION_SOURCE,
        )
        .order_by(ImportedGame.imported_at.desc(), ImportedGame.session_id)
        .all()
    )
    accounts: dict[str, LichessAccountImports] = {}
    for row in rows:
        # Lichess names do not differ by case alone. The latest spelling comes first.
        account = accounts.setdefault(
            row.source_username.lower(),
            LichessAccountImports(username=row.source_username, games=0),
        )
        account.games += 1
    return LichessImportsResponse(
        last_username=rows[0].source_username if rows else None,
        external_ids=[row.external_id for row in rows],
        accounts=list(accounts.values()),
    )


@router.post("/lichess", response_model=LichessImportResponse)
def import_lichess_games(
    request: LichessImportRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> LichessImportResponse:
    """Import a chunk of exported games, and finish the import when ``final`` is set."""
    results = []
    if request.games:
        # Just after a deployment this can wait up to a minute for the opening data.
        # Wait here, not inside a transaction that holds the user's graph lock.
        get_opening_roots()
        external_ids = [external_id_of(item) for item in request.games]
        known = _known_ids(db, user.user_id, [i for i in external_ids if i is not None])
        for item, external_id in zip(request.games, external_ids, strict=True):
            if external_id in known:
                result = ImportResult(external_id=external_id, status="duplicate")
            else:
                result = _import_game(db, user.user_id, request.username, item, external_id)
            if result.status == "imported":
                known.add(external_id)
            results.append(result)
    return LichessImportResponse(
        results=results,
        rating=_finish_import(db, user.user_id) if request.final else None,
    )


@router.delete("/lichess/{username}", response_model=LichessRemovalResponse)
def remove_lichess_games(
    username: Annotated[str, Path(pattern=f"^{USERNAME_PATTERN}$")],
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> LichessRemovalResponse:
    """Remove all games imported from one Lichess account, with what they created.

    All or nothing. Repeating it is safe: with nothing left to remove, the counts are 0.
    """
    try:
        removal = remove_imported_games(db, user_id=user.user_id, username=username)
        rating = _current_rating(db, user.user_id)
        db.commit()
    except Exception as error:
        db.rollback()
        logger.exception("Removing Lichess games failed for user %s", user.user_id)
        raise HTTPException(
            status_code=500, detail="The imported games could not be removed"
        ) from error
    _request_recompute(user.user_id, OpeningScoreTrigger.LICHESS_REMOVAL)
    return LichessRemovalResponse(
        removed_games=removal.games,
        removed_targets=removal.targets_removed,
        kept_targets=removal.targets_kept,
        rating=rating,
    )


def _known_ids(db: Session, user_id: int, external_ids: list[str]) -> set[str]:
    return {
        external_id
        for (external_id,) in db.query(ImportedGame.external_id).filter(
            ImportedGame.user_id == user_id,
            ImportedGame.source == LICHESS_SESSION_SOURCE,
            ImportedGame.external_id.in_(external_ids),
        )
    }


def _import_game(
    db: Session, user_id: int, username: str, item: Any, external_id: str | None
) -> ImportResult:
    """Import one game. A failure is rolled back and reported, never raised."""
    try:
        now = utcnow()
        game = map_lichess_game(item, username=username, now=now)
        if isinstance(game, SkipReason):
            return ImportResult(external_id=external_id, status="skipped", reason=game)
        session_id, target = _write_game(db, user_id, username, game, now)
        return ImportResult(
            external_id=external_id, status="imported", session_id=session_id, target=target
        )
    except Exception as error:
        db.rollback()
        # Another request may have imported the same game since the ids were looked up.
        # Any other constraint is a real failure.
        if isinstance(error, IntegrityError) and _known_ids(db, user_id, [external_id]):
            return ImportResult(external_id=external_id, status="duplicate")
        logger.exception("Importing Lichess game %s failed for user %s", external_id, user_id)
        return ImportResult(external_id=external_id, status="failed")


def _write_game(
    db: Session, user_id: int, username: str, game: MappedGame, now: datetime
) -> tuple[uuid.UUID, TargetOutcome]:
    """Store one game in one transaction and commit it.

    The flushes are needed: sessions here do not flush by themselves.
    """
    target = None if game.target_ply is None else game.moves[game.target_ply]
    session = GameSession(
        id=uuid.uuid4(),
        user_id=user_id,
        source=LICHESS_SESSION_SOURCE,
        session_mode=NORMAL_SESSION_MODE,
        status="ended",
        result=game.result,
        started_at=game.started_at,
        ended_at=game.ended_at,
        player_color=game.player_color,
        # An import counts toward the Elo exactly when its opponent has a rating.
        is_rated=game.opponent_rating is not None,
        blunder_recorded=False,
        pgn=game.pgn,
        # The moves and the PGN come from the same replay, so they cannot disagree.
        terminal_line_reconciled=True,
    )
    session_id = session.id
    db.add(session)
    db.flush()
    # A game that is already imported fails here, before any lock or graph work.
    db.add(ImportedGame(
        session_id=session_id,
        user_id=user_id,
        source=LICHESS_SESSION_SOURCE,
        external_id=game.external_id,
        source_username=username,
        opponent_name=game.opponent_name,
        opponent_rating=game.opponent_rating,
        player_rating=game.player_rating,
        speed=game.speed,
        termination=game.termination,
        target_opening_family=_nearest_opening_family(game),
        imported_at=now,
    ))
    db.flush()
    db.add_all(SessionMove(session_id=session_id, **asdict(move)) for move in game.moves)
    db.flush()
    recompute_session_accuracy(db, session, expected_total_moves=len(game.moves))

    acquire_graph_write_lock(
        db, user_id=user_id, dialect_name=db.bind.dialect.name if db.bind else ""
    )
    _upsert_session_position_graph(
        db,
        user_id=user_id,
        moves=graph_moves_for_source(LICHESS_SESSION_SOURCE, list(game.moves)),
    )
    outcome: TargetOutcome = "none"
    if target is not None:
        blunder_id, is_new = _add_target(db, user_id, session, target, now)
        session.blunder_recorded = True
        session.recorded_blunder_id = blunder_id
        outcome = "new" if is_new else "existing"
    db.flush()
    bump_evidence_seq(db, user_id, game.player_color)
    db.commit()
    return session_id, outcome


def _add_target(
    db: Session, user_id: int, session: GameSession, move: MappedMove, now: datetime
) -> tuple[int, bool]:
    position_id = (
        db.query(Position.id)
        .filter(Position.user_id == user_id, Position.fen_hash == fen_hash(move.fen_before))
        .scalar()
    )
    return _upsert_blunder_target(
        db,
        user_id=user_id,
        position_id=position_id,
        user_move=move.move_san,
        best_move=move.best_move_san,
        eval_loss=move.eval_delta,
        source_session_id=session.id,
        opening_fen_raw=move.fen_before,
        # The first review waits from the game, not from the import. Never further back
        # than that wait, or older played games would count as chances to practise it.
        created_at=max(session.ended_at, now - _DUE_AT_ONCE),
    )


def _nearest_opening_family(game: MappedGame) -> str | None:
    """The book family of the target's position, or of the last book position before it."""
    if game.target_ply is None:
        return None
    for move in reversed(game.moves[: game.target_ply + 1]):
        family = detect_opening_family(move.fen_before)
        if family is not None:
            return family
    return None


def _finish_import(db: Session, user_id: int) -> ImportRating | None:
    """Rate the imported games and request new opening scores. Safe to repeat.

    Rating also covers games an earlier import left unrated. If it fails they stay
    pending, and the next finished import or rated game rates them.
    """
    rating = None
    try:
        rating = _rate_imports(db, user_id)
    except Exception:
        db.rollback()
        logger.exception("Rating imported games failed for user %s", user_id)
    _request_recompute(user_id, OpeningScoreTrigger.LICHESS_IMPORT)
    return rating


def _request_recompute(user_id: int, source: OpeningScoreTrigger) -> None:
    # Which colors the games had is not stored; an unchanged one is cheap.
    for color in ("white", "black"):
        opening_score_scheduler.request_recompute(user_id, color, source=source)


def _rate_imports(db: Session, user_id: int) -> ImportRating | None:
    locked = for_no_key_update(db.query(User.id).filter(User.id == user_id)).one_or_none()
    if locked is None:
        raise RuntimeError("User record not found")
    rate_pending_imports(db, user_id)
    rating = _current_rating(db, user_id)
    db.commit()
    return rating


def _current_rating(db: Session, user_id: int) -> ImportRating | None:
    latest = (
        db.query(RatingHistory)
        .filter(RatingHistory.user_id == user_id)
        .order_by(*latest_rating_order())
        .first()
    )
    return None if latest is None else ImportRating(
        rating=latest.rating,
        is_provisional=latest.is_provisional,
        games_played=latest.games_played,
    )
