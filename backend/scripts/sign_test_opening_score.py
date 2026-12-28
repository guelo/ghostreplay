"""Sign test and normalisation probes for opening-score drill volatility.

Evidence tool for g-drill-score-swings / g-branch-ratio-norm / g-ratio-frontier-drag.
Reproduces every table recorded in those beads.

SYNTHETIC FIXTURES ONLY. This script builds its own book graph and evidence
overlay from hard-coded opening lines. It never reads the database, and no
production-derived score operand is queried or recorded.

The sign contract under test:

    a strong drill never LOWERS the pre-fold ratio of any ancestor row.

Usage (from backend/, venv active):

    python scripts/sign_test_opening_score.py sweep   # sign contract, depths 1-8
    python scripts/sign_test_opening_score.py mass    # perfect-mass weighting
    python scripts/sign_test_opening_score.py flip    # fail-then-strong admission
    python scripts/sign_test_opening_score.py mix     # a new move admitted at one node
    python scripts/sign_test_opening_score.py admit   # the admission step alone
    python scripts/sign_test_opening_score.py phase   # per-step + CUMULATIVE drag
    python scripts/sign_test_opening_score.py breadth # equal effort, narrow vs broad
    python scripts/sign_test_opening_score.py fold    # report-fold step, binary vs ramped
    python scripts/sign_test_opening_score.py anchors # score kept under the ramp, public anchors
    python scripts/sign_test_opening_score.py past-book # playing on past the end of the book

Every mode accepts the scorer axes ``--branch-norm``, ``--branch-share``,
``--coverage-fold``, ``--frontier-credit``, ``--frontier-unprepared-credit``,
``--readiness-ramp``, ``--readiness-ramp-k``, ``--past-book-replies`` and
``--past-book-finished-cap``. Every mode but ``sweep`` and ``past-book`` always prints the
``sums`` reference beside the selected configuration, so the bead's side-by-side tables
come out of a single run (the two columns coincide when the selected norm is itself
``sums``).

Shape coverage matters as much as the axes. ``sweep``/``flip``/``mass`` branch only
at OPPONENT nodes, so no user node in them has two prepared children and the
``live_attempts + rho`` user weight mix is never exercised. ``mix``/``admit``/``phase``
are the shapes that do exercise it, and they are the only instruments for the
frontier-expansion drag owned by g-ratio-frontier-drag. ``breadth`` is the only mode
that holds total EFFORT fixed and varies how it is spent, so it is the only one that
can see a candidate reward repeating one reply over covering a new one. Every mode
above holds the report fold OFF; ``fold`` is the only one that reads the REPORTED score,
so it is the instrument for ``report_fold_visit_k`` (g-report-fold-ramp). ``past-book`` is
the only one whose games go on after the book ends, so it is the instrument for
``past_book_replies`` and ``past_book_finished_cap`` (g-past-book-drag); it probes the SERVED axes and ignores the others.

Every mode runs against the unmodified scorer.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import chess  # noqa: E402

from app.fen import active_color, normalize_fen  # noqa: E402
from app.opening_evidence import (  # noqa: E402
    EdgeEvidence,
    EvidenceOverlay,
    NodeEvidence,
)
from app.opening_graph import OpeningGraph, OpeningGraphNode  # noqa: E402
from app.opening_rootcalc import (  # noqa: E402
    BRANCH_NORM_MODES,
    COVERAGE_FOLD_MODES,
    FRONTIER_CREDIT_MODES,
    PAST_BOOK_REPLY_MODES,
    READINESS_RAMP_MODES,
    OpeningCoverageValidationError,
    RootCalcConfig,
    _normalized,
    _SharedCalculator,
)
from app.opening_roots import OpeningRoot, OpeningRoots  # noqa: E402

NOW = datetime(2026, 9, 19, tzinfo=timezone.utc)
STRONG_QUALITY = 0.9
MATURE_SESSIONS = 40
FRESH_SESSIONS = 8

# Both lines open 1.e4 and diverge at Black's first move, so both branches hang
# off ONE opponent node -- the shape where a deep drill flips several user nodes
# at once, which is where the largest negative swings come from.
MATURE_SANS = [
    "e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6",
    "Nc3", "a6", "Be2", "e5", "Nb3", "Be7", "O-O", "O-O",
]
FRESH_SANS = [
    "e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6",
    "O-O", "Be7", "Re1", "b5", "Bb3", "d6", "c3", "O-O",
]


# --------------------------------------------------------------------------- axes


@dataclass(frozen=True)
class Axes:
    """The scorer axes this run probes, plus the ``sums`` reference it prints beside."""

    branch_norm: str = "sums"
    branch_share: float | None = None
    coverage_fold: str = "gate"
    frontier_credit: str = "charge"
    frontier_unprepared_credit: float | None = None
    readiness_ramp: str = "step"
    readiness_ramp_k: float | None = None
    past_book_replies: str = "uniform"
    past_book_finished_cap: float | None = None

    @property
    def reference(self) -> "Axes":
        """The same run with the historical normalisation -- the comparison column."""
        return Axes(branch_norm="sums", coverage_fold=self.coverage_fold)

    @property
    def label(self) -> str:
        """Short, because it is a column heading; ``description`` has the full axes."""
        label = self.branch_norm
        if self.frontier_credit == "neutral":
            label = "neutral"
        elif self.frontier_credit == "unprepared_charged":
            label = f"unprep {self.frontier_unprepared_credit:g}"
        if self.branch_share is not None:
            label += f" l={self.branch_share:.4g}"
        if self.readiness_ramp != "step":
            label += "+ramp"
        return label if self.past_book_replies == "uniform" else f"{label}+pool"

    @property
    def description(self) -> str:
        parts = [self.branch_norm]
        if self.branch_share is not None:
            parts[0] += f" l={self.branch_share:.4g}"
        if self.frontier_credit != "charge":
            parts.append(f"frontier_credit: {self.frontier_credit}")
        if self.frontier_unprepared_credit is not None:
            parts.append(f"unprepared_credit: {self.frontier_unprepared_credit:g}")
        if self.readiness_ramp != "step":
            parts.append(f"readiness_ramp: {self.readiness_ramp}")
        if self.readiness_ramp_k is not None:
            parts.append(f"ramp_k: {self.readiness_ramp_k:g}")
        if self.past_book_replies != "uniform":
            parts.append(
                f"past_book_replies: {self.past_book_replies}"
                f"   finished_cap: {self.past_book_finished_cap:g}"
            )
        return "   ".join(parts)


AXES = Axes()


def _fen(board: chess.Board) -> str:
    return normalize_fen(board.fen())


def _path(sans: list[str]) -> tuple[list[str], list[str]]:
    board = chess.Board()
    fens = [_fen(board)]
    ucis: list[str] = []
    for san in sans:
        move = board.parse_san(san)
        ucis.append(move.uci())
        board.push(move)
        fens.append(_fen(board))
    return fens, ucis


def _build_graph(*lines: list[str]) -> OpeningGraph:
    nodes: dict[str, OpeningGraphNode] = {}
    root = _fen(chess.Board())
    for sans in lines:
        board = chess.Board()
        parent = _fen(board)
        nodes.setdefault(parent, OpeningGraphNode(parent, active_color(parent)))
        for san in sans:
            move = board.parse_san(san)
            uci = move.uci()
            board.push(move)
            child = _fen(board)
            nodes.setdefault(child, OpeningGraphNode(child, active_color(child)))
            nodes[parent].children[uci] = child
            nodes[child].parents.add((parent, uci))
            parent = child
    return OpeningGraph(nodes, root)


def _lay(
    overlay: EvidenceOverlay,
    sans: list[str],
    sessions: int,
    tag: str,
    quality: float = STRONG_QUALITY,
) -> None:
    """Drill one line ``sessions`` times at ``quality``, user plies only.

    Seeds BOTH edge directions' traversal counts, and quality and ``live_attempts``/
    ``live_passes`` on the user->opponent edges -- the ones ``_prepared_children``
    keys on, and therefore the only ones that admit a child into the weight set.
    """
    if sessions <= 0:
        return
    fens, ucis = _path(sans)
    for ply, uci in enumerate(ucis):
        parent, child = fens[ply], fens[ply + 1]
        edge = overlay.edges.setdefault(
            (parent, child), EdgeEvidence(parent, child, uci)
        )
        edge.traversal_count += sessions
        edge.session_ids.update(f"{tag}-{i}" for i in range(sessions))
        if active_color(parent) != "white":
            continue
        edge.live_attempts += sessions
        edge.live_passes += sessions
        edge.quality_sum += quality * sessions
        edge.quality_count += sessions
        node = overlay.nodes.setdefault(parent, NodeEvidence(parent))
        node.live_attempts += sessions
        node.live_passes += sessions
        node.quality_sum += quality * sessions
        node.quality_count += sessions
        node.session_ids.update(f"{tag}-{i}" for i in range(sessions))
        node.last_live_at = NOW - timedelta(days=1)


def _build_overlay(specs: list[tuple[list[str], int, str]]) -> EvidenceOverlay:
    overlay = EvidenceOverlay(1, "white")
    for sans, sessions, tag in specs:
        _lay(overlay, sans, sessions, tag)
    return overlay


def _overlay(
    mature_sans: list[str],
    fresh_sans: list[str],
    fresh_sessions: int,
    mature_sessions: int = MATURE_SESSIONS,
) -> EvidenceOverlay:
    return _build_overlay(
        [
            (mature_sans, mature_sessions, "mature"),
            (fresh_sans, fresh_sessions, "fresh"),
        ]
    )


def _config(*, axes: Axes | None = None) -> RootCalcConfig:
    """The axes under test, with the report fold held OFF (pre-fold ratio)."""
    axes = AXES if axes is None else axes
    values: dict[str, object] = dict(
        lcb_z=1.0,
        coverage_fold=axes.coverage_fold,
        coverage_live_threshold=1,
        report_fold_p=0.0,
        report_fold_scope="user",
        branch_norm=axes.branch_norm,
        # Passed on every arm, so a combination the scorer rejects fails loudly.
        frontier_credit=axes.frontier_credit,
        frontier_unprepared_credit=axes.frontier_unprepared_credit,
        readiness_ramp=axes.readiness_ramp,
        readiness_ramp_k=axes.readiness_ramp_k,
        past_book_replies=axes.past_book_replies,
        past_book_finished_cap=axes.past_book_finished_cap,
    )
    # branch_share is INERT under "sums" and RootCalcConfig rejects it there, so it
    # is spelled only on the ratio arm. None means the inherited gamma/(1+gamma).
    if axes.branch_norm == "ratio" and axes.branch_share is not None:
        values["branch_share"] = axes.branch_share
    return RootCalcConfig(**values)


def _prefold_rows(
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    ancestors: list[str],
    config: RootCalcConfig,
) -> dict[str, float]:
    calc = _SharedCalculator("white", graph, overlay, roots, config, NOW)
    out: dict[str, float] = {}
    for key in ancestors:
        norm = _normalized(key)
        natural = calc._calc(norm, False)[0]
        perfect = calc._calc(norm, True)[0]
        out[key] = (100.0 * natural / perfect) if perfect > 0 else 0.0
    return out


def _perfect_mass(
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    key: str,
    config: RootCalcConfig,
) -> float:
    calc = _SharedCalculator("white", graph, overlay, roots, config, NOW)
    return calc._calc(_normalized(key), True)[0]


def _roots_for(ancestors: list[str]) -> OpeningRoots:
    return OpeningRoots(
        {
            key: OpeningRoot(key, f"row{i}", "fam", None, 0, frozenset(), frozenset())
            for i, key in enumerate(ancestors)
        },
        {key: frozenset([key]) for key in ancestors},
    )


# ---------------------------------------------------------------------- sweep/mass


SWEEP_SIBLINGS: dict[str, list[str]] = {
    "mature sibling DEEP": MATURE_SANS,
    "mature sibling SHALLOW (2 plies)": MATURE_SANS[:4],
}


def _sweep_steps(
    config: RootCalcConfig, mature: list[str], max_depth: int = 8, max_drills: int = 16
) -> list[dict]:
    """How far each strong drill of a new reply moved each ancestor row.

    A depth stops at its first coverage-invalid overlay, so check the length before
    reading a missing step as a clean one.
    """
    steps: list[dict] = []
    for depth in range(1, max_depth + 1):
        fresh = FRESH_SANS[: 2 * depth]
        graph = _build_graph(mature, fresh)
        mfens, _ = _path(mature)
        ffens, _ = _path(fresh)
        ancestors = [mfens[0], mfens[1], ffens[2]]
        roots = _roots_for(ancestors)
        try:
            prev = _prefold_rows(
                graph, _overlay(mature, fresh, 0), roots, ancestors, config
            )
            for n in range(1, max_drills + 1):
                cur = _prefold_rows(
                    graph, _overlay(mature, fresh, n), roots, ancestors, config
                )
                steps += [
                    {"depth": depth, "drill": n, "row": row, "step": cur[key] - prev[key]}
                    for row, key in enumerate(ancestors)
                ]
                prev = cur
        except OpeningCoverageValidationError:
            continue
    return steps


def run_sweep(max_depth: int = 8, max_drills: int = 16) -> None:
    config = _config()
    print(f"\nnormalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    for label, mature in SWEEP_SIBLINGS.items():
        print(f"\n{label} -- depths 1-{max_depth}, drills 1-{max_drills}")
        print(f"{'norm':<14} {'violations':>10} {'worst':>9}  where")
        print("-" * 52)
        drops = [
            step
            for step in _sweep_steps(config, mature, max_depth, max_drills)
            if step["step"] < -1e-9
        ]
        worst, worst_at = 0.0, ""
        if drops:
            at = min(drops, key=lambda step: step["step"])
            worst, worst_at = at["step"], f"depth={at['depth']} drill={at['drill']}"
        print(f"{AXES.label:<14} {len(drops):>10} {worst:>9.3f}  {worst_at}")


def run_mass(max_depth: int = 8) -> None:
    """Play quality held fixed; only the fresh branch's DEPTH varies.

    The mature branch is drilled ``MATURE_SESSIONS`` (40) times, the fresh branch
    ``FRESH_SESSIONS`` (8). Under equal reply importance the root would not fall as
    the fresh branch deepens. Under "sums" it does, because the root score is a ratio
    of SUMS, so a reply's influence tracks its perfect MASS rather than its weight.
    """
    reference = _config(axes=AXES.reference)
    config = _config()
    print(
        f"\nmature branch drilled {MATURE_SESSIONS}x, fresh branch {FRESH_SESSIONS}x, "
        "both strongly; only fresh-branch DEPTH varies"
    )
    print(f"normalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    print(
        f"\n{'fresh depth':>12} {'sums: root':>12} {'sums: mass':>12} "
        f"{AXES.label + ': root':>18} {AXES.label + ': mass':>18}"
    )
    print("-" * 76)
    for depth in range(1, max_depth + 1):
        fresh = FRESH_SANS[: 2 * depth]
        graph = _build_graph(MATURE_SANS, fresh)
        mfens, _ = _path(MATURE_SANS)
        ffens, _ = _path(fresh)
        root = mfens[1]  # after 1.e4 -- the opponent node holding both replies
        head = ffens[2]
        roots = _roots_for([root, head])
        overlay = _overlay(MATURE_SANS, fresh, FRESH_SESSIONS)
        cells: list[str] = []
        for cfg in (reference, config):
            try:
                rows = _prefold_rows(graph, overlay, roots, [root], cfg)
                mass = _perfect_mass(graph, overlay, roots, head, cfg)
                cells.append(f"{rows[root]:>12.3f}")
                cells.append(f"{mass:>12.4f}")
            except OpeningCoverageValidationError:
                cells.extend([f"{'coverage-invalid':>12}", f"{'-':>12}"])
        print(f"{depth:>12} {cells[0]} {cells[1]} {cells[2]:>18} {cells[3]:>18}")


# ----------------------------------------------------------------------------- flip

# Alternative BLACK replies at the opponent node DIRECTLY BELOW the fresh branch
# head (after 1.e4 e5 Nf3). These are what the head's subtree score averages over,
# so they -- not replies higher up -- set how much one admitted child moves it.
SIBLING_SANS = [
    ["e4", "e5", "Nf3", "Nf6", "Nxe5", "d6"],
    ["e4", "e5", "Nf3", "d6", "d4", "exd4"],
    ["e4", "e5", "Nf3", "f5", "Nxe5", "Qf6"],
    ["e4", "e5", "Nf3", "Qe7", "Bc4", "Nf6"],
]

FAIL_QUALITIES = (0.2, 0.5, 0.7)


def _flip_overlay(
    fresh: list[str],
    siblings: list[list[str]],
    sibling_sessions: int,
    continuation_sessions: int,
    fail_quality: float,
    second: bool,
) -> EvidenceOverlay:
    """The fail-then-strong overlay at the fresh branch head.

    A failed first visit leaves ``live_attempts = 1, live_passes = 0``, which does
    NOT admit the child. A strong second attempt takes ``live_attempts`` to 2 and
    admits it through the ``>= 2`` arm.

    ``continuation_sessions`` drills the fresh line BELOW the head. It is the axis
    that makes the admitted subtree's perfect MASS exceed 1: with the continuation
    unprepared, every node under the head is a user leaf, so P(admitted) == 1 at
    EVERY depth, sums' denominator is already (1 + gamma) and the two normalisations
    coincide algebraically. Depth alone therefore separates nothing.

    The head's own evidence is ASSIGNED (not accumulated) afterwards, session ids
    included, so the flip stays a clean 1 -> 2 attempt however the line was drilled.
    """
    ffens, fucis = _path(fresh)
    head = ffens[2]
    ov = _overlay(MATURE_SANS, fresh, continuation_sessions)
    for i, sib in enumerate(siblings):
        _lay(ov, sib, sibling_sessions, f"sib{i}")
    node = ov.nodes.setdefault(head, NodeEvidence(head))
    node.live_attempts = 2 if second else 1
    node.live_passes = 1 if second else 0
    node.live_fails = 1
    node.quality_sum = fail_quality + (STRONG_QUALITY if second else 0.0)
    node.quality_count = 2 if second else 1
    node.session_ids.clear()
    node.session_ids.update({"f-0"} | ({"f-1"} if second else set()))
    node.last_live_at = NOW - timedelta(days=1)
    child = ffens[3]
    edge = ov.edges.setdefault((head, child), EdgeEvidence(head, child, fucis[2]))
    edge.traversal_count = 2 if second else 1
    edge.session_ids = set(node.session_ids)
    edge.live_attempts = 2 if second else 1
    edge.live_passes = 1 if second else 0
    edge.quality_sum = node.quality_sum
    edge.quality_count = node.quality_count
    return ov


CONTINUATION_SESSIONS = 8


def _flip_points(
    fail_quality: float,
    continuation_sessions: int,
    max_depth: int,
    axes: Axes | None = None,
) -> list[dict]:
    """One grid point per (sibling arm, replies, depth), both normalisations measured.

    ``replies`` is how many book replies sit at the opponent node below the head:
    the fresh line's own continuation plus ``extra`` siblings. At ``replies == 1``
    there are no siblings, so the sibling-drilling arm is vacuous there and the point
    is labelled ``"none"`` rather than double-counted into both arms -- the
    distinction the "drilled siblings keep every ancestor delta positive" claim
    depends on.
    """
    axes = AXES if axes is None else axes
    reference = _config(axes=axes.reference)
    config = _config(axes=axes)
    points: list[dict] = []
    for extra in range(0, len(SIBLING_SANS) + 1):
        arms = (("none", 0),) if extra == 0 else (
            ("drilled 40x", MATURE_SESSIONS),
            ("undrilled", 0),
        )
        for arm, sibling_sessions in arms:
            for depth in range(2, max_depth + 1):
                fresh = FRESH_SANS[: 2 * depth]
                siblings = SIBLING_SANS[:extra]
                graph = _build_graph(MATURE_SANS, fresh, *siblings)
                mfens, _ = _path(MATURE_SANS)
                ffens, _ = _path(fresh)
                head = ffens[2]
                admitted = ffens[3]
                ancestors = [mfens[0], mfens[1], head]
                roots = _roots_for(ancestors + [admitted])
                before_ov = _flip_overlay(
                    fresh, siblings, sibling_sessions, continuation_sessions,
                    fail_quality, False,
                )
                after_ov = _flip_overlay(
                    fresh, siblings, sibling_sessions, continuation_sessions,
                    fail_quality, True,
                )
                try:
                    befores, deltas = {}, {}
                    for tag, cfg in (("sums", reference), ("sel", config)):
                        before = _prefold_rows(graph, before_ov, roots, ancestors, cfg)
                        after = _prefold_rows(graph, after_ov, roots, ancestors, cfg)
                        befores[tag] = [before[k] for k in ancestors]
                        deltas[tag] = [after[k] - before[k] for k in ancestors]
                    # The PERFECT MASS of the admitted subtree, read under "sums" --
                    # under "ratio" it is 1.0 by construction and identifies nothing.
                    mass = _perfect_mass(graph, after_ov, roots, admitted, reference)
                except OpeningCoverageValidationError:
                    continue
                points.append(
                    {
                        "arm": arm,
                        "replies": extra + 1,
                        "depth": depth,
                        "mass": mass,
                        "sums": deltas["sums"],
                        "sel": deltas["sel"],
                        "before": befores,
                    }
                )
    return points


ROW_NAMES = ("initial", "after 1.e4", "branch head")


def run_flip(max_depth: int = 5) -> None:
    """The one flip where the node ALREADY has a positive score, swept on THREE axes.

    Swept on fail QUALITY (0.2 ~ a 160cp blunder; 0.5/0.7 ~ a marginal 50-70cp fail
    under PASS_THRESHOLD=50, TAU_CP=100), on SIBLING DRILLING, and on whether the
    admitted CONTINUATION is prepared. All three matter:

    - with drilled siblings the ratio arm's ancestor deltas are positive at every
      fail quality, so the undrilled arm is the only shape that exercises the floor;
    - with the continuation unprepared the admitted subtree's perfect mass is 1 at
      every depth, where the two normalisations coincide ALGEBRAICALLY.

    The flipping (head) row is reported apart from the ancestor rows -- they are not
    one story -- and every point carries the admitted subtree's perfect mass, so the
    equality case is identifiable rather than inferred from a depth literal.
    """
    print(f"\nnormalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    print("delta = change in a row's pre-fold ratio at the flip")
    print(
        "P(admit) = the admitted subtree's PERFECT MASS under sums; "
        "P == 1 is the algebraic-equality case.\n"
    )
    sel = AXES.label
    for cont_label, cont_sessions in (
        ("continuation unprepared", 0),
        (f"continuation prepared ({CONTINUATION_SESSIONS}x)", CONTINUATION_SESSIONS),
    ):
        for fail_quality in FAIL_QUALITIES:
            points = _flip_points(fail_quality, cont_sessions, max_depth)
            head = f"{cont_label}, fail quality {fail_quality:g}"
            print(f"\n=== {head}")
            print("--- ANCESTOR rows")
            print(
                f"{'siblings':<12} {'replies':>8} {'depth':>6} {'row':>12} "
                f"{'P(admit)':>9} {'sums d':>9} {sel + ' d':>14}"
            )
            for point in points:
                for idx in (0, 1):
                    print(
                        f"{point['arm']:<12} {point['replies']:>8} {point['depth']:>6} "
                        f"{ROW_NAMES[idx]:>12} {point['mass']:>9.4f} "
                        f"{point['sums'][idx]:>9.3f} {point['sel'][idx]:>14.3f}"
                    )
            print("--- FLIPPING (head) row")
            print(
                f"{'siblings':<12} {'replies':>8} {'depth':>6} {'P(admit)':>9} "
                f"{'sums d':>9} {sel + ' d':>14}"
            )
            for point in points:
                print(
                    f"{point['arm']:<12} {point['replies']:>8} {point['depth']:>6} "
                    f"{point['mass']:>9.4f} {point['sums'][2]:>9.3f} "
                    f"{point['sel'][2]:>14.3f}"
                )
            _flip_summary(points, sel)


def _flip_summary(points: list[dict], sel: str) -> None:
    def worst(subset: list[dict], tag: str, idx: slice | int) -> float | None:
        values = [
            value
            for point in subset
            for value in (
                point[tag][idx] if isinstance(idx, slice) else [point[tag][idx]]
            )
        ]
        return min(values) if values else None

    for arm_label, subset in (
        ("drilled siblings", [p for p in points if p["arm"] == "drilled 40x"]),
        ("undrilled siblings", [p for p in points if p["arm"] == "undrilled"]),
        ("no siblings (replies=1)", [p for p in points if p["arm"] == "none"]),
    ):
        if not subset:
            continue
        print(
            f"  {arm_label:<24} worst ancestor: sums {worst(subset, 'sums', slice(0, 2)):+7.3f}"
            f"   {sel} {worst(subset, 'sel', slice(0, 2)):+7.3f}"
            f"   | worst head: sums {worst(subset, 'sums', 2):+7.3f}"
            f"   {sel} {worst(subset, 'sel', 2):+7.3f}"
        )
    equal = [p for p in points if abs(p["sel"][2] - p["sums"][2]) < 1e-9]
    unequal = [p for p in points if abs(p["sel"][2] - p["sums"][2]) >= 1e-9]
    print(
        f"  head equality: {len(equal)}/{len(points)} points; "
        f"all have P == 1: {all(abs(p['mass'] - 1.0) < 1e-9 for p in equal)}; "
        f"every unequal point has P > 1: "
        f"{all(p['mass'] > 1.0 + 1e-9 for p in unequal)}; "
        f"{sel} >= sums on every head row: "
        f"{all(p['sel'][2] >= p['sums'][2] - 1e-9 for p in points)}"
    )
    print(
        f"  {sel} >= sums on every ancestor row: "
        f"{all(p['sel'][i] >= p['sums'][i] - 1e-9 for p in points for i in (0, 1))}"
    )
    # A candidate can fix the sign by lowering the start or by enlarging the swing, so
    # each row shows its before-value and its largest gain beside its worst loss.
    for idx, row in enumerate(ROW_NAMES):
        cells = []
        for name, tag in (("sums", "sums"), (sel, "sel")):
            before = [point["before"][tag][idx] for point in points]
            delta = [point[tag][idx] for point in points]
            negative = sum(value < -1e-9 for value in delta)
            cells.append(
                f"{name} before {min(before):.3f}..{max(before):.3f} "
                f"d min {min(delta):+.3f} max {max(delta):+.3f} "
                f"negative {negative}/{len(delta)}"
            )
        print(f"  {row:<12} " + "   | ".join(cells))


# --------------------------------------------------------------- mix / admit / phase
#
# The shapes sweep/flip/mass structurally CANNOT produce: a user node with TWO
# prepared children ("fail-first" and "stop-then-meet, lone" are the exceptions, and
# have at most one). _build_graph lays paths and SIBLING_SANS adds opponent replies, so
# in every other mode each user node has at most one prepared child and the
# live_attempts + rho user weight mix is never exercised. These modes are also the
# only instrument for the frontier-expansion drag: the cohort capture is one frozen
# snapshot and measures EXPOSURE, never the decline along a drilling path.

# The established continuation off 1.e4 e5, drilled MATURE_SESSIONS times. MATURE_SANS
# (1.e4 c5) rides alongside so the root rows have a sibling branch carrying real mass.
MIX_BASE_SANS = ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6"]

# The SECOND move admitted at the 1.e4 e5 user node. The GRAPH always carries this
# line in full -- that is what makes the admitted subtree UNPREPARED rather than
# absent. A book line that simply stops is an opponent LEAF, which the scorer credits
# at 1.0, so a fixture whose new move ends the book measures the opposite of the
# frontier drag.
MIX_NEW_SANS = [
    "e4", "e5", "Bc4", "Nf6", "d3", "Bc5", "Nf3", "d6", "O-O", "Be6",
]

# Sibling BLACK replies to Bc4. Each carries the user's answer AND one more book reply,
# so meeting it leaves an unmet frontier exactly as MIX_NEW_SANS does. Ending these at
# the user's answer would make that answer an opponent LEAF credited at 1.0, and
# spreading effort over them would then look better than it is.
MIX_REPLY_SANS: tuple[tuple[str, ...], ...] = (
    ("e4", "e5", "Bc4", "Nc6", "Nf3", "Nf6"),
    ("e4", "e5", "Bc4", "Bc5", "Nf3", "d6"),
)

# Plies of a line through the new move itself (Bc4), and through the user's answer to
# the opponent's reply (Bc4 Nf6 d3).
NEW_MOVE_PLIES = 3
MEETS_REPLY_PLIES = 5


# The quality of the "fail-first" attempt: a MARGINAL fail. The node keeps a high score
# while nothing below it is prepared, so admitting the child on the next, correct attempt
# LOWERS the row under "ratio". A blunder-sized fail (0.2) hides that, because the
# correction then raises the node's own quality by more than the admission costs.
MIX_FAIL_QUALITY = 0.7


@dataclass(frozen=True)
class MixShape:
    """One way of drilling MIX_NEW_SANS at the mix node.

    ``drilled_plies``
        How many plies of MIX_NEW_SANS each drill plays; everything deeper stays in
        the book and unprepared. A tuple is a schedule by drill number: drill ``d``
        (from 1) plays ``schedule[min(d, len - 1)]`` plies, so entry 0 is never drilled
        and the last entry repeats. Drills ACCUMULATE, so a deeper late drill does not
        rewrite the earlier ones.
    ``book_plies``
        How many plies of MIX_NEW_SANS the GRAPH carries.
    ``graph_lines``
        Extra book lines, carried by the graph and never drilled.
    ``fail_first``
        Start from one FAILED attempt at the new move, with the established sibling
        left undrilled. The mix node then has evidence and NO prepared child at index
        0. No schedule reaches that state, because ``_lay`` records a pass with every
        attempt and one pass is enough to admit the child. The attempt fails at
        MIX_FAIL_QUALITY.
    ``lone_move``
        Leave the established sibling undrilled, so the new move is the node's ONLY
        prepared child from drill 1. Index 0 has no evidence at the mix node.
    """

    drilled_plies: int | tuple[int, ...]
    book_plies: int = len(MIX_NEW_SANS)
    graph_lines: tuple[tuple[str, ...], ...] = ()
    fail_first: bool = False
    lone_move: bool = False

    def plies_at(self, drill: int) -> int:
        if isinstance(self.drilled_plies, int):
            return self.drilled_plies
        return self.drilled_plies[min(drill, len(self.drilled_plies) - 1)]


# "new move only" prepares the single move Bc4; the 4-user-ply shape prepares
# Bc4/d3/Nf3/O-O and so pushes the prepared frontier four plies down. "book ends" is the
# negative control: it truncates the BOOK to the drilled move, so the admitted child is
# an opponent LEAF credited at 1.0 and the shape measures the opposite of the drag. It
# exists so a fixture that accidentally ends the book is recognisable rather than
# reassuring.
MIX_SHAPES: dict[str, MixShape] = {
    "new move only": MixShape(NEW_MOVE_PLIES),
    "new line (4 user plies)": MixShape(9),
    "new move, book ends": MixShape(NEW_MOVE_PLIES, book_plies=NEW_MOVE_PLIES),
    # Bc4 has three book replies and every drill meets the same one, so the admitted
    # child is PARTIALLY met. A binary "has it met anything" test does nothing here.
    "multi-reply": MixShape(MEETS_REPLY_PLIES, graph_lines=MIX_REPLY_SANS),
    # The same three replies, but eight drills stop at Bc4 before every later one meets
    # ...Nf6. Drill 9 takes the child from wholly unmet to partially met in one step,
    # which is where a threshold rule shows up as a cliff.
    "stop-then-meet": MixShape(
        (NEW_MOVE_PLIES,) * 9 + (MEETS_REPLY_PLIES,), graph_lines=MIX_REPLY_SANS
    ),
    # The same schedule at a node with one prepared move, the usual case in real games.
    # A mature sibling hides most of the cliff at drill 9; here nothing does.
    "stop-then-meet, lone": MixShape(
        (NEW_MOVE_PLIES,) * 9 + (MEETS_REPLY_PLIES,),
        graph_lines=MIX_REPLY_SANS,
        lone_move=True,
    ),
    "fail-first": MixShape(NEW_MOVE_PLIES, fail_first=True),
}

# Row index into the 1.e4 e5 path: 0 = initial, 1 = the opponent node after 1.e4,
# 2 = the MIX node itself (white to move; two prepared children, bar "fail-first" and
# "stop-then-meet, lone").
MIX_ROWS: tuple[tuple[str, int], ...] = (
    ("initial", 0),
    ("after 1.e4", 1),
    ("mix node (1.e4 e5)", 2),
)

MAX_MIX_DRILLS = 16


def _mix_graph(shape: MixShape) -> OpeningGraph:
    return _build_graph(
        MATURE_SANS,
        MIX_BASE_SANS,
        MIX_NEW_SANS[: shape.book_plies],
        *(list(line) for line in shape.graph_lines),
    )


def _lay_failed_last(
    overlay: EvidenceOverlay, sans: list[str], sessions: int, tag: str
) -> None:
    """Games that ended on a FAILED user move, the last of ``sans``."""
    reached = len(sans) - 1
    _lay(overlay, sans[:reached], sessions, tag)
    fens, ucis = _path(sans)
    parent, child = fens[reached], fens[reached + 1]
    session_ids = {f"{tag}-{i}" for i in range(sessions)}
    node = overlay.nodes.setdefault(parent, NodeEvidence(parent))
    node.live_attempts += sessions
    node.live_fails += sessions
    node.quality_sum += MIX_FAIL_QUALITY * sessions
    node.quality_count += sessions
    node.session_ids |= session_ids
    node.last_live_at = NOW - timedelta(days=1)
    edge = overlay.edges.setdefault(
        (parent, child), EdgeEvidence(parent, child, ucis[reached])
    )
    edge.traversal_count += sessions
    edge.session_ids |= session_ids
    edge.live_attempts += sessions
    edge.live_fails += sessions
    edge.quality_sum += MIX_FAIL_QUALITY * sessions
    edge.quality_count += sessions


def _mix_overlay(shape: MixShape, drills: int) -> EvidenceOverlay:
    """The evidence after ``drills`` strong drills of the new line."""
    specs = [(MATURE_SANS, MATURE_SESSIONS, "mature")]
    if not (shape.fail_first or shape.lone_move):
        specs.append((MIX_BASE_SANS, MATURE_SESSIONS, "base"))
    overlay = _build_overlay(specs)
    if shape.fail_first:
        # One game that reached the mix node and then FAILED the new move.
        _lay_failed_last(overlay, MIX_NEW_SANS[:NEW_MOVE_PLIES], 1, "fail")
    # One _lay per run of equally deep drills, each run under its own session tag.
    for i, (plies, run) in enumerate(
        groupby(shape.plies_at(drill) for drill in range(1, drills + 1))
    ):
        _lay(overlay, MIX_NEW_SANS[:plies], len(list(run)), f"new{i}")
    return overlay


def _mix_series(
    shape: MixShape, config: RootCalcConfig, max_drills: int
) -> dict[str, list[float]] | None:
    """Row series over drills 0..max_drills of the newly admitted line.

    Index 0 is the pre-admission state: the new line's user->opponent edge has no live
    evidence (or, under ``fail_first``, one failed attempt), so _prepared_children
    leaves it OUT of the weight set entirely. The mix node is then a single-child user
    node, or one with no prepared child under ``fail_first`` and ``lone_move`` (the
    latter with no evidence at the mix node at all). Index 1 is the ADMISSION step; every
    later index is the user drilling the admitted line CORRECTLY, at STRONG_QUALITY.
    """
    graph = _mix_graph(shape)
    bfens, _ = _path(MIX_BASE_SANS)
    rows = [bfens[idx] for _, idx in MIX_ROWS]
    roots = _roots_for(rows)
    series: dict[str, list[float]] = {key: [] for key in rows}
    for n in range(0, max_drills + 1):
        try:
            values = _prefold_rows(graph, _mix_overlay(shape, n), roots, rows, config)
        except OpeningCoverageValidationError:
            return None
        for key in rows:
            series[key].append(values[key])
    return series


def _mix_table(max_drills: int, admission_only: bool) -> None:
    reference = _config(axes=AXES.reference)
    config = _config()
    print(f"\nnormalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    header = (
        f"\n{'shape':<24} {'row':<20} {'admit step':>11} {'cumulative':>11} "
        f"{'negative':>9}   norm"
    )
    if admission_only:
        header = f"\n{'shape':<24} {'row':<20} {'admit step':>11}   norm"
    print(header)
    print("-" * (52 if admission_only else 82))
    bfens, _ = _path(MIX_BASE_SANS)
    for shape, spec in MIX_SHAPES.items():
        for tag, cfg in (("sums", reference), (AXES.label, config)):
            series = _mix_series(spec, cfg, max_drills)
            if series is None:
                print(f"{shape:<24} {'-':<20} coverage-invalid   {tag}")
                continue
            for name, idx in MIX_ROWS:
                values = series[bfens[idx]]
                admit = values[1] - values[0]
                if admission_only:
                    print(f"{shape:<24} {name:<20} {admit:>11.3f}   {tag}")
                    continue
                cumulative = values[max_drills] - values[1]
                negative = sum(
                    1
                    for n in range(2, max_drills + 1)
                    if values[n] - values[n - 1] < -1e-9
                )
                print(
                    f"{shape:<24} {name:<20} {admit:>11.3f} {cumulative:>11.3f} "
                    f"{negative:>4}/{max_drills - 1:<4}   {tag}"
                )
        print()


def run_mix(max_drills: int = MAX_MIX_DRILLS) -> None:
    """A user node that admits a new move, which is then drilled on its own.

    The new move is the node's SECOND prepared child, except under "fail-first" and
    "stop-then-meet, lone", where it is the first. ``admit step`` is its 0 -> 1
    admission. ``cumulative`` is the row's total movement over drills 1..max_drills --
    the user drilling the newly admitted line CORRECTLY the whole way -- and
    ``negative`` counts how many of those steps LOWERED the row. Under "ratio" the
    decline is not a one-step admission charge: every prepared ply lengthens the
    leaf-credit yardstick again while the perfect pass stays pinned at 1.0, so it
    continues for as long as the prepared frontier expands. That residual is owned by
    g-ratio-frontier-drag.
    """
    _mix_table(max_drills, admission_only=False)


def run_admit(max_drills: int = MAX_MIX_DRILLS) -> None:
    """The admission step ALONE: a well-drilled node admits a second child, or under
    "fail-first" a node with one failed attempt admits its first, or under
    "stop-then-meet, lone" an unplayed node does.

    A test pinning only this step would let the sustained drift through -- see
    :func:`run_phase` for the instrument that measures it.
    """
    _mix_table(max_drills, admission_only=True)


def run_phase(max_drills: int = MAX_MIX_DRILLS) -> None:
    """Per-step AND cumulative decline while the newly admitted line is drilled.

    This is the only instrument for the frontier-expansion drag, and the source of
    the known-limit band pinned by test_opening_rootcalc's cumulative-drag test. The
    band is written FROM this mode's output, never guessed: the per-step contribution
    is bounded by lambda * w_new, but the cumulative path is not.
    """
    reference = _config(axes=AXES.reference)
    config = _config()
    print(f"\nnormalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    bfens, _ = _path(MIX_BASE_SANS)
    for shape, spec in MIX_SHAPES.items():
        sums_series = _mix_series(spec, reference, max_drills)
        sel_series = _mix_series(spec, config, max_drills)
        if sums_series is None or sel_series is None:
            print(f"\n{shape}: coverage-invalid")
            continue
        for name, idx in MIX_ROWS:
            sums = sums_series[bfens[idx]]
            sel = sel_series[bfens[idx]]
            print(f"\n{shape} -- row {name}")
            print(
                f"{'drills':>7} {'sums':>9} {'sums d':>9} "
                f"{AXES.label:>12} {AXES.label + ' d':>14}"
            )
            print("-" * 56)
            for n in range(0, max_drills + 1):
                ds = "" if n == 0 else f"{sums[n] - sums[n - 1]:>9.3f}"
                dr = "" if n == 0 else f"{sel[n] - sel[n - 1]:>14.3f}"
                print(f"{n:>7} {sums[n]:>9.3f} {ds:>9} {sel[n]:>12.3f} {dr:>14}")
            neg = sum(
                1
                for n in range(2, max_drills + 1)
                if sel[n] - sel[n - 1] < -1e-9
            )
            print(
                f"  admission (0->1):   sums {sums[1] - sums[0]:+.3f}   "
                f"{AXES.label} {sel[1] - sel[0]:+.3f}"
            )
            print(
                f"  CUMULATIVE (1->{max_drills}): sums {sums[max_drills] - sums[1]:+.3f} "
                f"({sums[1]:.3f} -> {sums[max_drills]:.3f})   "
                f"{AXES.label} {sel[max_drills] - sel[1]:+.3f} "
                f"({sel[1]:.3f} -> {sel[max_drills]:.3f})"
            )
            print(f"  negative steps under {AXES.label}: {neg}/{max_drills - 1}")


# -------------------------------------------------------------------------- breadth

# The three replies to Bc4 that effort is spent on, the narrow choice first.
BREADTH_LINES: tuple[tuple[str, ...], ...] = (tuple(MIX_NEW_SANS), *MIX_REPLY_SANS)
BREADTH_EFFORTS = (3, 24)

# Whether the established sibling at the mix node is drilled. "lone child" leaves the
# node with ONE prepared child, where any credit factor that multiplies that child
# cancels out of numerator and denominator alike; "mature sibling" gives it two.
BREADTH_SHAPES: dict[str, bool] = {"lone child": False, "mature sibling": True}


def _breadth_overlay(mature_sibling: bool, drills: tuple[int, ...]) -> EvidenceOverlay:
    """``drills[i]`` strong drills of reply ``i``, each through the user's answer."""
    specs = [(MATURE_SANS, MATURE_SESSIONS, "mature")]
    if mature_sibling:
        specs.append((MIX_BASE_SANS, MATURE_SESSIONS, "base"))
    specs += [
        (list(line[:MEETS_REPLY_PLIES]), count, f"reply{i}")
        for i, (line, count) in enumerate(zip(BREADTH_LINES, drills, strict=True))
    ]
    return _build_overlay(specs)


def _breadth_graph() -> OpeningGraph:
    return _build_graph(MATURE_SANS, MIX_BASE_SANS, *map(list, BREADTH_LINES))


def _breadth_points(config: RootCalcConfig) -> list[dict]:
    """The mix-node row for equal effort spent on ONE reply and on all of them."""
    graph = _breadth_graph()
    row = _path(MIX_BASE_SANS)[0][2]
    roots = _roots_for([row])
    replies = len(BREADTH_LINES)
    points: list[dict] = []
    for shape, mature_sibling in BREADTH_SHAPES.items():
        for effort in BREADTH_EFFORTS:
            each, left_over = divmod(effort, replies)
            if left_over:
                raise ValueError(f"effort {effort} does not split over {replies} replies")
            narrow, broad = (
                _prefold_rows(
                    graph, _breadth_overlay(mature_sibling, drills), roots, [row], config
                )[row]
                for drills in ((effort,) + (0,) * (replies - 1), (each,) * replies)
            )
            points.append(
                {"shape": shape, "effort": effort, "narrow": narrow, "broad": broad}
            )
    return points


def run_breadth() -> None:
    """EQUAL total effort, spent narrow (one reply) or broad (every reply).

    ``broad - narrow`` is what the score pays for covering a new reply instead of
    repeating a known one. Negative means repetition wins.
    """
    print(f"\nnormalisation: {AXES.description}   coverage_fold: {AXES.coverage_fold}")
    print("row = mix node (1.e4 e5); Bc4 has three book replies")
    print(
        f"\n{'shape':<16} {'drills':>7} {'all on one':>11} {'spread':>9} "
        f"{'broad-narrow':>13}   norm"
    )
    print("-" * 70)
    reference = _breadth_points(_config(axes=AXES.reference))
    selected = _breadth_points(_config())
    for pair in zip(reference, selected, strict=True):
        for tag, point in zip(("sums", AXES.label), pair, strict=True):
            print(
                f"{point['shape']:<16} {point['effort']:>7} {point['narrow']:>11.3f} "
                f"{point['broad']:>9.3f} {point['broad'] - point['narrow']:>+13.3f}   {tag}"
            )


# ----------------------------------------------------------------------------- fold

# 3 is served; the others show the trade.
VISIT_KS = (None, 1.0, 2.0, 3.0, 5.0, 8.0)
# A mature 1.e4 e5 2.Nf3 line, then drills of something never played: a new opponent
# reply, a new user move at either user-turn row, a user move the shipped book does not
# continue, or a user move outside the book.
FOLD_DRILL_SANS = SIBLING_SANS[0]
FOLD_DRILLS = {
    "new reply 2...": FOLD_DRILL_SANS,
    "new move 2.Bc4": ["e4", "e5", "Bc4", "Nf6", "d3", "Nc6", "Nf3", "Bc5"],
    "new move 1.d4": ["d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7"],
    "dead end 2.a3": ["e4", "e5", "a3"],
    "off-book 2.g4": ["e4", "e5", "g4", "d5"],
}
FOLD_ROWS = {"start (user)": 0, "1.e4 (opponent)": 1, "1.e4 e5 (user)": 2}


def _fold_config(visit_k: float | None, axes: Axes | None = None) -> RootCalcConfig:
    """The probed axes with the served user-turn square-root fold turned ON."""
    return replace(
        _config(axes=axes), report_fold_p=0.5, report_fold_visit_k=visit_k
    )


def _fold_runs(
    drills: int,
    axes: Axes | None = None,
    drill_sans: list[str] = FOLD_DRILL_SANS,
    *,
    rows: dict[str, int] = FOLD_ROWS,
    shipped_book: bool = False,
) -> dict[float | None, list[dict[str, tuple[float, float, float, float]]]]:
    """``k -> per drill count, row -> (reported, pre-fold, multiplier, Coverage)``.

    The small book holds only the lines named here, so every one of them can reach full
    coverage and dead ends weigh as much as real lines. ``shipped_book`` is slower and is
    the one to read magnitudes from.
    """
    fens, _ = _path(FRESH_SANS)
    options: dict = {}
    if shipped_book:
        from scripts import calibrate_opening_scores_v2 as cal

        graph = cal.get_opening_graph()
        options["routing_snapshot"] = cal.load_strict_densified_edges(graph)
        options["seeds"] = [fens[min(rows.values())]]
    else:
        book = [sans for name, sans in FOLD_DRILLS.items() if "off-book" not in name]
        graph = _build_graph(MATURE_SANS, FRESH_SANS, *SIBLING_SANS, *book)
    roots = _roots_for([fens[ply] for ply in rows.values()])
    config = _fold_config(None, axes)
    runs: dict = {visit_k: [] for visit_k in VISIT_KS}
    for drill in range(drills + 1):
        overlay = _build_overlay(
            [(FRESH_SANS, MATURE_SESSIONS, "base"), (drill_sans, drill, "drill")]
        )
        # The ramp moves only the multiplier, so one calculator serves every k.
        calc = _SharedCalculator(
            "white", graph, overlay, roots, config, NOW, debug=True, **options
        )
        for visit_k, points in runs.items():
            point = {}
            for row, ply in rows.items():
                _, _, coverage, _ = calc._direct_metrics(fens[ply])
                debug = calc.debug_nodes[_normalized(fens[ply])]
                multiplier = debug.report_fold_multiplier
                if visit_k is not None and active_color(fens[ply]) == "white":
                    multiplier = (
                        calc._fold_coverage_fraction(fens[ply], visit_k=visit_k)
                        ** config.report_fold_p
                    )
                quality = debug.pre_fold_quality
                point[row] = (quality * multiplier, quality, multiplier, coverage)
            points.append(point)
    return runs


def run_fold(drills: int = 6) -> None:
    """What one drill moves through the report fold, binary visit bit vs ramp.

    ``d(reported) = M0*dQ + Q0*dM + dQ*dM`` for pre-fold quality Q and multiplier M, so
    the three parts are the quality credit, the fold credit and their interaction, and
    they sum to the total exactly. Runs on the shipped book and takes about a minute.
    """
    other = AXES if AXES.branch_norm == "ratio" else replace(AXES, branch_norm="ratio")
    for axes in (AXES.reference, other):
        print(f"\nnormalisation: {axes.description}   coverage_fold: {axes.coverage_fold}")
        print(
            f"{'drill':<15} {'row':<16} {'k':>6} {'before':>8} {'drill 1':>8} "
            f"{'total':>8} {'quality':>8} {'fold':>8} {'inter':>8}"
            "   fold step per drill, 1.."
        )
        print("-" * 134)
        for name, sans in FOLD_DRILLS.items():
            runs = _fold_runs(drills, axes, sans, shipped_book=True)
            for row, ply in FOLD_ROWS.items():
                if _path(FRESH_SANS)[0][ply] not in _path(sans)[0]:
                    continue
                if ply == 1 and sans is not FOLD_DRILL_SANS:
                    continue  # never folded; one drill is enough to show it
                for visit_k, run in runs.items():
                    points = [point[row] for point in run]
                    (before, q0, m0, _), (after, q1, m1, _) = points[:2]
                    steps = " ".join(
                        f"{q * (m_next - m):+7.3f}"
                        for (_, q, m, _), (_, _, m_next, _) in zip(points, points[1:])
                    )
                    print(
                        f"{name:<15} {row:<16} "
                        f"{'binary' if visit_k is None else f'{visit_k:g}':>6} "
                        f"{before:>8.3f} {after:>8.3f} {after - before:>+8.3f} "
                        f"{m0 * (q1 - q0):>+8.3f} {q0 * (m1 - m0):>+8.3f} "
                        f"{(q1 - q0) * (m1 - m0):>+8.3f}   {steps}"
                    )


ANCHOR_SESSIONS = (1, 3, 10)


def _anchor_overlay(
    color: str, edges: tuple[tuple[str, str, str], ...], sessions: int
) -> EvidenceOverlay:
    """Play an anchor's evidence tree ``sessions`` times per leaf, root to leaf.

    A position near the root is therefore met by every session that passes through it,
    as in real play, while a leaf is met by its own ``sessions`` only.
    """
    incoming = {child: (parent, uci) for parent, uci, child in edges}
    parents = {parent for parent, _, _ in edges}
    overlay = EvidenceOverlay(0, color)
    for leaf in incoming.keys() - parents:
        ids = {f"{leaf}#{i}" for i in range(sessions)}
        child = leaf
        while child in incoming:
            parent, uci = incoming[child]
            edge = overlay.edges.setdefault(
                (parent, child), EdgeEvidence(parent, child, uci)
            )
            edge.traversal_count += sessions
            edge.session_ids |= ids
            child = parent
    return overlay


def _anchor_drops(
    visit_ks: tuple[float, ...], names: tuple[str, ...] | None = None
) -> list[tuple[str, int, float, dict[float, float]]]:
    """How far the ramp lowers each public anchor's USER-turn row.

    Each entry is ``(anchor, sessions per leaf, displayed Coverage, k -> fraction of the
    reported score lost)``. The ramp only moves the multiplier, so the loss is
    ``1 - ramped multiplier / binary multiplier`` whatever the pre-fold quality is. It is
    negative where the best-covered route beats the average the binary fold reads.
    """
    from scripts import calibrate_opening_scores_v2 as cal

    config = RootCalcConfig()
    graph = cal.get_opening_graph()
    routing = cal.load_strict_densified_edges(graph)
    cases = [
        (name, count, graph, _anchor_overlay(color, edges, count), root, color, routing)
        for name, (root, color, edges) in cal._coverage_anchor_inputs(
            graph, routing
        ).items()
        for count in ANCHOR_SESSIONS
        if names is None or name in names
    ]
    if names is None or "user14" in names:
        # Its own 60/40/20 sessions, on its own small book.
        small, black, _, _, root, _ = cal._user14_scenario()
        cases.append(("user14", 20, small, black, root, "black", None))
    rows = []
    for name, count, book, overlay, root, color, snapshot in cases:
        extra = {} if snapshot is None else {"routing_snapshot": snapshot}
        calc = _SharedCalculator(
            color, book, overlay, _roots_for([root]), config, NOW, seeds=[root], **extra
        )
        coverage = calc._coverage_fraction(root)
        lost = {}
        for k in visit_ks:
            ramped = calc._fold_coverage_fraction(root, visit_k=k)
            lost[k] = 1.0 - (ramped / coverage) ** config.report_fold_p
        rows.append((name, count, coverage, lost))
    return rows


def run_anchors() -> None:
    visit_ks = tuple(k for k in VISIT_KS if k is not None)
    print("\nshare of the reported user-turn score lost to the ramp, by k")
    print(
        f"{'anchor':<14} {'per leaf':>8} {'Coverage':>9} "
        + " ".join(f"{f'k={k:g}':>7}" for k in visit_ks)
    )
    print("-" * 74)
    for name, count, coverage, lost in _anchor_drops(visit_ks):
        print(
            f"{name:<14} {count:>8} {100 * coverage:>9.2f} "
            + " ".join(f"{-100 * lost[k]:>+6.1f}%" for k in visit_ks)
        )


# ------------------------------------------------------------------------ past-book

# The Petrov Millennium Attack: the shipped book ends after 5.Bd3.
BOOK_END_SANS = ["e4", "e5", "Nf3", "Nf6", "Nxe5", "d6", "Nf3", "Nxe4", "Bd3"]
PAST_BOOK_ROWS = {"book ends (5.Bd3)": 9, "after 3.Nxe5": 5}
_USUAL = [*BOOK_END_SANS, "d5", "O-O"]
_NEW_REPLY = [*BOOK_END_SANS, "Nc5", "O-O"]
_FURTHER = ["Be7", "Re1"]
_TRANSPOSED = [*BOOK_END_SANS, "Be7", "O-O"]
# 20 earlier bad games that reached the position after 5.Bd3 Be7 by another move order.
_OTHER_ORDER = [*BOOK_END_SANS[:7], "Be7", "Bd3", "Nxe4"]
_OTHER_ORDER_GAMES = {
    "bad by another order": [*_OTHER_ORDER, "h4"],
    "same move, bad by order": [*_OTHER_ORDER, "O-O"],
}
# What the earlier games played, then what each game after them plays, at what quality.
PAST_BOOK_SHAPES = {
    "new reply": (_USUAL, _NEW_REPLY, 1.0),
    "same line, further": (_USUAL, [*_USUAL, *_FURTHER], 1.0),
    "new reply, both further": ([*_USUAL, *_FURTHER], [*_NEW_REPLY, *_FURTHER], 1.0),
    "new reply, played badly": (_USUAL, _NEW_REPLY, 0.2),
    # See _OTHER_ORDER_GAMES: what was bad there is another move, or the same one.
    "bad by another order": (_USUAL, _TRANSPOSED, 1.0),
    "same move, bad by order": (_USUAL, _TRANSPOSED, 1.0),
    # The earlier games stopped where the book does.
    "finished, then on": (BOOK_END_SANS, _USUAL, 1.0),
    "finished, then badly": (BOOK_END_SANS, _USUAL, 0.2),
}
PAST_BOOK_CAPS = (5.0, 10.0, 20.0, 1000.0)


def pooled_config(cap: float) -> RootCalcConfig:
    return RootCalcConfig(past_book_replies="pooled", past_book_finished_cap=cap)


def uniform_config() -> RootCalcConfig:
    """What sm-v2-7 served past the book, on the other served axes."""
    return RootCalcConfig(past_book_replies="uniform", past_book_finished_cap=None)


def past_book_series(
    shape: str, earlier: int, later: int, config: RootCalcConfig
) -> list[dict[str, float]]:
    """Reported rows after ``earlier`` games and after each of ``later`` more, on the
    shipped book. The book-end row shows only once a game has gone past it."""
    from app.opening_graph import get_opening_graph

    base, extra, quality = PAST_BOOK_SHAPES[shape]
    fens, _ = _path(BOOK_END_SANS)
    series = []
    for games in range(later + 1):
        overlay = EvidenceOverlay(1, "white")
        _lay(overlay, base, earlier, "earlier", 1.0)
        if shape in _OTHER_ORDER_GAMES:
            _lay(overlay, _OTHER_ORDER_GAMES[shape], 20, "other", 0.2)
        _lay(overlay, extra, games, "later", quality)
        calc = _SharedCalculator(
            "white",
            get_opening_graph(),
            overlay,
            _roots_for([fens[ply] for ply in PAST_BOOK_ROWS.values()]),
            config,
            NOW,
            seeds=[fens[min(PAST_BOOK_ROWS.values())]],
        )
        series.append(
            {row: calc._direct_metrics(fens[ply])[0] for row, ply in PAST_BOOK_ROWS.items()}
        )
    return series


def run_past_book(later: int = 10) -> None:
    """Games that go on after the book has ended, one after the other."""
    print(f"served axes, shipped book: reported score before, then after 1..{later} later games")
    configs = {"uniform": uniform_config()}
    configs |= {f"pooled/{cap:g}": pooled_config(cap) for cap in PAST_BOOK_CAPS}
    for shape in PAST_BOOK_SHAPES:
        for earlier in (10, 40):
            for name, config in configs.items():
                series = past_book_series(shape, earlier, later, config)
                for row in PAST_BOOK_ROWS:
                    scores = " ".join(f"{point[row]:5.1f}" for point in series)
                    print(f"{shape:<24} {earlier:>3} {name:<11} {row:<18} {scores}")


MODES = {
    "sweep": run_sweep,
    "mass": run_mass,
    "flip": run_flip,
    "mix": run_mix,
    "admit": run_admit,
    "phase": run_phase,
    "breadth": run_breadth,
    "fold": run_fold,
    "anchors": run_anchors,
    "past-book": run_past_book,
}


def main(argv: list[str] | None = None) -> None:
    global AXES
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=sorted(MODES), nargs="?", default="sweep")
    parser.add_argument(
        "--branch-norm",
        choices=sorted(BRANCH_NORM_MODES),
        default="sums",
        help="score-channel normalisation (default: 'sums', which sm-v2-6 served)",
    )
    parser.add_argument(
        "--branch-share",
        type=float,
        default=None,
        help=(
            "lambda, the continuation share under --branch-norm ratio; omit for the "
            "inherited gamma/(1+gamma)"
        ),
    )
    parser.add_argument(
        "--coverage-fold",
        choices=sorted(COVERAGE_FOLD_MODES),
        default="gate",
        help="readiness gate at opponent nodes ('off' is the ceiling of any C3 design)",
    )
    parser.add_argument(
        "--frontier-credit",
        choices=sorted(FRONTIER_CREDIT_MODES),
        default="charge",
        help="how an unmet continuation is scored; needs --branch-norm ratio",
    )
    parser.add_argument(
        "--frontier-unprepared-credit",
        type=float,
        default=None,
        help="continuation credit in [0, 1) for --frontier-credit unprepared_charged",
    )
    parser.add_argument(
        "--readiness-ramp",
        choices=sorted(READINESS_RAMP_MODES),
        default="step",
        help="0/1 readiness gate, or a ramp over sessions; needs --branch-norm ratio",
    )
    parser.add_argument(
        "--readiness-ramp-k",
        type=float,
        default=None,
        help="sessions scale of 1 - exp(-n / k) for --readiness-ramp sessions",
    )
    parser.add_argument(
        "--past-book-replies",
        choices=sorted(PAST_BOOK_REPLY_MODES),
        default="uniform",
        help="how replies the book does not list are scored; needs --branch-norm ratio",
    )
    parser.add_argument(
        "--past-book-finished-cap",
        type=float,
        default=None,
        help="how many games that ended at the position count, under --past-book-replies pooled",
    )
    args = parser.parse_args(argv)
    if args.branch_share is not None and args.branch_norm != "ratio":
        parser.error("--branch-share is inert under --branch-norm sums")
    axes = Axes(
        branch_norm=args.branch_norm,
        branch_share=args.branch_share,
        coverage_fold=args.coverage_fold,
        frontier_credit=args.frontier_credit,
        frontier_unprepared_credit=args.frontier_unprepared_credit,
        readiness_ramp=args.readiness_ramp,
        readiness_ramp_k=args.readiness_ramp_k,
        past_book_replies=args.past_book_replies,
        past_book_finished_cap=args.past_book_finished_cap,
    )
    try:
        _config(axes=axes)
    except (TypeError, ValueError) as error:
        parser.error(str(error))
    AXES = axes
    MODES[args.mode]()


if __name__ == "__main__":
    main()
