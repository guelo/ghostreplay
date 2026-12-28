"""Blunder recording and listing endpoints.

Receives blunder data from frontend, replays PGN to build position graph,
and records the blunder for spaced repetition review.  Also provides a
GET endpoint to list a user's blunders with SRS priority.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO

import chess
import chess.pgn
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session, aliased

from app.centipawn_loss import centipawn_loss
from app.db import get_db
from app.fen import active_color, fen_hash, normalize_fen
from app.graph_write_lock import acquire_graph_write_lock
from app.models import Blunder, BlunderReview, GameSession, ImportedGame, Move, Position
from app.opening_cache import bump_evidence_seq
from app.opening_evidence import session_is_evidence_eligible
from app.posthog_client import capture
from app.opportunity_store import ensure_summary
from app.row_locks import for_no_key_update
from app.security import TokenPayload, get_current_user
from app.session_contracts import ensure_played_session
from app.srs_opportunity import (
    OpportunityCounters,
    ReviewCounters,
    detect_opening_family,
    ghost_eligible,
    load_opportunity_counters,
    load_review_counters,
    practice_priority_score,
    srs_priority,
)

router = APIRouter(prefix="/api/blunder", tags=["blunder"])
AUTO_RECORDING_MAX_FULL_MOVES = 10


class BlunderRequest(BaseModel):
    session_id: uuid.UUID = Field(..., description="Game session ID")
    pgn: str = Field(..., description="Full game history in PGN format")
    fen: str = Field(..., description="Position FEN before the bad move (sanity check)")
    user_move: str = Field(..., description="SAN of the bad move")
    best_move: str = Field(..., description="SAN of the engine's best move")
    eval_before: int = Field(..., description="Centipawn eval of best move")
    eval_after: int = Field(..., description="Centipawn eval after user's move")
    idempotency_key: str | None = Field(
        None,
        max_length=64,
        description="Optional decision key; retries with the same key echo the first recording.",
    )


class ManualBlunderRequest(BaseModel):
    session_id: uuid.UUID = Field(..., description="Game session ID")
    pgn: str = Field(..., description="Game history in PGN format through selected move")
    fen: str = Field(..., description="Position FEN before the selected move (sanity check)")
    user_move: str = Field(..., description="SAN of the selected move")
    best_move: str | None = Field(
        None,
        description="SAN/notation of best move at capture time (optional metadata)",
    )
    eval_before: int | None = Field(
        None,
        description="Centipawn eval of best move (optional metadata)",
    )
    eval_after: int | None = Field(
        None,
        description="Centipawn eval after selected move (optional metadata)",
    )


class BlunderResponse(BaseModel):
    blunder_id: int | None
    position_id: int
    positions_created: int
    is_new: bool


@dataclass
class ReplayData:
    positions_data: list[tuple[str, str, str]]  # (fen, hash, active_color)
    moves_data: list[tuple[str, str, str]]  # (from_hash, move_san, to_hash)
    pre_move_fen_raw: str
    pre_move_hash: str
    pre_move_color: str


def _get_session_or_404(
    db: Session,
    session_id: uuid.UUID,
) -> GameSession:
    session = db.query(GameSession).filter(GameSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Game session not found")
    return session


def _ensure_session_owned_by_user(
    session: GameSession,
    user: TokenPayload,
) -> None:
    if session.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this game")


def _full_moves_played(half_moves: int) -> int:
    """Convert ply count to full-move count (1.e4 = full move 1)."""
    return (half_moves + 1) // 2


def _replay_pgn(
    request_pgn: str,
    request_fen: str,
    *,
    max_full_moves: int | None = None,
) -> ReplayData:
    pgn_io = StringIO(request_pgn)
    game = chess.pgn.read_game(pgn_io)
    if game is None:
        raise HTTPException(status_code=422, detail="Invalid PGN format")

    board = game.board()
    positions_data: list[tuple[str, str, str]] = []
    moves_data: list[tuple[str, str, str]] = []

    start_fen = board.fen()
    positions_data.append((start_fen, fen_hash(start_fen), active_color(start_fen)))

    for move in game.mainline_moves():
        from_hash = fen_hash(board.fen())
        move_san = board.san(move)
        board.push(move)
        to_fen = board.fen()
        moves_data.append((from_hash, move_san, fen_hash(to_fen)))
        positions_data.append((to_fen, fen_hash(to_fen), active_color(to_fen)))

    if len(positions_data) < 2:
        raise HTTPException(status_code=422, detail="PGN must contain at least one move")

    if max_full_moves is not None:
        full_moves = _full_moves_played(len(moves_data))
        if full_moves > max_full_moves:
            raise HTTPException(
                status_code=422,
                detail=f"Automatic blunder recording is limited to the first {max_full_moves} full moves",
            )

    pre_move_fen_raw, pre_move_hash, pre_move_color = positions_data[-2]
    if normalize_fen(pre_move_fen_raw) != normalize_fen(request_fen):
        raise HTTPException(
            status_code=422,
            detail="Pre-move FEN mismatch: position does not match PGN",
        )

    return ReplayData(
        positions_data=positions_data,
        moves_data=moves_data,
        pre_move_fen_raw=pre_move_fen_raw,
        pre_move_hash=pre_move_hash,
        pre_move_color=pre_move_color,
    )


def _upsert_positions(
    db: Session,
    *,
    user_id: int,
    positions_data: list[tuple[str, str, str]],
) -> tuple[dict[str, int], int]:
    hash_to_position_id: dict[str, int] = {}
    positions_created = 0

    for fen_raw, hash_val, color in positions_data:
        existing = db.query(Position).filter(
            Position.user_id == user_id,
            Position.fen_hash == hash_val,
        ).first()

        if existing:
            hash_to_position_id[hash_val] = existing.id
            continue

        position = Position(
            user_id=user_id,
            fen_hash=hash_val,
            fen_raw=fen_raw,
            active_color=color,
        )
        db.add(position)
        db.flush()
        hash_to_position_id[hash_val] = position.id
        positions_created += 1

    return hash_to_position_id, positions_created


def _upsert_moves(
    db: Session,
    *,
    moves_data: list[tuple[str, str, str]],
    hash_to_position_id: dict[str, int],
) -> None:
    for from_hash, move_san, to_hash in moves_data:
        from_id = hash_to_position_id[from_hash]
        to_id = hash_to_position_id[to_hash]

        existing_move = db.query(Move).filter(
            Move.from_position_id == from_id,
            Move.move_san == move_san,
        ).first()
        if existing_move:
            continue

        db.add(
            Move(
                from_position_id=from_id,
                move_san=move_san,
                to_position_id=to_id,
            )
        )


def _upsert_blunder_target(
    db: Session,
    *,
    user_id: int,
    position_id: int,
    user_move: str,
    best_move: str,
    eval_loss: int,
    source_session_id: uuid.UUID | None = None,
    opening_fen_raw: str | None = None,
    created_at: datetime | None = None,
) -> tuple[int, bool]:
    """Add a target, unless the position already has one.

    ``created_at`` starts the first review interval; None means now.
    """
    existing_blunder = db.query(Blunder).filter(
        Blunder.user_id == user_id,
        Blunder.position_id == position_id,
    ).first()

    if existing_blunder:
        return existing_blunder.id, False

    opening_family = detect_opening_family(opening_fen_raw) if opening_fen_raw else None
    blunder = Blunder(
        user_id=user_id,
        position_id=position_id,
        bad_move_san=user_move,
        best_move_san=best_move,
        eval_loss_cp=eval_loss,
        source_session_id=source_session_id,
        opening_family=opening_family,
    )
    if created_at is not None:
        blunder.created_at = created_at
    db.add(blunder)
    db.flush()
    # The ONE insertion point, so auto and manual recording share it. Eager
    # creation here — before the caller's evidence cursor bump, inside the same
    # transaction — is what lets a later MISSING summary mean "folded evidence
    # was lost" instead of "this blunder was never folded". The existing-blunder
    # return above deliberately does not reach this line: re-running it would be
    # harmless today (insert-if-absent), but routing an existing blunder through
    # summary creation is exactly the shape that later resets live totals.
    ensure_summary(db, blunder.id)
    return blunder.id, True


def _bump_evidence_for_new_blunder(
    db: Session, blunder: Blunder, *, require_eligible_source: bool
) -> None:
    """Advance the opening-evidence counter for a NEW ghost-target row (g-jact).

    Only a digest-visible blunder bumps: a sessionless (manual) blunder is always
    a ghost target; a session-sourced one counts only when its source session is
    already evidence-eligible — a live-game blunder waits for the session's own
    eligibility transition, which folds it in with that bump (no per-move churn).

    The color follows the digest's ghost-target scoping exactly (the source
    session's ``player_color``, else ``positions.active_color``): bumping the
    wrong color's counter would leave the right color's batch falsely fresh.
    Same-transaction with the insert — the caller's commit finalizes both.
    """
    if blunder.source_session_id is not None:
        source = db.get(GameSession, blunder.source_session_id)
        if source is None:
            return
        if require_eligible_source and not session_is_evidence_eligible(source):
            return
        player_color = source.player_color
    else:
        player_color = (
            db.query(Position.active_color)
            .filter(Position.id == blunder.position_id)
            .scalar()
        )
    if player_color in ("white", "black"):
        bump_evidence_seq(db, blunder.user_id, player_color)


def _record_target(
    *,
    db: Session,
    session: GameSession,
    user: TokenPayload,
    pgn: str,
    fen: str,
    user_move: str,
    best_move: str,
    eval_before: int,
    eval_after: int,
    mark_first_blunder_recorded: bool,
    bump_new_target_unconditionally: bool = False,
    max_full_moves: int | None = None,
    idempotency_key: str | None = None,
) -> BlunderResponse:
    replay_data = _replay_pgn(pgn, fen, max_full_moves=max_full_moves)

    # Skip the very first move of the game — ghost mode can never steer
    # back to the starting position, so recording it is pointless.
    if len(replay_data.moves_data) == 1:
        return BlunderResponse(
            blunder_id=None,
            position_id=0,
            positions_created=0,
            is_new=False,
        )

    if replay_data.pre_move_color != session.player_color:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot record blunder: position is "
                f"{replay_data.pre_move_color} to move but player is {session.player_color}"
            ),
        )

    # PGN replay and all validation above are CPU-only/no-op (they write nothing),
    # so acquire the per-user graph-write lock only now — immediately before the
    # first shared Position/Move write. This is the SAME advisory lock the deferred
    # evidence worker takes, so recording (auto + manual) and the worker serialize
    # for one user instead of deadlocking on the shared unique indexes in opposite
    # orders (g-graph-lock). Held through the upserts, target insert, first-blunder
    # bookkeeping and evidence-cursor bump below until this txn's single commit; a
    # timeout here rolls back with no partial graph/cursor. No-op off Postgres. In
    # the auto path record_blunder already holds the session NKU lock (session NKU ->
    # advisory ordering); the manual path has no session lock.
    acquire_graph_write_lock(
        db,
        user_id=user.user_id,
        dialect_name=db.bind.dialect.name if db.bind else "",
    )

    hash_to_position_id, positions_created = _upsert_positions(
        db,
        user_id=user.user_id,
        positions_data=replay_data.positions_data,
    )
    _upsert_moves(
        db,
        moves_data=replay_data.moves_data,
        hash_to_position_id=hash_to_position_id,
    )

    pre_move_position_id = hash_to_position_id[replay_data.pre_move_hash]
    blunder_id, is_new = _upsert_blunder_target(
        db,
        user_id=user.user_id,
        position_id=pre_move_position_id,
        user_move=user_move,
        best_move=best_move,
        eval_loss=eval_before - eval_after,
        source_session_id=session.id,
        opening_fen_raw=replay_data.pre_move_fen_raw,
    )

    if mark_first_blunder_recorded:
        session.blunder_recorded = True
        # Idempotency bookkeeping so retries can echo the recorded id and detect
        # key conflicts. Only the auto-recording (first-blunder) path owns these.
        session.recorded_blunder_id = blunder_id
        session.blunder_idempotency_key = idempotency_key

    # Drain graph, target, and first-blunder bookkeeping before the shared
    # evidence cursor becomes this transaction's final blocking statement.
    db.flush()
    if is_new:
        blunder = db.get(Blunder, blunder_id)
        if blunder is None:  # defensive: the just-flushed row must be visible
            raise RuntimeError("new blunder disappeared before evidence bump")
        _bump_evidence_for_new_blunder(
            db,
            blunder,
            require_eligible_source=not bump_new_target_unconditionally,
        )
    db.commit()
    return BlunderResponse(
        blunder_id=blunder_id,
        position_id=pre_move_position_id,
        positions_created=positions_created,
        is_new=is_new,
    )


@router.post("", response_model=BlunderResponse, status_code=201)
def record_blunder(
    request: BlunderRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> BlunderResponse:
    """
    Record a blunder from a game session.

    Replays the PGN to build all intermediate positions and edges,
    then records the blunder at the pre-move position.

    Only the first blunder per game session is recorded. If a blunder
    has already been recorded for this session, returns 200 with the
    existing data.

    The blunder is only recorded if the position's side-to-move matches
    the player's color in the session.
    """
    # Lock the session row BEFORE checking blunder_recorded so two concurrent
    # first requests cannot both observe blunder_recorded=False and both record
    # (no-op locking on SQLite). _get_session_or_404 plus ownership check below.
    session = for_no_key_update(
        db.query(GameSession)
        .filter(GameSession.id == request.session_id)
    ).first()
    if not session:
        raise HTTPException(status_code=404, detail="Game session not found")
    _ensure_session_owned_by_user(session, user)
    ensure_played_session(session)
    # Amended drill policy (2026-06-01): pre-continue drill flows (including
    # strictness failures) record blunders/SRS evidence through regular logic.

    # Check if blunder already recorded for this session
    if session.blunder_recorded:
        if session.blunder_idempotency_key is not None:
            if request.idempotency_key == session.blunder_idempotency_key:
                # Same decision retried — echo the recorded blunder id.
                return BlunderResponse(
                    blunder_id=session.recorded_blunder_id,
                    position_id=0,
                    positions_created=0,
                    is_new=False,
                )
            raise HTTPException(
                status_code=409,
                detail={"error_code": "IDEMPOTENCY_CONFLICT"},
            )
        if session.recorded_blunder_id is not None:
            # Recorded with bookkeeping but no key (e.g. keyless retry) — the id
            # is known and unambiguous, so echo it.
            return BlunderResponse(
                blunder_id=session.recorded_blunder_id,
                position_id=0,
                positions_created=0,
                is_new=False,
            )
        # Legacy session recorded before idempotency bookkeeping existed: the
        # real blunder id is unknown, so we cannot safely echo it.
        raise HTTPException(
            status_code=409,
            detail={"error_code": "LEGACY_AMBIGUOUS"},
        )

    response = _record_target(
        db=db,
        session=session,
        user=user,
        pgn=request.pgn,
        fen=request.fen,
        user_move=request.user_move,
        best_move=request.best_move,
        eval_before=request.eval_before,
        eval_after=request.eval_after,
        mark_first_blunder_recorded=True,
        max_full_moves=AUTO_RECORDING_MAX_FULL_MOVES,
        idempotency_key=request.idempotency_key,
    )
    # Only the genuine recording path reaches here (already-recorded retries echo
    # earlier); blunder_id is None only for the skipped first-move no-op.
    if response.blunder_id is not None:
        capture(
            str(user.user_id),
            "blunder_recorded",
            {
                "eval_loss_cp": request.eval_before - request.eval_after,
                "opening_family": detect_opening_family(request.fen),
            },
        )
    return response


@router.post("/manual", response_model=BlunderResponse, status_code=201)
def record_manual_blunder(
    request: ManualBlunderRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> BlunderResponse:
    """Add a selected MoveList decision to the ghost library."""
    session = _get_session_or_404(db, request.session_id)
    _ensure_session_owned_by_user(session, user)
    ensure_played_session(session)

    best_move = request.best_move or request.user_move
    eval_before = request.eval_before if request.eval_before is not None else 0
    eval_after = request.eval_after if request.eval_after is not None else eval_before

    response = _record_target(
        db=db,
        session=session,
        user=user,
        pgn=request.pgn,
        fen=request.fen,
        user_move=request.user_move,
        best_move=best_move,
        eval_before=eval_before,
        eval_after=eval_after,
        mark_first_blunder_recorded=False,
        bump_new_target_unconditionally=True,
    )
    if response.blunder_id is not None:
        capture(str(user.user_id), "blunder_added_manual", {})
    return response


# ---------------------------------------------------------------------------
# GET /api/blunder  –  list user's blunders with SRS priority
# ---------------------------------------------------------------------------


class BlunderListItem(BaseModel):
    id: int
    fen: str
    bad_move: str
    best_move: str
    eval_loss_cp: int
    opening_family: str | None = None
    pass_streak: int
    last_reviewed_at: datetime | None
    created_at: datetime
    srs_priority: float
    srs_due: bool = False
    ghost_eligible: bool = False
    practice_priority_score: float = 0.0
    review_count: int = 0
    pass_count: int = 0
    fail_count: int = 0
    last_result: bool | None = None
    # Broad neighbourhood evidence — SRS dueness. Still the opportunity counters
    # they always were; they are no longer where p_reach comes from.
    opportunities_since_review: int = 0
    reached_since_review: int = 0
    # Targeted-session reach rate — the p_reach source (g-targeted-reach-rate).
    targeted_30d: int = 0
    targeted_reached_30d: int = 0
    p_reach: float = 0.5
    source_session_id: str | None = None
    last_session_id: str | None = None
    last_played_at: datetime | None = None


class BlunderListResponse(BaseModel):
    items: list[BlunderListItem]
    total: int
    due_total: int | None
    practice_ready_total: int | None = None
    limit: int
    offset: int
    due: bool
    practice_ready: bool = False


def _latest_review_subquery(db: Session):
    ranked = (
        db.query(
            BlunderReview.id.label("id"),
            BlunderReview.blunder_id.label("blunder_id"),
            BlunderReview.session_id.label("session_id"),
            BlunderReview.reviewed_at.label("reviewed_at"),
            sa_func.row_number()
            .over(
                partition_by=BlunderReview.blunder_id,
                order_by=(BlunderReview.reviewed_at.desc(), BlunderReview.id.desc()),
            )
            .label("rn"),
        )
        .subquery()
    )
    return db.query(ranked).filter(ranked.c.rn == 1).subquery()


def _blunder_list_query(db: Session, user_id: int):
    latest_review = _latest_review_subquery(db)
    review_session = aliased(GameSession)
    source_session = aliased(GameSession)
    last_session_id = sa_func.coalesce(
        latest_review.c.session_id,
        Blunder.source_session_id,
    ).label("last_session_id")
    last_played_at = sa_func.coalesce(
        review_session.ended_at,
        latest_review.c.reviewed_at,
        source_session.ended_at,
    ).label("last_played_at")

    query = (
        db.query(
            Blunder.id.label("id"),
            Position.fen_raw.label("fen"),
            Blunder.bad_move_san.label("bad_move"),
            Blunder.best_move_san.label("best_move"),
            Blunder.eval_loss_cp.label("eval_loss_cp"),
            # Most imported targets lie outside the opening book. Showing the family
            # stored with the import saves the page one analysis request per target.
            sa_func.coalesce(
                Blunder.opening_family, ImportedGame.target_opening_family
            ).label("opening_family"),
            Blunder.pass_streak.label("pass_streak"),
            Blunder.last_reviewed_at.label("last_reviewed_at"),
            Blunder.created_at.label("created_at"),
            Blunder.source_session_id.label("source_session_id"),
            last_session_id,
            last_played_at,
        )
        .join(Position, Blunder.position_id == Position.id)
        .outerjoin(latest_review, latest_review.c.blunder_id == Blunder.id)
        .outerjoin(review_session, review_session.id == latest_review.c.session_id)
        .outerjoin(source_session, source_session.id == Blunder.source_session_id)
        .outerjoin(ImportedGame, ImportedGame.session_id == Blunder.source_session_id)
        .filter(Blunder.user_id == user_id)
    )
    return query, last_played_at


def _build_blunder_item(
    row,
    counters: OpportunityCounters | None,
    review_counters: ReviewCounters | None,
    now: datetime,
) -> BlunderListItem:
    priority = srs_priority(
        counters=counters,
        pass_streak=row.pass_streak,
        last_reviewed_at=row.last_reviewed_at,
        created_at=row.created_at,
        now=now,
    )
    practice_score = practice_priority_score(
        counters=counters,
        eval_loss_cp=row.eval_loss_cp,
        pass_streak=row.pass_streak,
        last_reviewed_at=row.last_reviewed_at,
        created_at=row.created_at,
        now=now,
    )
    is_ghost_eligible = ghost_eligible(
        counters=counters,
        pass_streak=row.pass_streak,
        last_reviewed_at=row.last_reviewed_at,
        created_at=row.created_at,
        now=now,
    )
    return BlunderListItem(
        id=row.id,
        fen=row.fen or "",
        bad_move=row.bad_move,
        best_move=row.best_move,
        # Display-only normalization (g-no51): the DB row stays RAW; the Blunder
        # Library renders this verbatim, so a raw mate 10000 would show as -100.0
        # pawns without the cap/floor. Matches /stats and the scheduling decisions.
        eval_loss_cp=centipawn_loss(row.eval_loss_cp),
        opening_family=row.opening_family,
        pass_streak=row.pass_streak,
        last_reviewed_at=row.last_reviewed_at,
        created_at=row.created_at,
        srs_priority=round(priority, 4),
        srs_due=priority > 1.0,
        ghost_eligible=is_ghost_eligible,
        # Stored at full precision: this value is the default sort key, so
        # rounding here would collapse distinct scores into recency tiebreaks.
        # Display rounding is a client concern.
        practice_priority_score=practice_score,
        review_count=review_counters.review_count if review_counters else 0,
        pass_count=review_counters.pass_count if review_counters else 0,
        fail_count=review_counters.fail_count if review_counters else 0,
        last_result=review_counters.last_result if review_counters else None,
        opportunities_since_review=counters.opportunities_since_review if counters else 0,
        reached_since_review=counters.reached_since_review if counters else 0,
        targeted_30d=counters.targeted_30d if counters else 0,
        targeted_reached_30d=counters.targeted_reached_30d if counters else 0,
        p_reach=round(counters.p_reach, 4) if counters else 0.5,
        source_session_id=str(row.source_session_id) if row.source_session_id else None,
        last_session_id=str(row.last_session_id) if row.last_session_id else None,
        last_played_at=row.last_played_at,
    )


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _practice_sort_key(item: BlunderListItem) -> tuple:
    """Default ordering: durable practice priority, recency as tiebreaker only."""
    return (
        item.practice_priority_score,
        item.last_played_at is not None,
        item.last_played_at or _EPOCH,
        item.created_at,
        item.id,
    )


def _recency_sort_key(item: BlunderListItem) -> tuple:
    return (
        item.last_played_at is not None,
        item.last_played_at or _EPOCH,
        item.created_at,
        item.id,
    )


@router.get("", response_model=BlunderListResponse)
def list_blunders(
    due: bool = Query(
        False,
        description=(
            "SRS due filter (srs_priority > 1.0). Legacy/secondary review path: a "
            "due target deserves review but is not necessarily steerable in normal play."
        ),
    ),
    practice_ready: bool = Query(
        False,
        description=(
            "Gameplay-aligned filter: only return ghost-eligible targets, ordered by "
            "practice_priority_score. This is the primary library path."
        ),
    ),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> BlunderListResponse:
    """Return the authenticated user's blunders.

    Default and practice_ready ordering use practice_priority_score (a durable,
    position-independent approximation of Ghost selection priority). The legacy
    due filter retains SRS-due semantics and recency ordering for compatibility.
    """
    now = datetime.now(timezone.utc)

    query, _last_played = _blunder_list_query(db, user.user_id)
    rows = query.all()
    blunder_ids = [row.id for row in rows]
    opportunity_counters = load_opportunity_counters(db, blunder_ids, user_id=user.user_id, now=now)
    review_counters = load_review_counters(db, blunder_ids)

    all_items = [
        _build_blunder_item(
            row, opportunity_counters.get(row.id), review_counters.get(row.id), now
        )
        for row in rows
    ]

    total_all = len(all_items)
    due_total = sum(1 for item in all_items if item.srs_due)
    practice_ready_total = sum(1 for item in all_items if item.ghost_eligible)

    if due:
        items = [item for item in all_items if item.srs_due]
        items.sort(key=_recency_sort_key, reverse=True)
        return BlunderListResponse(
            items=items[offset : offset + limit],
            total=due_total,
            due_total=due_total,
            practice_ready_total=practice_ready_total,
            limit=limit,
            offset=offset,
            due=True,
            practice_ready=False,
        )

    if practice_ready:
        items = [item for item in all_items if item.ghost_eligible]
        items.sort(key=_practice_sort_key, reverse=True)
        return BlunderListResponse(
            items=items[offset : offset + limit],
            total=practice_ready_total,
            # due_total keeps its legacy sentinel: populated only in due mode.
            due_total=None,
            practice_ready_total=practice_ready_total,
            limit=limit,
            offset=offset,
            due=False,
            practice_ready=True,
        )

    all_items.sort(key=_practice_sort_key, reverse=True)
    return BlunderListResponse(
        items=all_items[offset : offset + limit],
        total=total_all,
        # due_total keeps its legacy sentinel: null outside due mode so existing
        # callers that read null as "not due mode" still behave correctly.
        due_total=None,
        practice_ready_total=practice_ready_total,
        limit=limit,
        offset=offset,
        due=False,
        practice_ready=False,
    )
