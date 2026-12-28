"""Explain one stored Opening Score from the evidence behind it (g-why-opening-score).

The score rows hold only results. The reasons, such as which replies have practice and how
good the moves were, exist only while the scorer runs. This module runs it again for one
position, on request, with the evidence and the clock of the batch the player is looking at.

An explanation is given only for a score that was reproduced: the batch must still be the
latest, its evidence must be unchanged, and the new result must equal the stored row.
Otherwise the caller gets a status that says why not, never an approximate explanation.

The result is a set of facts about one snapshot. It deliberately carries no points per
factor, because the factors multiply, and no reason for a change, because one snapshot does
not show a change. The client writes the sentences.

Read-only with respect to scores. It costs an evidence replay plus one scoped scoring run,
so nothing may call it during an ordinary tree read or a drill start.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import chess
from sqlalchemy.orm import Session

from app.opening_aggregate import CachedPositionScoreRow
from app.opening_cache import (
    SCORE_MODEL_VERSION,
    PlayerColor,
    _cheap_evidence_fresh,
    current_evidence_seq,
    lookup_position_scores_for_batch,
    opening_score_inputs_fingerprint,
)
from app.opening_evidence import EdgeEvidence, NodeEvidence, overlay_evidence
from app.opening_graph import OpeningGraph
from app.opening_quality import quality_from_eval_delta
from app.opening_rootcalc import (
    OpeningCoverageValidationError,
    RootCalcConfig,
    _normalized,
    _SharedCalculator,
)
from app.opening_roots import OpeningRoots
from app.opening_score_storage import BatchView, RetiredScoreHandle, latest_batch_view
from app.opening_transposition_artifact import (
    DensificationError,
    load_strict_densified_edges,
)

logger = logging.getLogger(__name__)

# "changed": newer scores exist or a new game is being scored, so refresh the card.
# "rebuilding": the score is the latest, but something else it depends on changed, such as
# the analysis all players share or the scoring rules. A rebuild is requested; ask again.
# "unavailable": the score is current but could not be reproduced.
ExplanationStatus = Literal["ok", "changed", "rebuilding", "unavailable", "no_evidence"]
MoveQuality = Literal["good", "mixed", "poor"]
RevisitLevel = Literal["low", "partial", "high"]
Fading = Literal["unchanged", "reduced"]

# Average move quality, in the terms the rest of the app uses: a 50 cp loss is where a
# move stops passing, and 100 cp is twice that.
_GOOD_QUALITY = quality_from_eval_delta(50)
_MIXED_QUALITY = quality_from_eval_delta(100)

# Below this many graded moves the score's caution about small samples dominates: five
# perfect moves still count as only about 0.6 of a perfect one.
_SMALL_SAMPLE = 5

# Bounds on the report fold's multiplier. Above the upper one it changes little.
_LOW_REVISITS = 0.5
_HIGH_REVISITS = 0.8

# Moves or replies described individually. The counts always cover all of them.
MAX_LISTED = 3

# A stored row and its reproduction use the same arithmetic. This only absorbs the last
# bits, not a real difference.
_SAME_SCORE = 1e-9

# One explanation at a time. Each holds the GIL for up to a second or two on a large
# history, and games are being played in the same process.
_slot = threading.Lock()
SLOT_TIMEOUT_SECONDS = 10.0

# The running explanation and the few that may wait for it. Every waiting request holds
# one of the server's worker threads, which all other endpoints share.
MAX_ADMITTED = 4
_admission = threading.BoundedSemaphore(MAX_ADMITTED)


class ExplanationBusy(Exception):
    """Other explanations are being computed; try again shortly."""


@dataclass(frozen=True, slots=True)
class Replies:
    """The opponent's replies in one position, by what the score does with them.

    The book lists a reply itself, or only knows the position it leads to (the tree's
    "Transposition" chip). Where it lists any, only those count. Where it lists none,
    every reply met in a game counts.
    """

    listed_by_book: bool
    # The tree offers book positions from here that the book reaches by other moves.
    book_transposes: bool
    counted: int
    # Counted, but no move of the player is recorded at or after them, by any route.
    unpractised: int
    # Met in games, but not counted because the book lists others.
    met_outside_book: int
    met_transposing: int
    # Left out because they are part of a repetition.
    repeating: int
    # Games that ended here after a sound move, and how many of them the score counts as
    # games played on well. Both 0 unless the score pools the replies past the book.
    finished: int
    finished_counted: int


@dataclass(frozen=True, slots=True)
class ReplyPractice:
    """One opponent reply whose position the player has practised."""

    san: str
    games: int
    # False when every one of those games got there by another move order.
    met_here: bool
    # How well the player moved in the position after this reply.
    quality: MoveQuality | None


@dataclass(frozen=True, slots=True)
class OpponentTurn:
    """Facts about a position where the opponent moves next."""

    replies: Replies
    practised: tuple[ReplyPractice, ...]
    practised_in_one_game: int
    practised_by_other_orders: int
    # Most of what the opponent can play after the player's next move is unpractised.
    unexplored_beyond: bool
    side: Literal["opponent"] = "opponent"


@dataclass(frozen=True, slots=True)
class PlayedMove:
    """One of the player's own moves from a position."""

    san: str
    graded: int
    quality: MoveQuality | None
    # Only prepared moves pass their continuations on to the score.
    prepared: bool
    replies: Replies


@dataclass(frozen=True, slots=True)
class PlayerTurn:
    """Facts about a position where the player moves next."""

    graded: int
    quality: MoveQuality | None
    small_sample: bool
    moves: tuple[PlayedMove, ...]
    prepared_moves: int
    # Prepared moves whose continuations are left out because they repeat.
    repeating_moves: int
    book_continues: bool
    # The tree offers book positions from here that the book reaches by other moves.
    book_transposes: bool
    # How much repeat visits further down let the score keep. None when that part of the
    # score does not apply.
    revisits: RevisitLevel | None
    above_best_move: bool
    side: Literal["player"] = "player"


@dataclass(frozen=True, slots=True)
class ScoreExplanation:
    status: ExplanationStatus
    turn: OpponentTurn | PlayerTurn | None = None
    # None while the scorer has no memory decay.
    fading: Fading | None = None


def explain_position_score(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    fen: str,
    *,
    graph: OpeningGraph,
    roots: OpeningRoots,
    model_version: str,
    batch_computed_at: datetime,
) -> ScoreExplanation:
    """Explain the score ``fen`` has in the batch the client is showing.

    ``fen`` is normalized. ``model_version`` and ``batch_computed_at`` identify that batch.
    Raises :class:`ExplanationBusy` when too many are waiting or no slot frees up in time.

    Writes no scores. The freshness check may move the batch's ``cache_epoch`` forward, as
    it does for every other reader.
    """
    started = time.perf_counter()
    domain = 0

    def finish(result: ScoreExplanation) -> ScoreExplanation:
        logger.info(
            "opening score explanation status=%s player_color=%s total_ms=%.1f "
            "domain_count=%d",
            result.status,
            player_color,
            (time.perf_counter() - started) * 1000,
            domain,
        )
        return result

    def outdated(problem: Literal["changed", "rebuilding"]) -> ScoreExplanation:
        if problem == "rebuilding":
            # Imported when called, as the other readers do, so tests can replace it.
            from app.opening_score_scheduler import request_recompute

            request_recompute(user_id, player_color, source="tree_reader_warm")
        return finish(ScoreExplanation(problem))

    batch = latest_batch_view(db, user_id, player_color)
    if batch is None or _as_utc(batch.computed_at) != _as_utc(batch_computed_at):
        return outdated("changed")
    if model_version != SCORE_MODEL_VERSION:
        return outdated("rebuilding")
    try:
        row = lookup_position_scores_for_batch(db, batch.handle, [fen]).get(fen)
    except RetiredScoreHandle:
        return outdated("changed")
    if row is None or not row.has_evidence:
        return finish(ScoreExplanation("no_evidence"))
    try:
        routing = load_strict_densified_edges(graph)
    except DensificationError:
        return finish(ScoreExplanation("unavailable"))
    if batch.registry_fingerprint != opening_score_inputs_fingerprint(
        graph, roots, routing
    ):
        return outdated("rebuilding")
    problem = _evidence_problem(db, batch)
    if problem is not None:
        return outdated(problem)

    # Do not hold a pooled connection while waiting.
    db.rollback()
    if not _admission.acquire(blocking=False):
        raise ExplanationBusy
    try:
        if not _slot.acquire(timeout=SLOT_TIMEOUT_SECONDS):
            raise ExplanationBusy
    except BaseException:
        _admission.release()
        raise
    try:
        overlay = overlay_evidence(db, user_id, player_color, graph)
        # Checked again after the read, so the overlay is the evidence of this batch.
        problem = _evidence_problem(db, batch)
        # Nor during the CPU-heavy part.
        db.rollback()
        if problem is not None:
            return outdated(problem)
        calculator = _SharedCalculator(
            player_color,
            graph,
            overlay,
            roots,
            RootCalcConfig(),
            _as_utc(batch.computed_at),
            seeds=[fen],
            routing_snapshot=routing,
        )
        domain = len(calculator._domain)
        try:
            if not _reproduces(calculator, fen, row):
                logger.warning(
                    "opening score explanation could not reproduce a stored row "
                    "batch_id=%s",
                    batch.id,
                )
                return finish(ScoreExplanation("unavailable"))
            return finish(_describe(calculator, fen, row))
        except OpeningCoverageValidationError:
            return finish(ScoreExplanation("unavailable"))
    finally:
        _slot.release()
        _admission.release()


# ---------------------------------------------------------------------------
# Is this still the score on screen?
# ---------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    """SQLite returns stored UTC times without a zone."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _evidence_problem(
    db: Session, batch: BatchView
) -> Literal["changed", "rebuilding"] | None:
    """Why the evidence in the database is not the evidence of ``batch``, if it is not."""
    latest = latest_batch_view(db, batch.user_id, batch.player_color)
    if latest is None or latest.id != batch.id or latest.generation != batch.generation:
        return "changed"
    if batch.evidence_seq is not None and batch.evidence_seq != current_evidence_seq(
        db, batch.user_id, batch.player_color
    ):
        return "changed"  # a new game is saved and its rebuild is on the way
    return None if _cheap_evidence_fresh(db, batch) else "rebuilding"


def _reproduces(
    calculator: _SharedCalculator, fen: str, row: CachedPositionScoreRow
) -> bool:
    if not calculator.has_mastery_below(fen):
        return False
    sample_size, game_count, _ = calculator._aggregate_metadata(fen)
    if (sample_size, game_count) != (row.sample_size, row.game_count):
        return False
    stored = (row.opening_score, row.confidence, row.coverage, row.weighted_depth)
    return all(
        old is not None
        and math.isclose(new, old, rel_tol=_SAME_SCORE, abs_tol=_SAME_SCORE)
        for new, old in zip(calculator._direct_metrics(fen), stored, strict=True)
    )


# ---------------------------------------------------------------------------
# Facts. Everything is read from the calculator that produced the score, so a change
# to its weights or gates changes the explanation with it.
# ---------------------------------------------------------------------------


def _describe(
    calculator: _SharedCalculator, fen: str, row: CachedPositionScoreRow
) -> ScoreExplanation:
    assert row.opening_score is not None  # _reproduces compared it
    turn = (
        _player_turn(calculator, fen, row.opening_score)
        if calculator._is_user_turn(fen)
        else _opponent_turn(calculator, fen)
    )
    return ScoreExplanation(
        "ok",
        turn,
        _fading(_undecayed_score(calculator, fen), row.opening_score),
    )


def _undecayed_score(calculator: _SharedCalculator, fen: str) -> float | None:
    """The score without memory decay, or None when the scorer applies none.

    The served scorer has no decay. When it gains one (g-retain-enable), return
    ``RetentionReport.undecayed_score`` of this same calculation.
    """
    return None


def _fading(undecayed: float | None, reported: float) -> Fading | None:
    if undecayed is None:
        return None
    # Half a point is the least that can show in the rounded score.
    return "reduced" if undecayed - reported >= 0.5 else "unchanged"


def _quality(evidence: NodeEvidence | EdgeEvidence | None) -> MoveQuality | None:
    if evidence is None or evidence.quality_count == 0:
        return None
    average = evidence.quality_sum / evidence.quality_count
    if average >= _GOOD_QUALITY:
        return "good"
    return "mixed" if average >= _MIXED_QUALITY else "poor"


def _san(calculator: _SharedCalculator, fen: str, child: str) -> str:
    edge = calculator._overlay_edges.get((fen, child))
    uci = edge.uci if edge is not None else None
    if uci is None:
        node = calculator._book.nodes[fen]
        uci = next(
            uci
            for uci, target in sorted(node.children.items())
            if _normalized(target) == child
        )
    return chess.Board(f"{fen} 0 1").san(chess.Move.from_uci(uci))


def _unpractised(calculator: _SharedCalculator, replies: dict[str, float]) -> list[str]:
    """Replies after which no move of the player is recorded, there or further on."""
    return [r for r in replies if not calculator._subtree_passes_readiness_gate(r)]


def _book_transposes(calculator: _SharedCalculator, fen: str) -> bool:
    return not set(calculator._coverage_structural_children(fen)).issubset(
        calculator._reference_children(fen)
    )


def _repeating(calculator: _SharedCalculator, fen: str) -> int:
    """Moves that would have weight but for the scorer's cut of repetitions."""
    return len(calculator._precut_weights[fen]) - len(calculator._get_weights(fen))


def _replies(calculator: _SharedCalculator, fen: str) -> Replies:
    counted = calculator._get_weights(fen)
    left_out = calculator._traversed_children.get(fen, set()) - set(
        calculator._precut_weights[fen]
    )
    transposing = left_out.intersection(calculator._book.routing_children.get(fen, ()))
    finished = finished_counted = 0.0
    if calculator._pools_replies(fen):
        finished, _ = calculator._clean_finishes(fen)
        finished_counted = min(finished, calculator.config.past_book_finished_cap)
    return Replies(
        listed_by_book=bool(calculator._reference_children(fen)),
        book_transposes=_book_transposes(calculator, fen),
        counted=len(counted),
        unpractised=len(_unpractised(calculator, counted)),
        met_outside_book=len(left_out - transposing),
        met_transposing=len(transposing),
        repeating=_repeating(calculator, fen),
        # A move that sometimes failed counts its games in part.
        finished=round(finished),
        finished_counted=round(finished_counted),
    )


def _opponent_turn(calculator: _SharedCalculator, fen: str) -> OpponentTurn:
    replies = calculator._get_weights(fen)
    unpractised = set(_unpractised(calculator, replies))
    games = {
        reply: calculator._subtree_session_count(reply)
        for reply in replies
        if reply not in unpractised
    }
    practised = sorted(games, key=lambda reply: (-games[reply], reply))
    beyond = [_unexplored_share(calculator, reply) for reply in practised]
    met = calculator._traversed_children.get(fen, set())
    return OpponentTurn(
        replies=_replies(calculator, fen),
        practised=tuple(
            ReplyPractice(
                san=_san(calculator, fen, reply),
                games=games[reply],
                met_here=reply in met,
                quality=_quality(calculator._overlay_nodes.get(reply)),
            )
            for reply in practised[:MAX_LISTED]
        ),
        practised_in_one_game=sum(1 for count in games.values() if count == 1),
        practised_by_other_orders=len(games.keys() - met),
        unexplored_beyond=bool(beyond) and sum(beyond) / len(beyond) > 0.5,
    )


def _unexplored_share(calculator: _SharedCalculator, fen: str) -> float:
    """Of the book replies to the player's next move, the share by weight that has no
    practice. All of it when the player has no prepared move yet. A move the book lists
    no reply to leaves nothing to explore."""
    moves = calculator._get_weights(fen)
    if not moves:
        return 1.0 if calculator._book_continues(fen) else 0.0
    share = 0.0
    for move, weight in moves.items():
        if not calculator._reference_children(move):
            continue
        replies = calculator._get_weights(move)
        share += weight * sum(
            replies[reply] for reply in _unpractised(calculator, replies)
        )
    return share


def _player_turn(
    calculator: _SharedCalculator, fen: str, reported_score: float
) -> PlayerTurn:
    prepared = calculator._get_weights(fen)
    edges = {
        child: edge
        for child in calculator._observed_children.get(fen, ())
        if (edge := calculator._overlay_edges[(fen, child)]).quality_count > 0
        or child in prepared
    }
    node = calculator._overlay_nodes.get(fen)
    graded = node.quality_count if node is not None else 0
    ranked = sorted(
        edges, key=lambda child: (-edges[child].quality_count, child not in prepared, child)
    )
    moves = []
    for child in ranked[:MAX_LISTED]:
        moves.append(
            PlayedMove(
                san=_san(calculator, fen, child),
                graded=edges[child].quality_count,
                quality=_quality(edges[child]),
                prepared=child in prepared,
                replies=_replies(calculator, child),
            )
        )
    scored_moves = [
        calculator._direct_metrics(child)[0]
        for child in prepared
        if calculator.has_mastery_below(child)
    ]
    return PlayerTurn(
        graded=graded,
        quality=_quality(node),
        small_sample=graded < _SMALL_SAMPLE,
        moves=tuple(moves),
        prepared_moves=len(prepared),
        repeating_moves=_repeating(calculator, fen),
        book_continues=calculator._book_continues(fen),
        book_transposes=_book_transposes(calculator, fen),
        revisits=_revisits(calculator, fen),
        # Compared as shown, so the note never contradicts the cards.
        above_best_move=bool(scored_moves)
        and round(reported_score) > round(max(scored_moves)),
    )


def _revisits(calculator: _SharedCalculator, fen: str) -> RevisitLevel | None:
    """How much of the score the report fold's session-ramped coverage keeps."""
    config = calculator.config
    if config.report_fold_p == 0.0 or config.report_fold_visit_k is None:
        return None
    if not calculator._get_coverage_weights(fen):
        return None  # nothing follows, so there is nothing to revisit
    kept = (
        calculator._fold_coverage_fraction(fen, nodes=calculator._fold_nodes)
        ** config.report_fold_p
    )
    if kept < _LOW_REVISITS:
        return "low"
    return "partial" if kept < _HIGH_REVISITS else "high"
