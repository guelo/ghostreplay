from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from enum import Enum
from typing import Annotated, Any

import chess
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, BeforeValidator, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.drill_progress import (
    CLEAR_PLIES_AFTER_REPLY,
    DrillHistory,
    earliest_clear_ply,
    is_player_ply,
    load_drill_history,
    replay_line_from_session,
    saved_accepted_ply,
)
from app.drill_reply_tree import (
    REPLY_TREE_VERSION,
    EmptyReason,
    PracticeGap,
    TreeGroup,
    TreeReply,
    load_reply_tree,
)
from app.drill_scheduler import (
    Anchor,
    SCHEDULER_VERSION,
    DrillPlan,
    Focus,
    FocusExhausted,
    anchor_ply,
    plan_explicit_drill,
    plan_next_drill,
    route_map_for_session,
)
from app.drill_steering import (
    MAX_DRILL_LINE_PLY,
    DrillRouteMap,
    DrillRouteMove,
    apply_uci_normalized,
    guide_sans,
    reference_opening_reply,
    replay_history_fen,
    route_move_for_uci,
    route_preserving_moves,
    safe_san_for_uci,
    validate_drill_line,
)
from app.drill_variations import (
    NO_HISTORY,
    ClearKind,
    VariationHistory,
    add_missing_clears,
    after_clear,
    classify_clear,
    load_variation_histories,
)
from app.fen import active_color, fen_hash, normalize_fen
from app.models import (
    DrillAssignment,
    DrillVariationClear,
    GameSession,
    OpponentDecision,
    decode_uci_line,
    encode_uci_line,
)
from app.opponent_retention import check_deadline, initialize_deadline
from app.opening_baseline_scheduler import (
    TerminalKind,
    enqueue_baseline_snapshot,
    terminal_baseline_observation,
)
from app.opening_boundary import (
    claim_opening_boundary_shadow_terminal,
    emit_opening_boundary_shadow_terminal,
)
from app.opening_cache import bump_evidence_seq
from app.opening_densify import routing_view
from app.opening_evidence import session_is_evidence_eligible
from app.opening_graph import get_opening_graph
from app.opening_history_worker import enqueue_history_warm
from app.opening_roots import derive_family, get_opening_roots
from app.opening_score_delta import (
    OpeningScoreDeltaItem,
    capture_baseline_watermark,
    compute_opening_score_delta,
)
from app.posthog_client import capture
from app.rating import MAX_OPPONENT_RATING, MIN_OPPONENT_RATING
from app.row_locks import for_no_key_update
from app.security import TokenPayload, get_current_user
from app.session_activity import records_session_activity
from app.session_contracts import (
    DRILL_SESSION_MODE,
    resolve_drill_threshold,
    utcnow,
)
from app.terminal_row_reconcile import (
    OUTCOME_LINE_UNACKNOWLEDGED,
    ReconcileResult,
    reconcile_terminal_move_rows,
    suppress_unacknowledged_move_line,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/drills", tags=["drills"])

# Every drill starts from the standard position, so a root reached on ply 1 is the
# player's own first move — the one arrival with nothing before it to anchor against.
START_POSITION_FEN = normalize_fen(chess.Board().fen())


class PlayerColor(str, Enum):
    WHITE = "white"
    BLACK = "black"


class DrillStrictness(str, Enum):
    LENIENT = "lenient"
    STANDARD = "standard"
    STRICT = "strict"


class DrillRouteMode(str, Enum):
    AUTO = "auto"
    PREFER_LINE = "prefer_line"


# Matches the frontend's EVAL_LOSS_CAP_CP and the backend centipawn_loss normalizer.
MAX_MISS_LOSS_CP = 1000


def _int_or_none(value: Any) -> int | None:
    """A whole, non-negative number, else None.

    These fields describe a drill that is ending. A bad value is dropped instead of
    rejected, because a 422 would leave the player unable to end it.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < 0 or value != int(min(value, 2**31)):
        return None
    return int(value)


def _miss_loss_or_none(value: Any) -> int | None:
    loss = _int_or_none(value)
    return loss if loss is not None and loss <= MAX_MISS_LOSS_CP else None


AcceptedPly = Annotated[int | None, BeforeValidator(_int_or_none)]
MissLossCp = Annotated[int | None, BeforeValidator(_miss_loss_or_none)]


class DrillScheduleKind(str, Enum):
    NEXT = "next"
    EXPLICIT = "explicit"


class DrillFocusRequest(BaseModel):
    fen: str = Field(..., min_length=1)
    # From the starting position, through the anchor, to the focus.
    line: list[str] = Field(..., min_length=1, max_length=MAX_DRILL_LINE_PLY)


class DrillReplyRequest(BaseModel):
    parent_fen: str = Field(..., min_length=1)
    uci: str = Field(..., min_length=4, max_length=5)
    # From the starting position, through the anchor and any focus, to parent_fen.
    line: list[str] = Field(..., max_length=MAX_DRILL_LINE_PLY)


class DrillScheduleRequest(BaseModel):
    """Ask the server to assign the opponent reply to practise under this opening."""

    kind: DrillScheduleKind
    focus: DrillFocusRequest | None = None
    # The reply to drill. Required for an explicit pick, and only valid for one.
    reply: DrillReplyRequest | None = None


class DrillStartRequest(BaseModel):
    # With a schedule, opening_key, line and route_mode describe the ANCHOR: the opening
    # the player chose. Without one they are also what is drilled.
    # Registered root or ad-hoc target FEN. prefer_line always validates and
    # persists the supplied route; auto keeps graph-first/strict off-book routing.
    opening_key: str = Field(..., min_length=1)
    player_color: PlayerColor
    engine_elo: int = Field(..., ge=MIN_OPPONENT_RATING, le=MAX_OPPONENT_RATING)
    strictness: DrillStrictness
    strictness_cp: int | None = Field(None, ge=0, le=50)
    line: list[str] | None = None
    route_mode: DrillRouteMode = DrillRouteMode.AUTO
    # "Retry this line": replay the opponent moves of this earlier drill, which must be
    # the same player's, with the same colour and target.
    # A scheduled drill is matched by its anchor, and keeps its assignment.
    retry_of_session_id: uuid.UUID | None = None
    # Not valid for a retry.
    schedule: DrillScheduleRequest | None = None


class DrillFailRequest(BaseModel):
    terminal_reason: str
    line_revision: int | None = Field(None, ge=0)
    discard_move_evidence: bool = False
    # The last player ply graded pass, and the loss the grader measured on the failed
    # one. Both optional, and stored as NULL when they cannot be true.
    accepted_ply: AcceptedPly = None
    drill_miss_loss_cp: MissLossCp = None


class DrillTerminalLineRequest(BaseModel):
    line_revision: int | None = Field(None, ge=0)
    discard_move_evidence: bool = False
    accepted_ply: AcceptedPly = None


class DrillClearReply(BaseModel):
    parent_fen: str
    uci: str


def _reply_or_none(value: Any) -> DrillClearReply | None:
    """A malformed reply costs the variation record, never the finish."""
    try:
        return DrillClearReply.model_validate(value)
    except ValidationError:
        return None


class DrillClearRequest(BaseModel):
    # The player ply that was just graded pass.
    cleared_ply: int = Field(..., ge=1, le=10_000)
    # The opponent move CLEAR_PLIES_AFTER_REPLY plies earlier. Names the variation that
    # was cleared; omitted or not a book reply, the finish is still saved.
    reply: Annotated[DrillClearReply | None, BeforeValidator(_reply_or_none)] = None


class DrillVariationProgress(BaseModel):
    """A position's accomplishment and its independent retry flag."""

    # Capped at a clear.
    best_run: int
    clear_count: int
    missed_last_time: bool


class DrillClearOutcome(BaseModel):
    """What one clear meant, judged against the drills that started before this one."""

    position_fen: str
    # False when an earlier request had already saved it. Never celebrate those.
    is_new: bool
    kind: ClearKind
    # Since the previous clear. NULL for a first clear, or when a time is unknown.
    elapsed_seconds: int | None
    progress: DrillVariationProgress


class DrillClearResponse(BaseModel):
    session_id: uuid.UUID
    drill_cleared_at: datetime
    # The drill's own target. NULL on the later moves of a drill already cleared.
    finish: DrillClearOutcome | None
    # The book reply three player moves back; NULL when it was not one.
    variation: DrillClearOutcome | None


class DrillProgressResponse(BaseModel):
    session_id: uuid.UUID
    # Every position with history in the player's earlier drills of this colour, the
    # drill target included. A position that is absent is new.
    variations: dict[str, DrillVariationProgress]


class DrillRouteCheckRequest(BaseModel):
    current_fen: str = Field(..., min_length=1)
    previous_fen: str | None = Field(None, min_length=1)
    played_uci: str | None = Field(None, min_length=4, max_length=5)
    # Plies played to reach current_fen. Required on every check; at the root it is a
    # boundary claim, while away from the root it is ordinary route metadata.
    current_ply: int = Field(..., ge=0)
    # The opponent_decisions row whose served move the client just applied. Required to
    # confirm a root the OPPONENT moved into, rejected on one the player moved into —
    # which of the two applies is derived from the target, never from this field.
    decision_id: uuid.UUID | None = None


class DrillRouteSuggestion(BaseModel):
    uci: str
    san: str
    resulting_fen: str
    plies_to_target: int


class DrillRouteFailure(BaseModel):
    played_move_uci: str | None = None
    played_move_san: str | None = None
    correction_fen: str
    reason: str | None = None


class DrillRouteCheckResponse(BaseModel):
    status: str
    current_fen: str
    target_fen: str
    suggestions: list[DrillRouteSuggestion]
    failure: DrillRouteFailure | None = None
    # The session's committed evidence boundary, echoed so a client can tell a
    # confirmed root from one that only transitioned. NULL on every pre-root response,
    # and on a root whose boundary could not be proven.
    drill_root_reached_ply: int | None = None
    # Scheduled drills only, on an on-route response: the moves still needed from
    # current_fen, both sides, ending with the assigned reply, or at the opening itself when
    # there was none to assign.
    guide_sans: list[str] | None = None


class DrillOpening(BaseModel):
    opening_key: str
    opening_name: str
    opening_family: str
    eco: str | None
    depth: int


class DrillAssignedAnchor(DrillOpening):
    line: list[str] | None
    route_mode: DrillRouteMode


class DrillAssignedFocus(BaseModel):
    fen: str
    line: list[str]


class DrillAssignedTarget(BaseModel):
    position_fen: str
    parent_fen: str
    uci: str
    san: str
    # The deepest named opening on the route. The position itself may have no name.
    name: str


class DrillAssignmentInfo(BaseModel):
    """What a scheduled drill practises, and the opening it was chosen under."""

    kind: str
    draw: str | None
    fallback_reason: str | None
    candidate_count: int | None
    scheduler_version: int
    anchor: DrillAssignedAnchor
    focus: DrillAssignedFocus | None
    # NULL when there was nothing to assign, and the anchor or focus itself is drilled.
    target: DrillAssignedTarget | None
    # The complete drilled line from the starting position, and the ply at which it
    # passes the anchor. Both NULL when the anchor is drilled without a line.
    route: list[str] | None
    anchor_ply: int | None
    # Every move of the route, from the starting position.
    guide_sans: list[str]


class DrillSessionContract(BaseModel):
    session_id: uuid.UUID
    mode: str
    drill_state: str
    route_mode: DrillRouteMode
    opening_key: str
    opening_name: str
    opening_family: str
    eco: str | None
    depth: int
    player_color: str
    engine_elo: int
    strictness: str
    strictness_cp: int | None = None
    is_rated: bool
    rated_start_ply: int | None
    normal_started_at: datetime | None
    converted_at: datetime | None
    move_line_revision: int
    terminal_reason: str | None = None
    # Played-opening score deltas (before -> after) vs the drill baseline, set
    # only by the terminal drill endpoints that make the drill count as evidence
    # (natural-end, accuracy fail, leaving a live drill). None otherwise.
    opening_score_changes: list[OpeningScoreDeltaItem] | None = None
    # Set only by /start. best_run is the longest run in the player's earlier drills of
    # this target and colour at the same or a tighter limit (NULL when there are none);
    # previously_cleared covers every limit.
    best_run: int | None = None
    previously_cleared: bool = False
    # NULL for an unscheduled drill. Set by /start and by reading the drill.
    assignment: DrillAssignmentInfo | None = None
    # The reply-tree response this server offers. Missing from servers without one.
    reply_tree_version: int = REPLY_TREE_VERSION


class DrillTreeReply(BaseModel):
    """One way to one opponent reply. The same position can appear in several rows."""

    id: str
    # Numbered, such as "7.f4".
    san: str
    position_fen: str
    progress: DrillVariationProgress
    # /start's schedule.reply, ready to send. Only /start checks the whole route.
    pick: DrillReplyRequest
    # Both sides' numbered moves from the opening through this reply.
    preview: str
    # The drill's focus lies on the way to this pick. False when there is no focus, and for
    # the reply that leads to the focus itself.
    within_focus: bool
    child_group_ids: list[str]
    # More groups exist below this reply than the response had room for.
    children_truncated: bool
    # /start's schedule.focus for practising below this reply. NULL when nothing there can
    # be drilled, and focus_unavailable_reason then says why.
    focus_option: DrillFocusRequest | None
    focus_unavailable_reason: PracticeGap | None


class DrillTreeGroup(BaseModel):
    """One decision by the opponent. Never holds part of its replies."""

    id: str
    parent_reply_id: str | None
    decision_fen: str
    # The player's numbered move that led here. NULL at the opening itself.
    player_move: str | None
    # Replies in this group with a clear, whatever happened later or deeper.
    cleared: int
    total: int
    replies: list[DrillTreeReply]


class DrillReplyTree(BaseModel):
    version: int = REPLY_TREE_VERSION
    session_id: uuid.UUID
    player_color: str
    anchor: DrillAssignedAnchor
    focus: DrillAssignedFocus | None
    # The groups at the opening first, then level by level.
    groups: list[DrillTreeGroup]
    # The groups this drill went through, in order, up to its last accepted move.
    played_group_ids: list[str]
    # Something was left out. root_truncated says it includes groups at the opening itself;
    # everything else is marked on the reply above it.
    truncated: bool
    root_truncated: bool
    # Why there are no groups. NULL when there are some.
    empty_reason: EmptyReason | None


def _get_drill_or_404(db: Session, session_id: uuid.UUID) -> GameSession:
    session = db.query(GameSession).filter(GameSession.id == session_id).first()
    if session is None:
        raise HTTPException(status_code=404, detail="Drill session not found")
    return session


def _get_drill_for_update(db: Session, session_id: uuid.UUID) -> GameSession:
    session = for_no_key_update(
        db.query(GameSession).filter(GameSession.id == session_id)
    ).first()
    if session is None:
        raise HTTPException(status_code=404, detail="Drill session not found")
    return session


def _ensure_owner(session: GameSession, user: TokenPayload) -> None:
    if session.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this drill")


def _suggestion(move: DrillRouteMove) -> DrillRouteSuggestion:
    return DrillRouteSuggestion(
        uci=move.uci,
        san=move.san,
        resulting_fen=move.resulting_fen,
        plies_to_target=move.plies_to_target,
    )


def _root_reached_response(
    current_fen: str, route_map: DrillRouteMap, root_ply: int | None
) -> DrillRouteCheckResponse:
    return DrillRouteCheckResponse(
        status="root_reached",
        current_fen=current_fen,
        target_fen=route_map.target_fen,
        suggestions=[],
        drill_root_reached_ply=root_ply,
    )


def _refreshed_route_guard(
    session: GameSession,
    current_fen: str,
    route_map: DrillRouteMap,
    *,
    boundary_pending: bool = False,
) -> DrillRouteCheckResponse | None:
    """Re-derive a route-check mutating branch from refreshed, locked state.

    Called only after ``_get_drill_for_update`` re-reads the session under the NKU
    lock, so ``session`` reflects any transition a concurrent request committed
    since the unlocked entry snapshot. The FEN geometry the caller already computed
    is immutable, so re-deriving the branch is purely a re-check of drill state:

    * still active pre-root -> ``None``; the caller performs its intended write;
    * already root-reached -> the root-reached response, sent WITHOUT writing;
    * failed/abandoned/converted/non-active -> the existing entry 400.

    ``boundary_pending`` narrows the root-reached case by exactly one situation: a
    VALIDATED boundary claim for a row that carries no boundary yet must proceed to
    stamp it. Serving a route move is no longer a transition and the observed-root
    fallback in /api/game/next-opponent-move stamps state and boundary together, so
    the remaining producers of state-without-boundary are soft-declined
    confirmations (a well-formed but unprovable claim transitions without stamping;
    a later provable claim may still stamp) and rows written before this endpoint
    existed.
    """
    if session.status != "active":
        raise HTTPException(status_code=400, detail="Drill session is not active")
    if session.drill_state in {"failed", "abandoned", "converted"}:
        raise HTTPException(
            status_code=400,
            detail="Drill route cannot be checked from its current state",
        )
    if session.drill_state == "root_reached":
        if boundary_pending and session.drill_root_reached_ply is None:
            return None
        return _root_reached_response(
            current_fen, route_map, session.drill_root_reached_ply
        )
    return None


def _confirmed_root_ply(
    db: Session,
    session: GameSession,
    request: DrillRouteCheckRequest,
    route_map: DrillRouteMap,
    current_fen: str,
    previous_fen: str | None,
) -> int | None:
    """Prove the ply at which this drill reached its opening root, or refuse to.

    Returns the PROVEN ply, or ``None`` when the claim is well formed but unprovable —
    the caller then transitions drill state without stamping a boundary. Raises 422 when
    the claim CONTRADICTS server-side evidence.

    Which proof is owed is derived, never inferred from the request. A FEN's active
    colour fixes who moved into it, so the route target alone decides whether the root
    is reached by the player or by the opponent; a client cannot select the weaker path
    by omitting ``decision_id``.
    """
    current_ply = request.current_ply
    if current_ply < 1:
        raise HTTPException(
            status_code=422, detail="current_ply does not match the drill's move order"
        )
    # The target's own side-to-move fixes the parity of ANY ply that reaches it: white
    # to move means an even number of plies has been played. That is a property of the
    # position, so it holds whichever side moved in, and it is checked without trusting
    # a single recorded number.
    if current_ply % 2 != (0 if active_color(route_map.target_fen) == "white" else 1):
        raise HTTPException(
            status_code=422, detail="current_ply does not match the drill's move order"
        )
    root_mover = "black" if active_color(route_map.target_fen) == "white" else "white"
    if root_mover == session.player_color:
        return _confirmed_player_root_ply(
            db, session, request, current_fen, previous_fen, current_ply
        )
    return _confirmed_opponent_root_ply(db, session, request, current_fen, current_ply)


def _decision_ply_is_proven(decision: OpponentDecision) -> bool:
    """Is this decision's ``ply_before`` backed by its own recorded history?

    ``ply_before`` is ``len(request.moves)`` at serve time. The serve path replays that
    history and requires it to reproduce the request FEN before recording — but only in
    the pre-root drill branch, and only for rows written since g-root-confirm-api.
    Re-proving it here closes both gaps, using only columns the row already carries:
    replay the stored history, require it to hash to the stored request FEN, and require
    its length to be the recorded ply.

    The gap that is NOT merely legacy: once a drill is root-reached the endpoint serves
    from the ghost/engine path, which validates no history, and the ghost can steer back
    through the route target by repetition. Such a decision has ``resulting_fen`` equal
    to the target, so it reaches this validator — with a ply nothing checked. Re-proving
    is what stops it from stamping a boundary far below the real root.

    A row that fails is not a client contradiction — it is a record whose ply is not
    evidence — so callers decline to stamp rather than rejecting the confirmation.
    """
    try:
        history = json.loads(decision.uci_history)
    except (TypeError, ValueError):
        return False
    if not isinstance(history, list) or len(history) != decision.ply_before:
        return False
    replayed = replay_history_fen(history)
    return replayed is not None and fen_hash(replayed) == decision.request_fen_hash


def _confirmed_opponent_root_ply(
    db: Session,
    session: GameSession,
    request: DrillRouteCheckRequest,
    current_fen: str,
    current_ply: int,
) -> int | None:
    """The opponent moved into the root, so the server itself served that move.

    Nothing here is client-asserted: ``ply_before`` and ``resulting_fen`` are both read
    off the recorded decision, so the client's numbers are only ever compared against
    them — and ``ply_before`` is itself only evidence once its own history replays
    (``_decision_ply_is_proven``).
    """
    if request.decision_id is None:
        raise HTTPException(
            status_code=422,
            detail="decision_id is required to confirm an opponent-reached drill root",
        )
    decision = db.execute(
        select(OpponentDecision).where(
            OpponentDecision.decision_id == request.decision_id,
            OpponentDecision.session_id == session.id,
        )
    ).scalar_one_or_none()
    if decision is None:
        # Same answer for unknown and foreign: the id is an unguessable uuid4, and a
        # distinguishing response would confirm existence across sessions.
        raise HTTPException(
            status_code=422, detail="Unknown opponent decision for this drill session"
        )
    # Geometry decides, NOT the recorded ``reaches_drill_root`` flag: that column is
    # extracted from the response's status string, which the cutover renames to
    # root_pending. The caller already proved current_fen IS the route target, so a
    # decision whose resulting_fen is current_fen reaches the root by construction.
    # A stale id from a reverted branch fails here rather than stamping.
    if decision.resulting_fen != current_fen:
        raise HTTPException(
            status_code=422, detail="The confirmed decision does not reach the drill root"
        )
    if not _decision_ply_is_proven(decision):
        # The decision exists and reaches the root, but its recorded ply is not backed
        # by a history that reproduces the position it was served from — a row from
        # before the serve-time replay existed. Transition without a boundary rather
        # than writing a ply nothing proves.
        logger.warning(
            "drill root confirmation left unstamped: decision %s has an unproven "
            "ply_before session_id=%s",
            decision.decision_id,
            session.id,
        )
        return None
    if current_ply != decision.ply_before + 1:
        raise HTTPException(
            status_code=422, detail="current_ply does not match the served decision"
        )
    return current_ply


def _confirmed_player_root_ply(
    db: Session,
    session: GameSession,
    request: DrillRouteCheckRequest,
    current_fen: str,
    previous_fen: str | None,
    current_ply: int,
) -> int | None:
    """The player moved into the root, so no decision records the arrival itself.

    ``session_moves`` uploads are asynchronous, so at confirmation time the server holds
    no record of the player's move. Every remaining proof is therefore required: the
    played move is replayed to check it produces the observed position (the caller has
    already checked the ply's parity against the target), and the ply itself is ANCHORED
    to the decision log — the position the player moved FROM is the resulting position
    of the opponent decision this server served two plies earlier, and that decision's
    own ply must be proven in turn.

    The anchor is what keeps ``current_ply`` from being a bare client assertion, and the
    asymmetry matters: a too-low boundary readmits the scripted pre-root plies this whole
    boundary exists to exclude, while a too-high one only discards the claimant's own
    evidence.
    """
    if request.decision_id is not None:
        raise HTTPException(
            status_code=422,
            detail="decision_id is not valid for a player-reached drill root",
        )
    if previous_fen is None or request.played_uci is None:
        raise HTTPException(
            status_code=422,
            detail="previous_fen and played_uci are required to confirm the drill root",
        )
    try:
        played_fen = apply_uci_normalized(previous_fen, request.played_uci)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="played_uci is not legal in previous_fen"
        ) from exc
    if played_fen != current_fen:
        raise HTTPException(
            status_code=422, detail="played_uci does not produce the confirmed position"
        )

    if current_ply == 1:
        # The player moved first: nothing precedes it, so the start position IS the
        # anchor and the ply is fully proven.
        if previous_fen != START_POSITION_FEN:
            raise HTTPException(
                status_code=422,
                detail="A ply-1 drill root must be reached from the start position",
            )
        return 1

    # Any decision matching BOTH the position moved from and the ply two before proves
    # this arrival. Several rows can match — a transposition reaches the same position
    # at the same ply by a different history — and each carries its own proof, so the
    # anchor holds if ANY of them is itself proven.
    candidates = (
        db.execute(
            select(OpponentDecision).where(
                OpponentDecision.session_id == session.id,
                OpponentDecision.ply_before == current_ply - 2,
                OpponentDecision.resulting_fen == previous_fen,
            )
        )
        .scalars()
        .all()
    )
    if not any(_decision_ply_is_proven(decision) for decision in candidates):
        # Well formed but unprovable — a drill in flight across the deploy, or history
        # predating the decision log. NOT a contradiction, so it must not fail the
        # confirmation: a NULL boundary already means "contributes no reach evidence",
        # while rejecting would strand a live drill for a claim we merely cannot check.
        logger.warning(
            "drill root confirmation left unstamped: no decision anchors ply %d "
            "session_id=%s",
            current_ply,
            session.id,
        )
        return None
    return current_ply


def _opening_metadata(opening_key: str, line: list[str] | None) -> DrillOpening:
    root = get_opening_roots().get_root(opening_key)
    if root is not None:
        return DrillOpening(
            opening_key=root.opening_key,
            opening_name=root.opening_name,
            opening_family=root.opening_family,
            eco=root.eco,
            depth=root.depth,
        )
    # Not a registered opening: every such drill carries its played line, so the
    # metadata is synthesized to match the card — deepest named book node along the line
    # (the same inheritance /openings uses), depth = line length. No graph-node-only
    # fallback: a line is what makes the inherited name resolvable.
    if not line:
        raise HTTPException(status_code=404, detail="Unknown opening root")
    graph = get_opening_graph()
    board = chess.Board()
    name: str | None = None
    eco: str | None = None
    node = graph.get_node(normalize_fen(board.fen()))
    if node is not None and node.name is not None:
        name, eco = node.name, node.eco
    for uci in line:
        board.push(chess.Move.from_uci(uci))
        node = graph.get_node(normalize_fen(board.fen()))
        if node is not None and node.name is not None:
            name, eco = node.name, node.eco
    # Set the fallback name BEFORE deriving family so derive_family is never
    # called on None.
    opening_name = name or "Custom line"
    return DrillOpening(
        opening_key=opening_key,  # already-normalized target FEN
        opening_name=opening_name,
        opening_family=derive_family(opening_name),
        eco=eco,
        depth=len(line),
    )


def _anchor_info(anchor: Anchor, route: list[str] | None) -> DrillAssignedAnchor:
    """``route`` passes the anchor. It names one with no line that is no longer registered."""
    line = anchor.line or (route and route[: anchor_ply(route, anchor.fen)])
    return DrillAssignedAnchor(
        **_opening_metadata(anchor.fen, line).model_dump(),
        line=anchor.line,
        route_mode=anchor.route_mode,
    )


def _assigned_anchor(assignment: DrillAssignment) -> Anchor:
    return Anchor(
        assignment.anchor_fen,
        decode_uci_line(assignment.anchor_line),
        assignment.anchor_route_mode,
    )


def _assigned_focus(assignment: DrillAssignment | None) -> Focus | None:
    if assignment is None or assignment.focus_fen is None:
        return None
    return Focus(assignment.focus_fen, decode_uci_line(assignment.focus_line) or [])


def _focus_info(focus: Focus | None) -> DrillAssignedFocus | None:
    return DrillAssignedFocus(fen=focus.fen, line=focus.line) if focus is not None else None


def _assignment_info(
    session: GameSession, assignment: DrillAssignment, target: DrillOpening
) -> DrillAssignmentInfo:
    routing = routing_view(get_opening_graph())
    route = decode_uci_line(session.drill_line)
    anchor = _assigned_anchor(assignment)
    try:
        route_map = route_map_for_session(routing, session, assignment)
        guide = guide_sans(routing, route_map, START_POSITION_FEN)
    except ValueError:
        # The opening book changed since the drill started. The label is all it costs.
        guide = []
    return DrillAssignmentInfo(
        kind=assignment.kind,
        draw=assignment.draw,
        fallback_reason=assignment.fallback_reason,
        candidate_count=assignment.candidate_count,
        scheduler_version=assignment.scheduler_version,
        anchor=_anchor_info(anchor, route),
        focus=_focus_info(_assigned_focus(assignment)),
        target=(
            DrillAssignedTarget(
                position_fen=assignment.position_fen,
                parent_fen=assignment.parent_fen,
                uci=assignment.reply_uci,
                san=safe_san_for_uci(assignment.parent_fen, assignment.reply_uci)
                or assignment.reply_uci,
                name=target.opening_name,
            )
            if assignment.position_fen is not None
            else None
        ),
        route=route,
        anchor_ply=anchor_ply(route, assignment.anchor_fen) if route is not None else None,
        guide_sans=guide,
    )


def _contract(
    session: GameSession,
    opening_score_changes: list[OpeningScoreDeltaItem] | None = None,
    history: DrillHistory | None = None,
    assignment: DrillAssignment | None = None,
) -> DrillSessionContract:
    if session.session_mode != DRILL_SESSION_MODE or not session.drill_opening_key:
        raise HTTPException(status_code=400, detail="Session is not a drill")

    opening = _opening_metadata(
        session.drill_opening_key, decode_uci_line(session.drill_line)
    )
    return DrillSessionContract(
        session_id=session.id,
        mode=session.session_mode,
        drill_state=session.drill_state or "active",
        route_mode=session.drill_route_mode,
        **opening.model_dump(),
        player_color=session.player_color,
        engine_elo=session.engine_elo,
        strictness=session.drill_strictness or "standard",
        strictness_cp=session.drill_strictness_cp,
        is_rated=session.is_rated,
        rated_start_ply=session.rated_start_ply,
        normal_started_at=session.normal_started_at,
        converted_at=session.converted_at,
        move_line_revision=session.move_line_revision,
        terminal_reason=session.drill_terminal_reason,
        opening_score_changes=opening_score_changes,
        best_run=history.best_run if history is not None else None,
        previously_cleared=history.previously_cleared if history is not None else False,
        assignment=(
            _assignment_info(session, assignment, opening)
            if assignment is not None
            else None
        ),
    )


def _retry_source(
    db: Session, user: TokenPayload, request: DrillStartRequest, opening_key: str
) -> tuple[GameSession, DrillAssignment | None]:
    """The drill being retried. A scheduled one is named by its anchor, not its target."""
    source = db.get(GameSession, request.retry_of_session_id)
    assignment = db.get(DrillAssignment, request.retry_of_session_id)
    if (
        source is None
        or source.user_id != user.user_id
        or source.session_mode != DRILL_SESSION_MODE
        or source.player_color != request.player_color.value
        or (assignment.anchor_fen if assignment is not None else source.drill_opening_key)
        != opening_key
    ):
        # One answer for unknown, foreign and different: a distinguishing one would
        # confirm that another player's session exists.
        raise HTTPException(
            status_code=422, detail="Retry does not match an earlier drill of this opening"
        )
    return source, assignment


def _retried_assignment(
    source: DrillAssignment, session: GameSession
) -> DrillAssignment:
    """The same anchor, focus and edge, or the same reason there is no edge.

    The session keeps the same route.
    """
    return DrillAssignment(
        session_id=session.id,
        user_id=session.user_id,
        player_color=session.player_color,
        kind="retry",
        fallback_reason=source.fallback_reason,
        anchor_fen=source.anchor_fen,
        anchor_line=source.anchor_line,
        anchor_route_mode=source.anchor_route_mode,
        focus_fen=source.focus_fen,
        focus_line=source.focus_line,
        parent_fen=source.parent_fen,
        reply_uci=source.reply_uci,
        position_fen=source.position_fen,
        scheduler_version=SCHEDULER_VERSION,
        created_at=session.started_at,
    )


def _plan_schedule(
    db: Session,
    user: TokenPayload,
    request: DrillStartRequest,
    schedule: DrillScheduleRequest,
    anchor: Anchor,
) -> DrillPlan:
    if (schedule.kind == DrillScheduleKind.EXPLICIT) != (schedule.reply is not None):
        raise HTTPException(
            status_code=422,
            detail="reply is required for an explicit pick, and only for one",
        )
    routing = routing_view(get_opening_graph())
    player_color = request.player_color.value
    try:
        focus = (
            Focus(normalize_fen(schedule.focus.fen), list(schedule.focus.line))
            if schedule.focus is not None
            else None
        )
        if schedule.reply is not None:
            return plan_explicit_drill(
                routing,
                player_color=player_color,
                anchor=anchor,
                focus=focus,
                parent_fen=normalize_fen(schedule.reply.parent_fen),
                reply_uci=schedule.reply.uci,
                line=list(schedule.reply.line),
            )
        return plan_next_drill(
            db,
            routing,
            user_id=user.user_id,
            player_color=player_color,
            anchor=anchor,
            focus=focus,
        )
    except FocusExhausted as exc:
        # Never switch lines silently: the player decides whether to widen the practice.
        raise HTTPException(
            status_code=422,
            detail={"error_code": "DRILL_FOCUS_EXHAUSTED", "message": str(exc)},
        ) from exc
    except (IndexError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/start", response_model=DrillSessionContract, status_code=201)
@records_session_activity
def start_drill(
    request: DrillStartRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillSessionContract:
    root = get_opening_roots().get_root(request.opening_key)
    if root is not None and request.route_mode == DrillRouteMode.AUTO:
        # Registered auto drills retain graph-first routing and ignore incidental lines.
        drill_opening_key = root.opening_key
        drill_line: str | None = None
    else:
        if not request.line and request.route_mode == DrillRouteMode.AUTO:
            raise HTTPException(status_code=404, detail="Unknown opening root")
        try:
            validated = validate_drill_line(request.line, request.opening_key)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        drill_opening_key = validated.target_fen
        drill_line = encode_uci_line(request.line)

    drill_route_mode = request.route_mode.value
    drill_replay_line: str | None = None
    retried: DrillAssignment | None = None
    plan: DrillPlan | None = None
    if request.retry_of_session_id is not None:
        if request.schedule is not None:
            raise HTTPException(status_code=422, detail="A retry keeps its own schedule")
        source, retried = _retry_source(db, user, request, drill_opening_key)
        drill_replay_line = replay_line_from_session(db, source)
        if retried is not None:
            drill_opening_key = source.drill_opening_key
            drill_line = source.drill_line
            drill_route_mode = source.drill_route_mode
    elif request.schedule is not None:
        plan = _plan_schedule(
            db,
            user,
            request,
            request.schedule,
            Anchor(drill_opening_key, decode_uci_line(drill_line), drill_route_mode),
        )
        drill_opening_key = plan.target_fen
        drill_line = encode_uci_line(plan.line)
        drill_route_mode = plan.route_mode
    baseline_watermark = capture_baseline_watermark(
        db, user.user_id, request.player_color.value
    )
    watermark_values = baseline_watermark or (None, None, None)
    session = GameSession(
        id=uuid.uuid4(),
        user_id=user.user_id,
        started_at=utcnow(),
        status="active",
        engine_elo=request.engine_elo,
        blunder_recorded=False,
        is_rated=False,
        player_color=request.player_color.value,
        session_mode=DRILL_SESSION_MODE,
        drill_state="active",
        drill_opening_key=drill_opening_key,
        drill_line=drill_line,
        drill_route_mode=drill_route_mode,
        drill_strictness=request.strictness.value,
        drill_strictness_cp=request.strictness_cp,
        drill_replay_line=drill_replay_line,
        opening_score_baseline=None,
        baseline_watermark_seq=watermark_values[0],
        baseline_watermark_epoch=watermark_values[1],
        baseline_watermark_fingerprint=watermark_values[2],
    )
    # Read before this drill exists, so it can only describe earlier ones.
    history = load_drill_history(
        db,
        user_id=user.user_id,
        player_color=request.player_color.value,
        opening_key=drill_opening_key,
        limit_cp=resolve_drill_threshold(session),
    )
    db.add(session)
    initialize_deadline(db, session)
    assignment: DrillAssignment | None = None
    if plan is not None:
        assignment = plan.assignment(session)
    elif retried is not None:
        assignment = _retried_assignment(retried, session)
    if assignment is not None:
        # The session row first: the models declare no relationship to order them by.
        db.flush()
        db.add(assignment)
    db.commit()
    db.refresh(session)
    # Capture the opening-score baseline OFF the request thread (g-mxeo) — mirrors
    # the game-start path. The worker fills it only when a batch is proven to
    # represent the durable start watermark; otherwise it stays NULL. Best-effort.
    enqueue_baseline_snapshot(session.id, user.user_id, request.player_color.value)
    # Load this colour's opening history now, if this process has not yet, so the score
    # at the end does not wait for it (g-6qwoj). Best-effort, off the request thread.
    enqueue_history_warm(user.user_id, request.player_color.value)
    contract = _contract(session, history=history, assignment=assignment)
    # The opening the player chose, never the reply position it was scheduled to drill.
    opening = contract.assignment.anchor if contract.assignment is not None else contract
    capture(
        str(user.user_id),
        "drill_started",
        {
            "opening_key": opening.opening_key,
            "family": opening.opening_family,
            "eco": opening.eco,
            "player_color": contract.player_color,
            "engine_elo": contract.engine_elo,
            "strictness": contract.strictness,
            # All None for an unscheduled drill.
            "schedule_kind": assignment.kind if assignment is not None else None,
            "draw": assignment.draw if assignment is not None else None,
            "fallback_reason": (
                assignment.fallback_reason if assignment is not None else None
            ),
            "candidate_count": (
                assignment.candidate_count if assignment is not None else None
            ),
            "scheduler_version": (
                assignment.scheduler_version if assignment is not None else None
            ),
            # Older events have no such property, which is not the same as False. The focus
            # itself is never sent.
            "has_focus": assignment is not None and assignment.focus_fen is not None,
        },
    )
    return contract


@router.get("/{session_id}", response_model=DrillSessionContract)
def get_drill(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillSessionContract:
    session = _get_drill_or_404(db, session_id)
    _ensure_owner(session, user)
    return _contract(session, assignment=db.get(DrillAssignment, session_id))


def _progress(history: VariationHistory) -> DrillVariationProgress:
    return DrillVariationProgress(
        best_run=history.best_run,
        clear_count=history.clear_count,
        missed_last_time=history.missed_last_time,
    )


@router.get("/{session_id}/progress", response_model=DrillProgressResponse)
def get_drill_progress(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillProgressResponse:
    """The player's history before this drill. Read once per drill, never per move."""
    session = _get_drill_or_404(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    histories = load_variation_histories(
        db,
        routing_view(get_opening_graph()),
        user_id=session.user_id,
        player_color=session.player_color,
        before=session,
    )
    return DrillProgressResponse(
        session_id=session_id,
        variations={position: _progress(h) for position, h in histories.items()},
    )


def _tree_reply(reply: TreeReply) -> DrillTreeReply:
    line = list(reply.parent_line)
    return DrillTreeReply(
        id=reply.id,
        san=reply.san,
        position_fen=reply.position_fen,
        progress=_progress(reply.history),
        pick=DrillReplyRequest(parent_fen=reply.parent_fen, uci=reply.uci, line=line),
        preview=reply.preview,
        within_focus=reply.within_focus,
        child_group_ids=list(reply.child_group_ids),
        children_truncated=reply.children_truncated,
        focus_option=(
            DrillFocusRequest(fen=reply.position_fen, line=[*line, reply.uci])
            if reply.practice_gap is None
            else None
        ),
        focus_unavailable_reason=reply.practice_gap,
    )


def _tree_group(group: TreeGroup) -> DrillTreeGroup:
    return DrillTreeGroup(
        id=group.id,
        parent_reply_id=group.parent_reply_id,
        decision_fen=group.decision_fen,
        player_move=group.player_move,
        cleared=sum(reply.history.clear_count > 0 for reply in group.replies),
        total=len(group.replies),
        replies=[_tree_reply(reply) for reply in group.replies],
    )


@router.get("/{session_id}/reply-tree", response_model=DrillReplyTree)
def get_drill_reply_tree(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillReplyTree:
    """The replies below the opening, this drill's own results included.

    For choosing the next drill, so only once this one has stopped. Never builds a drill's
    route: see drill_reply_tree.
    """
    session = _get_drill_or_404(db, session_id)
    _ensure_owner(session, user)
    if (
        session.session_mode != DRILL_SESSION_MODE
        or session.drill_state == "converted"
        or not session.drill_opening_key
    ):
        raise HTTPException(status_code=400, detail="Session is not a drill")
    # A recorded failure is over for the player before the session itself ends.
    if session.status == "active" and session.drill_state != "failed":
        raise HTTPException(status_code=409, detail="Drill is still being played")
    assignment = db.get(DrillAssignment, session_id)
    anchor = (
        _assigned_anchor(assignment)
        if assignment is not None
        else Anchor(
            session.drill_opening_key,
            decode_uci_line(session.drill_line),
            session.drill_route_mode,
        )
    )
    focus = _assigned_focus(assignment)
    tree = load_reply_tree(db, routing_view(get_opening_graph()), session, anchor, focus)
    return DrillReplyTree(
        session_id=session_id,
        player_color=session.player_color,
        anchor=_anchor_info(anchor, tree.prefix or decode_uci_line(session.drill_line)),
        focus=_focus_info(focus),
        groups=[_tree_group(group) for group in tree.groups],
        played_group_ids=list(tree.played_group_ids),
        truncated=tree.truncated,
        root_truncated=tree.root_truncated,
        empty_reason=tree.empty_reason,
    )


@router.post("/{session_id}/clear", response_model=DrillClearResponse)
@records_session_activity
def clear_drill(
    session_id: uuid.UUID,
    request: DrillClearRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillClearResponse:
    """Save a clear: three accepted player moves in a row after the target.

    A milestone, not an ending. It never touches drill_state, status or evidence
    eligibility, so there is no evidence bump and no recompute. The grade is the
    client's word, exactly as it is on /fail.
    """
    session = _get_drill_for_update(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    # An accuracy failure is accepted too: the clear was earned before the miss, and a
    # slow request must not lose it.
    if session.status != "active" or not (
        session.drill_state == "root_reached"
        or (
            session.drill_state == "failed"
            and session.drill_terminal_reason == "accuracy"
        )
    ):
        raise HTTPException(
            status_code=400, detail="Drill cannot be cleared from its current state"
        )
    root_ply = session.drill_root_reached_ply
    if root_ply is None:
        raise HTTPException(status_code=400, detail="Drill target was never confirmed")
    if not is_player_ply(
        request.cleared_ply, session.player_color
    ) or request.cleared_ply < earliest_clear_ply(root_ply, session.player_color):
        raise HTTPException(
            status_code=422, detail="cleared_ply is not a third move after the target"
        )

    now = utcnow()
    finish_is_new = session.drill_cleared_at is None
    if finish_is_new:
        session.drill_cleared_at = now
    variation_is_new = False
    variation_cleared_at: datetime | None = now
    position_fen = _cleared_variation(session, request)
    if position_fen is not None:
        # The session lock serializes writers, so the unique key is only a backstop.
        already_saved = db.execute(
            select(DrillVariationClear.cleared_at).where(
                DrillVariationClear.session_id == session.id,
                DrillVariationClear.position_fen == position_fen,
            )
        ).first()
        if already_saved is not None:
            variation_cleared_at = already_saved.cleared_at
        else:
            variation_is_new = True
            db.add(
                DrillVariationClear(
                    session_id=session.id,
                    user_id=session.user_id,
                    player_color=session.player_color,
                    position_fen=position_fen,
                    cleared_ply=request.cleared_ply,
                    cleared_at=now,
                )
            )
    cleared_at = session.drill_cleared_at
    db.commit()

    # After the commit, so reading history can neither lose the clear nor hold the lock.
    # The clear is saved either way: without its history the player only misses the detail.
    finish = variation = None
    try:
        db.refresh(session)
        target = session.drill_opening_key
        reports_finish = finish_is_new or request.cleared_ply == earliest_clear_ply(
            root_ply, session.player_color
        )
        # A target that is itself a book reply is both, and is read once.
        histories = {
            position: _history_before(db, session, position)
            for position in {target if reports_finish else None, position_fen}
            if position is not None
        }
        if reports_finish:
            finish = _clear_outcome(
                session, target, histories[target], cleared_at, is_new=finish_is_new
            )
        if position_fen is not None:
            variation = _clear_outcome(
                session,
                position_fen,
                histories[position_fen],
                variation_cleared_at,
                is_new=variation_is_new,
            )
    except Exception:
        logger.exception("drill_clear_history_failed session_id=%s", session_id)
        db.rollback()
        finish = variation = None
    return DrillClearResponse(
        session_id=session_id,
        drill_cleared_at=cleared_at,
        finish=finish,
        variation=variation,
    )


def _history_before(
    db: Session, session: GameSession, position_fen: str
) -> VariationHistory:
    return load_variation_histories(
        db,
        routing_view(get_opening_graph()),
        user_id=session.user_id,
        player_color=session.player_color,
        before=session,
        position=position_fen,
    ).get(position_fen, NO_HISTORY)


def _clear_outcome(
    session: GameSession,
    position_fen: str,
    history: VariationHistory,
    cleared_at: datetime | None,
    *,
    is_new: bool,
) -> DrillClearOutcome:
    kind, elapsed = classify_clear(history, cleared_at)
    return DrillClearOutcome(
        position_fen=position_fen,
        is_new=is_new,
        kind=kind,
        elapsed_seconds=int(elapsed.total_seconds()) if elapsed is not None else None,
        progress=_progress(
            after_clear(history, resolve_drill_threshold(session), cleared_at)
        ),
    )


def _save_accepted_ply(
    db: Session, session: GameSession, accepted_ply: int | None
) -> None:
    """Record where the run ended, then any clear on the line that no request saved."""
    session.drill_accepted_ply = saved_accepted_ply(db, session, accepted_ply)
    if session.drill_accepted_ply is not None:
        add_missing_clears(db, routing_view(get_opening_graph()), session)


def _cleared_variation(session: GameSession, request: DrillClearRequest) -> str | None:
    """The book position this clear is a record of, or None when there is not one.

    The earliest clear with the player to move at the target starts from the reply that
    REACHED the target, so its position must be the target itself.
    """
    if request.reply is None:
        return None
    routing = routing_view(get_opening_graph())
    reply = reference_opening_reply(routing, request.reply.parent_fen, request.reply.uci)
    if reply is None or active_color(reply.resulting_fen) != session.player_color:
        return None
    reply_ply = request.cleared_ply - CLEAR_PLIES_AFTER_REPLY
    if (
        reply_ply == session.drill_root_reached_ply
        and reply.resulting_fen != normalize_fen(session.drill_opening_key)
    ):
        return None
    return reply.resulting_fen


@router.post("/{session_id}/fail", response_model=DrillSessionContract)
@records_session_activity
def fail_drill(
    session_id: uuid.UUID,
    request: DrillFailRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillSessionContract:
    session = _get_drill_for_update(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    if request.terminal_reason != "accuracy":
        raise HTTPException(status_code=422, detail="terminal_reason must be accuracy")
    if session.status != "active" or session.drill_state != "root_reached":
        raise HTTPException(status_code=400, detail="Drill cannot be failed from its current state")
    baseline_observation = terminal_baseline_observation(
        session,
        TerminalKind.DRILL_ACCURACY_FAIL,
    )
    # Accuracy-fail flips SESSION_EVIDENCE_ELIGIBLE_SQL false->true without any
    # timestamp write, so the opening-evidence counter carries the change (g-jact).
    was_evidence_eligible = session_is_evidence_eligible(session)
    line_fence = suppress_unacknowledged_move_line(
        db,
        session,
        line_revision=request.line_revision,
        discard_move_evidence=request.discard_move_evidence,
    )
    session.drill_state = "failed"
    session.drill_terminal_reason = "accuracy"
    _save_accepted_ply(db, session, request.accepted_ply)
    session.drill_miss_loss_cp = request.drill_miss_loss_cp
    shadow_terminal_at = utcnow()
    shadow_terminal_claimed = claim_opening_boundary_shadow_terminal(
        session,
        terminal_at=shadow_terminal_at,
    )
    db.flush()
    if session_is_evidence_eligible(session) != was_evidence_eligible or (
        was_evidence_eligible and line_fence.deleted_rows > 0
    ):
        bump_evidence_seq(db, user.user_id, session.player_color)
    db.commit()
    db.refresh(session)
    fail_properties = {
        "reason": session.drill_terminal_reason,
        "cleared": session.drill_cleared_at is not None,
    }
    fail_properties.update(baseline_observation)
    capture(str(user.user_id), "drill_failed", fail_properties)
    if shadow_terminal_claimed:
        emit_opening_boundary_shadow_terminal(
            session,
            terminal_trigger="accuracy_fail",
            terminal_at=shadow_terminal_at,
        )
    # The opening root was reached before the accuracy slip, so the played chain
    # carries a meaningful delta to surface in the stopped-drill banner.
    return _contract(session, opening_score_changes=compute_opening_score_delta(db, session) or None)


@router.post("/{session_id}/route-check", response_model=DrillRouteCheckResponse)
@records_session_activity
def check_drill_route(
    session_id: uuid.UUID,
    request: DrillRouteCheckRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillRouteCheckResponse:
    session = _get_drill_or_404(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE or not session.drill_opening_key:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    if session.status != "active":
        raise HTTPException(status_code=400, detail="Drill session is not active")
    if session.drill_state in {"failed", "abandoned", "converted"}:
        raise HTTPException(status_code=400, detail="Drill route cannot be checked from its current state")
    if (request.previous_fen is None) != (request.played_uci is None):
        raise HTTPException(status_code=400, detail="previous_fen and played_uci must be provided together")
    check_deadline(db, session_id)
    routing = routing_view(get_opening_graph())
    assignment = db.get(DrillAssignment, session_id)
    try:
        route_map = route_map_for_session(routing, session, assignment)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Drill route is unavailable") from exc
    if not route_map.plies_by_fen:
        raise HTTPException(status_code=400, detail="Drill route is unavailable")

    try:
        current_fen = normalize_fen(request.current_fen)
        previous_fen = normalize_fen(request.previous_fen) if request.previous_fen else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid FEN: {exc}") from exc

    at_root = route_map.is_target(current_fen)
    if request.decision_id is not None and not at_root:
        # A confirmation for a position that is not the root. The server SERVED that
        # move, so this is the confirmation failing — never the drill: refuse here
        # rather than letting it fall through to the off-route failure branch.
        raise HTTPException(
            status_code=422, detail="Confirmed position is not the drill root"
        )
    # A boundary CLAIM is current_ply AT THE ROOT. Everywhere else current_ply is
    # ordinary metadata — the per-player-move call site sends it on every check.
    # Validate BEFORE anything else touches the row: the claim reads only immutable
    # inputs (the route target, player_color, decision rows), so a false one fails fast
    # and never acquires the lock, and a claim that proves nothing cannot turn a
    # snapshot branch into a locking one.
    confirmed_ply = (
        _confirmed_root_ply(db, session, request, route_map, current_fen, previous_fen)
        if at_root
        else None
    )

    if session.drill_state == "root_reached" and not (
        confirmed_ply is not None and session.drill_root_reached_ply is None
    ):
        # Entry snapshot: this response writes nothing and may reflect state that
        # changes concurrently. Do NOT lock — snapshot semantics are intentional. The
        # one case that must NOT stop here is a PROVEN boundary for a row that has
        # none: state can reach root_reached without a boundary (the observed-root
        # fallback stamps both, but soft-declined confirmations and pre-boundary rows
        # do not), so confirmation has to be able to stamp a boundary onto an
        # already-root_reached row. Reading the boundary unlocked is safe because it is
        # write-once.
        return _root_reached_response(
            current_fen, route_map, session.drill_root_reached_ply
        )

    if at_root:
        # Mutating branch. The unlocked snapshot told us only the geometry; lock
        # and refresh the row, then re-derive the branch before writing so a
        # concurrent terminal transition survives instead of being overwritten.
        session = _get_drill_for_update(db, session_id)
        guard = _refreshed_route_guard(
            session,
            current_fen,
            route_map,
            boundary_pending=confirmed_ply is not None,
        )
        check_deadline(db, session_id)
        if guard is not None:
            return guard
        if session.drill_state != "root_reached":
            session.drill_state = "root_reached"
        # Read the boundary BEFORE the commit expires the row: echoing it afterwards
        # would cost a third game_sessions SELECT on every root-reaching check.
        root_ply = session.drill_root_reached_ply
        if confirmed_ply is not None and root_ply is None:
            # Write-once, and in the SAME transaction as any state transition it
            # accompanies. The invariant is ONE-WAY: a non-NULL boundary always implies
            # root_reached, but root_reached does NOT imply a boundary — legacy sessions
            # and soft-declined confirmations leave it NULL permanently. A concurrent
            # confirmation that won the lock first has already stamped, so this one
            # converges on ITS ply instead of restamping.
            session.drill_root_reached_ply = confirmed_ply
            root_ply = confirmed_ply
        db.commit()
        return _root_reached_response(current_fen, route_map, root_ply)

    if route_map.constrained:
        # A scheduled route is judged by the move. A legal move can land on the route and
        # still have jumped past the opening or the reply this drill is about.
        if previous_fen is None or request.played_uci is None:
            raise HTTPException(
                status_code=400,
                detail="previous_fen and played_uci are required for this drill",
            )
        allowed = route_move_for_uci(routing, route_map, previous_fen, request.played_uci)
        on_route = allowed is not None and allowed.resulting_fen == current_fen
    else:
        on_route = route_map.is_on_route(current_fen)
    if on_route:
        # Snapshot: writes nothing and may reflect concurrently changing state.
        return DrillRouteCheckResponse(
            status="on_route",
            current_fen=current_fen,
            target_fen=route_map.target_fen,
            suggestions=[
                _suggestion(move)
                for move in route_preserving_moves(routing, route_map, current_fen)
            ],
            guide_sans=(
                guide_sans(routing, route_map, current_fen) if assignment is not None else None
            ),
        )

    if previous_fen is None or request.played_uci is None:
        raise HTTPException(
            status_code=400,
            detail="previous_fen and played_uci are required when the current position is off route",
        )

    played_move = route_move_for_uci(routing, route_map, previous_fen, request.played_uci)
    suggestions = route_preserving_moves(routing, route_map, previous_fen)
    # Mutating branch. Lock, refresh, and re-derive before recording the failure so
    # a root-reached or terminal transition committed concurrently is not clobbered.
    session = _get_drill_for_update(db, session_id)
    guard = _refreshed_route_guard(session, current_fen, route_map)
    check_deadline(db, session_id)
    if guard is not None:
        return guard
    session.drill_state = "failed"
    session.drill_terminal_reason = "off_route"
    db.commit()
    # A route-check off-route transition is a drill failure too (the spec defines
    # failed = off_route | accuracy); emit it here so analytics don't undercount
    # by only seeing the /fail accuracy path.
    # It never reached the target, so it cannot have been cleared.
    capture(str(user.user_id), "drill_failed", {"reason": "off_route", "cleared": False})
    # reason="off_route" even if the move also exceeds the centipawn threshold —
    # leaving the route is the primary signal; staying on route is the first correction.
    #
    # No opening-score delta here: route-check is a speculative per-move endpoint
    # (the "is this terminal?" answer only arrives in this response), so the
    # frontend cannot apply the full-history upload barrier the other terminal
    # paths use before the backend reads session_moves — the just-played off-route
    # move may not be persisted yet, yielding a stale/short chain. Off-route also
    # means the drill failed BEFORE reaching the target opening, so the delta is
    # the least meaningful here. The accuracy-fail and natural-end paths (clean
    # terminal calls the frontend barriers) carry the delta instead.
    return DrillRouteCheckResponse(
        status="failed",
        current_fen=current_fen,
        target_fen=route_map.target_fen,
        suggestions=[_suggestion(move) for move in suggestions],
        failure=DrillRouteFailure(
            reason="off_route",
            played_move_uci=request.played_uci,
            played_move_san=played_move.san if played_move is not None else safe_san_for_uci(previous_fen, request.played_uci),
            correction_fen=previous_fen,
        ),
    )


class DrillNaturalEndRequest(BaseModel):
    result: str
    pgn: str | None = None
    line_revision: int | None = Field(None, ge=0)
    discard_move_evidence: bool = False
    accepted_ply: AcceptedPly = None


@router.post("/{session_id}/natural-end", response_model=DrillSessionContract)
@records_session_activity
def natural_end_drill(
    session_id: uuid.UUID,
    request: DrillNaturalEndRequest,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillSessionContract:
    session = _get_drill_for_update(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    if session.drill_state not in ("active", "root_reached"):
        raise HTTPException(status_code=400, detail="Drill cannot end naturally from its current state")
    if request.result not in ("checkmate_win", "checkmate_loss", "draw"):
        raise HTTPException(status_code=400, detail="Invalid natural-end result")
    baseline_observation = terminal_baseline_observation(
        session,
        TerminalKind.DRILL_NATURAL_END,
    )
    # status->'ended' flips SESSION_EVIDENCE_ELIGIBLE_SQL false->true (g-jact).
    was_evidence_eligible = session_is_evidence_eligible(session)
    line_fence = suppress_unacknowledged_move_line(
        db,
        session,
        line_revision=request.line_revision,
        discard_move_evidence=request.discard_move_evidence,
    )
    session.drill_state = "failed"
    session.drill_terminal_reason = "natural_end"
    session.status = "ended"
    session.result = request.result
    session.ended_at = utcnow()
    if request.pgn:
        session.pgn = request.pgn
    # Natural drill termination is the second live terminal writer. It must
    # restore a lost/sparse final upload before the status transition exposes
    # the session to opening evidence, just like /api/game/end does.
    reconcile_result = (
        reconcile_terminal_move_rows(db, session, allow_sparse=True)
        if line_fence.acknowledged
        else ReconcileResult(
            outcome=OUTCOME_LINE_UNACKNOWLEDGED,
            expected_plies=None,
            stored_rows=0,
            derived_rows=0,
        )
    )
    # After reconciliation, so a row restored from the PGN counts as saved.
    db.flush()
    _save_accepted_ply(db, session, request.accepted_ply)
    session.terminal_line_reconciled = line_fence.acknowledged
    if reconcile_result.derived_rows:
        # Match /api/game/end's durable audit marker. Once the missing rows are
        # present, the row grid alone cannot show that terminal reconciliation
        # repaired a lost final upload.
        session.derived_tail_rows = reconcile_result.derived_rows
    shadow_terminal_claimed = bool(
        session.ended_at is not None
        and claim_opening_boundary_shadow_terminal(
            session,
            terminal_at=session.ended_at,
        )
    )
    db.flush()
    if session_is_evidence_eligible(session) != was_evidence_eligible or (
        was_evidence_eligible and line_fence.deleted_rows > 0
    ):
        bump_evidence_seq(db, user.user_id, session.player_color)
    db.commit()
    db.refresh(session)
    natural_end_properties = {
        "result": request.result,
        "row_reconcile_outcome": reconcile_result.outcome,
        "derived_tail_rows": reconcile_result.derived_rows,
    }
    natural_end_properties.update(baseline_observation)
    capture(str(user.user_id), "drill_natural_end", natural_end_properties)
    if shadow_terminal_claimed and session.ended_at is not None:
        emit_opening_boundary_shadow_terminal(
            session,
            terminal_trigger="drill_natural_end",
            terminal_at=session.ended_at,
        )
    return _contract(session, opening_score_changes=compute_opening_score_delta(db, session) or None)


@router.post("/{session_id}/abandon", response_model=DrillSessionContract)
@records_session_activity
def abandon_drill(
    session_id: uuid.UUID,
    request: DrillTerminalLineRequest | None = None,
    db: Session = Depends(get_db),
    user: TokenPayload = Depends(get_current_user),
) -> DrillSessionContract:
    session = _get_drill_for_update(db, session_id)
    _ensure_owner(session, user)
    if session.session_mode != DRILL_SESSION_MODE:
        raise HTTPException(status_code=400, detail="Session is not a drill")
    if session.drill_state == "converted":
        raise HTTPException(status_code=400, detail="Use /api/game/end to abandon a converted drill")
    if session.drill_state not in {"active", "root_reached", "failed", "abandoned"}:
        raise HTTPException(status_code=400, detail="Drill cannot be abandoned from its current state")
    # Already-ended drills (e.g. natural-end finished the session) are no-ops:
    # don't overwrite session.result or ended_at.
    if session.drill_state != "abandoned" and session.status != "ended":
        # status->'ended' flips eligibility false->true for active/root_reached/
        # off_route drills; an accuracy-failed drill was already eligible (no
        # flip, no bump) (g-jact).
        was_evidence_eligible = session_is_evidence_eligible(session)
        # A drill that already FAILED keeps its outcome: 'abandoned' means "quit with
        # no terminal outcome", and overwriting it erased ~94% of real failures
        # (g-drill-failed-overwrite). The session still ENDS here — status/result/
        # ended_at are the LIFECYCLE record, drill_state + drill_terminal_reason are
        # the OUTCOME record.
        #
        # failed + status='ended' is a row shape natural-end already produces, so the
        # DB CHECKs are proven — but the two remain distinguishable by ``result``:
        # natural-end writes checkmate_win|checkmate_loss|draw, this path writes
        # 'drill_abandon'. That difference is what lets the g-drill-failed-backfill
        # predicate target only rows this endpoint clobbered.
        line_fence = suppress_unacknowledged_move_line(
            db,
            session,
            line_revision=request.line_revision if request is not None else None,
            discard_move_evidence=(
                request.discard_move_evidence if request is not None else False
            ),
        )
        if session.drill_state != "failed":
            session.drill_state = "abandoned"
            _save_accepted_ply(
                db, session, request.accepted_ply if request is not None else None
            )
        session.status = "ended"
        session.result = "drill_abandon"
        session.ended_at = utcnow()
        session.is_rated = False
        db.flush()
        evidence_changed = session_is_evidence_eligible(session) != was_evidence_eligible
        if evidence_changed or (was_evidence_eligible and line_fence.deleted_rows > 0):
            bump_evidence_seq(db, user.user_id, session.player_color)
        db.commit()
        db.refresh(session)
        # terminal_reason separates "quit after a failure" from "quit mid-drill"
        # (NULL) now that drill_state no longer records the quit.
        capture(
            str(user.user_id),
            "drill_abandoned",
            {
                "terminal_reason": session.drill_terminal_reason,
                # A finished drill also ends here, because pressing Again is how the
                # player leaves it. Without this it would read as a quit.
                "cleared": session.drill_cleared_at is not None,
            },
        )
        if evidence_changed:
            # This drill's moves have just become evidence, so request the same score
            # updates as any other ending. An accuracy miss already did.
            return _contract(
                session,
                opening_score_changes=compute_opening_score_delta(db, session) or None,
            )
    return _contract(session)
