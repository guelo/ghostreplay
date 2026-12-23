"""How well recorded recall grades agree, counted over one evidence overlay (g-1u6de).

Reviews and live moves are graded from numbers the client sends separately, so the same
move can be stored as a pass and as a failure. Retention would turn that disagreement
into a lapse. These counts show how often it happens, and how many moves have quality but
no recorded loss to grade, so that g-retain-compare can decide what to do about both.

Nothing here feeds a score, a grade or an episode, and no scoring module imports it. The
counts describe real play when the overlay does: keep production-derived results in the
private store (see scripts/CALIBRATE_OPENING_SCORES.md), never in the tracker.

What the counts cannot say: no key links a review to the move it graded. One review and
one live move with the same SAN at the same position in the same session is LIKELY the
same attempt; every other combination is only a co-occurrence.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import median

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session

from app.models import GameSession
from app.opening_evidence import PASS_THRESHOLD, EvidenceOverlay, PracticeEpisode
from app.opening_graph import OpeningGraph
from app.opening_retention import (
    has_taken_back_failure,
    loss_passes,
    review_outcome,
)
from app.opening_roots import OpeningRoots

UNKNOWN_MODE = "unknown"

# Loss buckets, narrow around the pass boundary: (exclusive upper bound, label).
_LOSS_BUCKETS = (
    (25, "0-24"),
    (40, "25-39"),
    (PASS_THRESHOLD, "40-49"),
    (60, "50-59"),
    (100, "60-99"),
)


def loss_bucket(loss_cp: int | None) -> str:
    if loss_cp is None:
        return "missing"
    for upper, label in _LOSS_BUCKETS:
        if loss_cp < upper:
            return label
    return "100+"


@dataclass(frozen=True)
class PairingCounts:
    """Review against live result, for one class of co-occurring group.

    ``agreement`` is keyed ``(session mode, "<review>/<live>")``, each side ``pass``,
    ``fail`` or, for live, ``unknown``. Its total is ``groups``. ``live_loss`` counts
    ``(agreement, loss bucket)`` per live attempt, so its total is the number of live
    attempts in those groups.
    """

    groups: int
    agreement: Mapping[tuple[str, str], int]
    live_loss: Mapping[tuple[str, str], int]


@dataclass(frozen=True)
class HistorySizes:
    """Practice episodes per position. All zero without positions."""

    positions: int
    median: float
    largest: int


@dataclass(frozen=True)
class GradingDiagnostics:
    # Session/position groups, which are exactly the practice episodes.
    episodes: int
    live_only: int
    review_only: int
    # Both representations present: ``likely_duplicate.groups + ambiguous.groups``.
    likely_duplicate: PairingCounts
    ambiguous: PairingCounts
    # Likely duplicates whose two recorded losses differ, whatever they grade to. A later
    # correction of the live analysis is one cause; the stored rows do not say which.
    likely_duplicate_losses_compared: int
    likely_duplicate_losses_differ: int
    # Ambiguous groups that lapse although every live move passed, because a failed review
    # graded a move that is no longer there: normally one the player took back.
    taken_back_failures: int
    # Reviews whose stored pass/fail contradicts their own stored loss.
    reviews: int
    reviews_without_loss: int
    review_pass_with_failing_loss: int
    review_fail_with_passing_loss: int
    review_loss: Mapping[str, int]
    # Live observations with quality, and those among them with no recorded loss. Both
    # keyed ``(session mode, quality source)``.
    quality_observations: Mapping[tuple[str, str], int]
    quality_without_loss: Mapping[tuple[str, str], int]
    positions_without_loss: int
    # Named openings with such a position at or below them. None without graph and roots.
    roots_without_loss: int | None
    history_all: HistorySizes
    history_without_loss: HistorySizes


def load_session_modes(db: Session, overlay: EvidenceOverlay) -> dict[str, str]:
    """``session_mode`` for every session that has a practice episode in ``overlay``."""
    # Taken from the overlay's own ids, which SQLite may spell without hyphens.
    wanted = {sid for node in overlay.nodes.values() for sid in node.episodes}
    if not wanted:
        return {}
    statement = select(GameSession.id, GameSession.session_mode).where(
        GameSession.user_id == bindparam("user_id")
    )
    modes: dict[str, str] = {}
    for session_id, mode in db.execute(statement, {"user_id": overlay.user_id}):
        for spelling in (str(session_id), session_id.hex):
            if spelling in wanted:
                modes[spelling] = mode
    return modes


def _live_grade(episode: PracticeEpisode) -> str:
    grades = [loss_passes(attempt.loss_cp) for attempt in episode.live]
    if False in grades:
        return "fail"
    return "unknown" if None in grades else "pass"


def _is_likely_duplicate(episode: PracticeEpisode) -> bool:
    return (
        len(episode.live) == 1
        and len(episode.reviews) == 1
        and episode.live[0].move_san == episode.reviews[0].move_san
    )


def _history_sizes(sizes: list[int]) -> HistorySizes:
    if not sizes:
        return HistorySizes(0, 0.0, 0)
    return HistorySizes(len(sizes), float(median(sizes)), max(sizes))


def _named_roots_above(
    positions: set[str], overlay: EvidenceOverlay, graph: OpeningGraph, roots: OpeningRoots
) -> int:
    """Named openings from which any of ``positions`` can be reached."""
    parents: dict[str, set[str]] = defaultdict(set)
    for parent, child in overlay.edges:
        parents[child].add(parent)
    reached: set[str] = set()
    pending = list(positions)
    while pending:
        fen = pending.pop()
        if fen in reached:
            continue
        reached.add(fen)
        pending.extend(parents.get(fen, ()))
        node = graph.get_node(fen)
        if node is not None:
            pending.extend(parent for parent, _uci in node.parents)
    return sum(roots.get_root(fen) is not None for fen in reached)


def grading_diagnostics(
    overlay: EvidenceOverlay,
    session_modes: Mapping[str, str],
    *,
    graph: OpeningGraph | None = None,
    roots: OpeningRoots | None = None,
) -> GradingDiagnostics:
    """Count grade agreement and missing losses. Reads the overlay and changes nothing."""
    groups: Counter[str] = Counter()
    agreement: dict[bool, Counter[tuple[str, str]]] = {True: Counter(), False: Counter()}
    live_loss: dict[bool, Counter[tuple[str, str]]] = {True: Counter(), False: Counter()}
    reviews: Counter[str] = Counter()
    review_loss: Counter[str] = Counter()
    losses: Counter[str] = Counter()
    observations: Counter[tuple[str, str]] = Counter()
    without_loss: Counter[tuple[str, str]] = Counter()
    affected: dict[str, int] = {}
    history: list[int] = []

    for fen, node in overlay.nodes.items():
        if node.episodes:
            history.append(len(node.episodes))
        for episode in node.episodes.values():
            mode = session_modes.get(episode.session_id, UNKNOWN_MODE)
            for attempt in episode.live:
                if attempt.quality is None:
                    continue
                source = (mode, str(attempt.quality_source))
                observations[source] += 1
                if attempt.loss_cp is None:
                    without_loss[source] += 1
                    affected[fen] = len(node.episodes)
            for review in episode.reviews:
                reviews["all"] += 1
                review_loss[loss_bucket(review.loss_cp)] += 1
                by_loss = loss_passes(review.loss_cp)
                if by_loss is None:
                    reviews["no_loss"] += 1
                elif by_loss != review.passed:
                    reviews["pass_bad_loss" if review.passed else "fail_good_loss"] += 1

            if not episode.reviews:
                groups["live_only"] += 1
                continue
            if not episode.live:
                groups["review_only"] += 1
                continue
            likely = _is_likely_duplicate(episode)
            reviewed = "pass" if review_outcome(episode) else "fail"
            pairing = f"{reviewed}/{_live_grade(episode)}"
            agreement[likely][(mode, pairing)] += 1
            if _live_grade(episode) == "pass" and has_taken_back_failure(episode):
                groups["taken_back"] += 1
            for attempt in episode.live:
                live_loss[likely][(pairing, loss_bucket(attempt.loss_cp))] += 1
            if likely:
                live, review = episode.live[0], episode.reviews[0]
                if live.loss_cp is not None and review.loss_cp is not None:
                    losses["compared"] += 1
                    losses["differ"] += live.loss_cp != review.loss_cp

    def pairing_counts(likely: bool) -> PairingCounts:
        return PairingCounts(
            groups=sum(agreement[likely].values()),
            agreement=dict(agreement[likely]),
            live_loss=dict(live_loss[likely]),
        )

    return GradingDiagnostics(
        episodes=sum(history),
        live_only=groups["live_only"],
        review_only=groups["review_only"],
        likely_duplicate=pairing_counts(True),
        ambiguous=pairing_counts(False),
        likely_duplicate_losses_compared=losses["compared"],
        likely_duplicate_losses_differ=losses["differ"],
        taken_back_failures=groups["taken_back"],
        reviews=reviews["all"],
        reviews_without_loss=reviews["no_loss"],
        review_pass_with_failing_loss=reviews["pass_bad_loss"],
        review_fail_with_passing_loss=reviews["fail_good_loss"],
        review_loss=dict(review_loss),
        quality_observations=dict(observations),
        quality_without_loss=dict(without_loss),
        positions_without_loss=len(affected),
        roots_without_loss=(
            _named_roots_above(set(affected), overlay, graph, roots)
            if graph is not None and roots is not None
            else None
        ),
        history_all=_history_sizes(history),
        history_without_loss=_history_sizes(list(affected.values())),
    )
