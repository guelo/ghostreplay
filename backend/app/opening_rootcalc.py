from __future__ import annotations

import hashlib
import math
from collections import deque
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from functools import lru_cache
from typing import Literal, NamedTuple

from app.fen import active_color, normalize_fen
from app.game_phase import is_middlegame_position
from app.opening_evidence import (
    PASS_THRESHOLD,
    EdgeEvidence,
    EvidenceOverlay,
    observed_off_book_fens,
)
from app.opening_graph import OpeningGraph, OpeningGraphNode
from app.opening_quality import quality_from_eval_delta
from app.opening_roots import OpeningRoot, OpeningRoots
from app.opening_transposition_artifact import (
    DensificationError,
    DensifiedEdges,
    EMPTY_DENSIFIED_EDGES,
    coverage_structural_edge_is_eligible,
    longest_path_depths,
)


# Standard chess initial position (normalized 4-field FEN). This is the graph
# root_fen and the key under which the synthetic whole-repertoire hero row is
# persisted/served.
SYNTHETIC_INITIAL_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq -"
SYNTHETIC_ROOT_NAME = "Repertoire"
SYNTHETIC_ROOT_FAMILY = "__repertoire__"

# Recognised RootCalcConfig.coverage_fold modes (g-zc3p Part 2). "off" is the
# ungated comparison mode; "gate" is the calibrated 0/1 local-coverage gate
# alone at opponent nodes; "gate_x_cov" additionally multiplies by the child
# coverage channel (the double-counting arm kept only for the calibration grid).
COVERAGE_FOLD_MODES = frozenset({"off", "gate", "gate_x_cov"})

# Recognised RootCalcConfig.branch_norm modes (g-branch-ratio-norm). "sums" is the
# historical normalisation: every node's score channel is an un-normalised MASS and
# the ratio to perfect is formed once, at the root. A reply's influence is then
# proportional to its perfect-score mass, so deepening a branch makes it vote louder
# and can lower an ancestor with no change in how anything is played. "ratio"
# divides each user non-leaf by its own perfect value, making every node's score
# channel a ratio in [0, 1] whose perfect pass is exactly 1.0; a reply's influence is
# then its weight alone. "ratio" is served; "sums" is kept as the sm-v2-6 comparator.
BRANCH_NORM_MODES = frozenset({"sums", "ratio"})

# How a user position is scored while its continuation is not met yet
# (g-frontier-axes). A user LEAF is credited as if its continuation were perfect, so
# preparing a first or second move charges the position for replies nobody has played.
#   - "charge": that historical behaviour.
#   - "neutral": the continuation is the mean over MET replies only.
#   - "unprepared_charged": a position whose book continues but that has no prepared
#     move is charged up front, down to frontier_unprepared_credit of its continuation.
#     The lower that credit, the less preparing the first move costs; near 1 it is
#     still a loss.
# "unprepared_charged" is served, at credit 0.0.
FRONTIER_CREDIT_MODES = frozenset({"charge", "neutral", "unprepared_charged"})

# How the readiness gate at opponent nodes opens (g-frontier-axes). "step" is the 0/1
# gate; "sessions" (served) ramps an open gate over the distinct sessions behind the reply.
READINESS_RAMP_MODES = frozenset({"step", "sessions"})

# How an opponent position is scored where the book lists no reply (g-past-book-drag).
#   - "uniform": every reply met so far gets an equal share, and the first one replaces
#     the full credit of a finished line. Served up to sm-v2-7.
#   - "pooled" (served): the evidence behind all the replies is scored together, and a
#     game that ended at the position after a sound move counts as one clean observation,
#     up to past_book_finished_cap of them (see _past_book_score).
PAST_BOOK_REPLY_MODES = frozenset({"uniform", "pooled"})

# Report-fold configuration surface (g-report-cfg-fp, Phase 1a.1). The identity
# values (report_fold_p=0.0, report_fold_scope="all", report_self_term="keep")
# remain available for historical comparison and keep their pre-Phase-1
# fingerprint (see root_calc_config_fingerprint). The served default folds user-turn
# rows only, by the square root of a session-ramped coverage operand.
#
#   - report_fold_scope: which turns the report-time coverage fold applies to.
#     "all" folds both turns; "user" folds only user-turn rows (g-report-fold-score).
#     Inert while report_fold_p == 0 (the fold is off, so scope selects nothing).
#   - report_self_term: the orthogonal pre-fold quality choice. "keep" is today's
#     behaviour; "drop_user" is the B1 self-term arm (g-drop-user-score), which
#     applies even at report_fold_p == 0.
REPORT_FOLD_SCOPES = frozenset({"all", "user"})
REPORT_SELF_TERM_MODES = frozenset({"keep", "drop_user"})

# Weighted coverage is mathematically bounded to [0, 1], but repeated float
# normalization/accumulation can land a fully covered row a few ULP outside that
# interval. Accept only representational drift at the report-fold boundary; values
# beyond this tolerance still fail closed before a fractional power is evaluated.
_REPORT_FOLD_COVERAGE_EPSILON = 1e-9

# Quality of a move that loses just enough to fail, for moves with no pass or fail.
_PASSING_QUALITY = quality_from_eval_delta(PASS_THRESHOLD)

# Effective report-time self-term actually applied to a REPORTED row, distinct
# from the RootCalcConfig.report_self_term *request* vocabulary (the two-value
# REPORT_SELF_TERM_MODES above). It is the truthful debug/API observation of which
# arm scored the row, not a config knob:
#   - "keep":          the ordinary aggregate node ratio scored the row — either
#                      report_self_term="keep", or a drop_user OPPONENT-turn row
#                      (whose self-term is the opponent's, not the user's).
#   - "drop_user":     the child-only ratio actually fired (a qualifying user-turn
#                      row under drop_user: nonempty prepared children, positive
#                      child perfect denominator).
#   - "keep_fallback": a drop_user USER-turn row that could not take the child-only
#                      ratio — a user leaf, an empty prepared-child set, a
#                      non-positive child perfect denominator, or under
#                      frontier_credit="neutral" no reply met yet — so it fell back to
#                      the ordinary node ratio. Numerically identical to "keep", but
#                      reported distinctly so the fallback is visible.
ReportSelfTermEffective = Literal["keep", "drop_user", "keep_fallback"]
CoverageValidationCause = Literal["opportunity_invariant", "report_fold_bounds"]
CoverageFailurePolicy = Literal["raise", "isolate_rows"]

# Report-scorer contract id. A report-scorer semantic change that is NOT already
# captured by a RootCalcConfig field (config changes move
# root_calc_config_fingerprint on their own) MUST bump BOTH this id and
# SCORE_MODEL_VERSION (app.opening_cache) to force a full recompute. Adding the
# report-stage behavior above is config-captured, so this stays at v1.
REPORT_SCORER_CONTRACT_ID = "report-fold-v1"


@dataclass(frozen=True, slots=True)
class _CoverageFailure:
    """Immutable in-process detail for one coverage validation failure.

    The calculator's negative memo stores this value rather than an exception, so
    repeated ancestor/root/position reports do not retain traceback frames. Raw
    operands remain available to a debugger, but never enter the rendered error or
    the aggregate telemetry exported by the durable batch path.
    """

    cause: CoverageValidationCause
    normalized_fen: str
    earned: float | None = None
    available: float | None = None
    coverage: float | None = None


class OpeningCoverageValidationError(ValueError):
    """Narrow, privacy-safe failure for materially invalid derived coverage."""

    def __init__(self, failure: _CoverageFailure) -> None:
        self.cause = failure.cause
        self.normalized_fen = failure.normalized_fen
        self.earned = failure.earned
        self.available = failure.available
        self.coverage = failure.coverage
        self.failure = failure
        super().__init__(f"opening coverage validation failed cause={failure.cause}")


@dataclass(frozen=True, slots=True)
class RowIsolationSummary:
    """Privacy-safe aggregate outcome for one full-batch score calculation."""

    outcome: Literal["clean", "quarantined"]
    omitted_root_row_count: int
    omitted_position_row_count: int
    opportunity_invariant_count: int
    report_fold_bounds_count: int

    def __post_init__(self) -> None:
        counts = (
            self.omitted_root_row_count,
            self.omitted_position_row_count,
            self.opportunity_invariant_count,
            self.report_fold_bounds_count,
        )
        if any(count < 0 for count in counts):
            raise ValueError("row-isolation counts must be non-negative")
        omitted = self.omitted_root_row_count + self.omitted_position_row_count
        causes = self.opportunity_invariant_count + self.report_fold_bounds_count
        expected_outcome = "quarantined" if omitted else "clean"
        if causes != omitted:
            raise ValueError("row-isolation cause counts must equal omitted row count")
        if self.outcome != expected_outcome:
            raise ValueError(
                f"row-isolation outcome must be {expected_outcome!r} for {omitted} omissions"
            )


@dataclass
class RowIsolationTelemetry:
    """Mutable calculator out-param; only :meth:`snapshot` crosses the boundary."""

    omitted_root_row_count: int = 0
    omitted_position_row_count: int = 0
    opportunity_invariant_count: int = 0
    report_fold_bounds_count: int = 0

    def _record(self, error: OpeningCoverageValidationError) -> None:
        if error.cause == "opportunity_invariant":
            self.opportunity_invariant_count += 1
        else:
            self.report_fold_bounds_count += 1

    def record_root(self, error: OpeningCoverageValidationError) -> None:
        self.omitted_root_row_count += 1
        self._record(error)

    def record_position(self, error: OpeningCoverageValidationError) -> None:
        self.omitted_position_row_count += 1
        self._record(error)

    def snapshot(self) -> RowIsolationSummary:
        omitted = self.omitted_root_row_count + self.omitted_position_row_count
        return RowIsolationSummary(
            outcome="quarantined" if omitted else "clean",
            omitted_root_row_count=self.omitted_root_row_count,
            omitted_position_row_count=self.omitted_position_row_count,
            opportunity_invariant_count=self.opportunity_invariant_count,
            report_fold_bounds_count=self.report_fold_bounds_count,
        )


def _row_isolation_collector(
    failure_policy: CoverageFailurePolicy,
    row_isolation: RowIsolationTelemetry | None,
) -> RowIsolationTelemetry | None:
    """Resolve explicit isolation policy without relying on runtime assertions."""

    if failure_policy == "raise":
        return None
    if failure_policy == "isolate_rows":
        return row_isolation or RowIsolationTelemetry()
    raise ValueError(f"unknown coverage failure policy {failure_policy!r}")


@dataclass
class CalcTelemetry:
    """Optional calibration out-param for :func:`compute_all_root_scores`.

    Mutated in place; never read by scoring, so it has no behavioural effect. The
    recursion-bound proof relies on reporting key classes separately: ``_metrics``
    is keyed ``(fen, perfect)`` (see :class:`_SharedCalculator`), so the natural and
    perfect passes are counted apart rather than conflated into one ~2x number.

    - ``named_root_count``: named roots in the registry snapshot.
    - ``actual_key_count`` / ``perfect_key_count``: distinct memoized ``_calc``
      keys for the natural (``perfect=False``) and idealized (``perfect=True``)
      passes; each scales with unique reachable normalized FENs, not named roots.
    - ``calculation_misses``: total memo misses across both passes.
    - ``raw_middlegame_root_count``: named roots whose own board satisfies
      ``is_middlegame_position``. This does **not** imply the root is unscored: a
      raw-middlegame board can still have a scored subtree via observed off-book
      moves (see ``_structural_children``).
    - ``unscored_root_count``: named roots absent from the scored result set,
      either because no quality observation is reachable or because validation
      quarantined the row. ``quarantined_root_row_count`` identifies the latter
      subset. Both remain separate from the raw middlegame count.
    """

    named_root_count: int = 0
    actual_key_count: int = 0
    perfect_key_count: int = 0
    calculation_misses: int = 0
    raw_middlegame_root_count: int = 0
    unscored_root_count: int = 0
    quarantined_root_row_count: int = 0


def _canonical_real(name: str, value: object) -> float:
    """``value`` as a finite float, so 1 and 1.0 share one fingerprint."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number or None; got {value!r}")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be finite; got out-of-range int") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite; got {result!r}")
    return result


@dataclass(frozen=True)
class RootCalcConfig:
    alpha: float = 1.0
    beta: float = 2.0
    rho: float = 1.0
    gamma: float = 0.8
    lambda_review: float = 0.5
    k_evidence: float = 5.0
    half_life_days: float = 45.0
    coverage_live_threshold: int = 1
    # Independent geometric decay for visited-node breadth.  This is selected
    # from committed-book synthetic anchors; it is intentionally not ``gamma``.
    coverage_depth_decay: float = 0.79
    # Readiness folds (g-zc3p/g-xnv7). The calibrated defaults make the displayed
    # score read as an earned readiness number.
    #   - lcb_z: strictness of the lower-confidence bound on mastery. 1.0 is the
    #     calibrated mild LCB; 0.0 reproduces the plain Beta-posterior mean.
    #   - coverage_fold: how the opponent-branch score credit is gated by local
    #     coverage. "off" == ungated comparison mode; "gate" == the 0/1 gate alone;
    #     "gate_x_cov" == the double-counting gate*child_cov arm kept only so the
    #     grid can confirm the double-count empirically (see _calc).
    lcb_z: float = 1.0
    coverage_fold: str = "gate"
    # Report-stage axes (see REPORT_FOLD_SCOPES / REPORT_SELF_TERM_MODES).
    # The served model folds only user-turn reported rows, by the square root of the
    # fold operand (see report_fold_visit_k), preserving opponent-turn rows already
    # governed by the recursive coverage gate. The historical p=0 identity remains
    # fingerprint-compatible with sm-v2-3.
    report_fold_p: float = 0.5
    report_fold_scope: str = "user"
    report_self_term: str = "keep"
    # Score-channel normalisation (g-branch-ratio-norm; see BRANCH_NORM_MODES).
    #   - branch_norm: "sums" == the historical ratio-of-sums taken at the root;
    #     "ratio" == per-node normalisation, where every node's score channel is
    #     already a ratio and a reply's influence is its weight alone.
    #   - branch_share: lambda, the share of a user non-leaf's score carried by its
    #     continuation (the remaining 1 - lambda is the node's own mastery). ``None``
    #     inherits gamma / (1 + gamma), which makes "ratio" the exact per-node
    #     rewrite of "sums" at the same depth sensitivity. It is the SCORE channel's
    #     own parameter precisely so the grid can move depth sensitivity without
    #     touching gamma, which also drives the served weighted_depth field.
    #     INERT under "sums" (rejected there; see __post_init__).
    # A "sums" config must also spell frontier_credit="charge" and
    # readiness_ramp="step", with their companions None: the served defaults of both
    # need "ratio".
    branch_norm: str = "ratio"
    branch_share: float | None = None
    # Visit credit read by the report fold ONLY (g-report-fold-ramp). ``None`` == the
    # binary visit bit the displayed Coverage uses, so the fold reads Coverage itself.
    # A positive k ramps each position's credit over the n distinct sessions that
    # reached it, ``1 - exp(-n / k)``, and reads the user's best-covered route instead
    # of the average of their moves, so no session can lower the fold (see
    # ``_fold_coverage_fraction``). Displayed Coverage stays binary either way.
    # Inert while report_fold_p == 0.
    report_fold_visit_k: float | None = 3.0
    # Frontier credit and readiness ramp (g-frontier-axes; see FRONTIER_CREDIT_MODES /
    # READINESS_RAMP_MODES). Any mode but "charge" / "step" needs branch_norm="ratio".
    #   - frontier_unprepared_credit: the share of its continuation an unprepared
    #     position keeps, in [0, 1). Required under "unprepared_charged" only.
    #   - readiness_ramp_k: sessions scale of ``1 - exp(-n / k)``. Required under
    #     "sessions" only. It counts sessions over a whole subtree, unlike
    #     report_fold_visit_k, which counts them per position.
    frontier_credit: str = "unprepared_charged"
    frontier_unprepared_credit: float | None = 0.0
    readiness_ramp: str = "sessions"
    readiness_ramp_k: float | None = 1.0
    # Scoring of opponent positions the book lists no reply for (g-past-book-drag; see
    # PAST_BOOK_REPLY_MODES). "pooled" needs branch_norm="ratio" and a cap on how many
    # games that ended at the position count, so a config with any mode it does not
    # support has to spell "uniform" and no cap.
    past_book_replies: str = "pooled"
    past_book_finished_cap: float | None = 10.0

    @property
    def branch_lambda(self) -> float:
        """Continuation share used by the "ratio" score channel.

        ``branch_share`` when set, else the gamma-derived share ``gamma / (1 + gamma)``
        that makes "ratio" the exact per-node rewrite of "sums". ``None`` is the
        load-bearing "omitted" spelling — the only path to the inherited share — so it
        is canonical and never replaced by its own float value (see __post_init__).
        """
        if self.branch_share is not None:
            return self.branch_share
        return self.gamma / (1.0 + self.gamma)

    def __post_init__(self) -> None:
        # Fail fast on a bad mode rather than letting the _calc opponent branch
        # silently treat an unknown value as "gate": the CLI validates its grid, but
        # any direct caller (e.g. a later bead flipping the default) must too.
        if self.coverage_fold not in COVERAGE_FOLD_MODES:
            raise ValueError(
                f"coverage_fold must be one of {sorted(COVERAGE_FOLD_MODES)}; "
                f"got {self.coverage_fold!r}"
            )
        # report_fold_p is a non-negative, finite real exponent. bool is a real int
        # in Python, but never a valid exponent here, so reject it BEFORE the
        # int→float canonicalization would silently accept True as 1.0.
        p = self.report_fold_p
        if isinstance(p, bool):
            raise TypeError(f"report_fold_p must be a real number, not bool; got {p!r}")
        if not isinstance(p, (int, float)):
            raise TypeError(
                f"report_fold_p must be a real number; got {type(p).__name__}"
            )
        if isinstance(p, int):
            # Canonicalize accepted ints to float so 0 and 0.0 (or 1 and 1.0) share
            # one fingerprint and one behavioural identity. An int too large to
            # represent (e.g. ±10**400) overflows the float conversion — surface it
            # as the promised finiteness ValueError (either sign), not a raw
            # OverflowError.
            try:
                p = float(p)
            except OverflowError:
                raise ValueError(
                    f"report_fold_p must be finite; got out-of-range int {p!r}"
                ) from None
            object.__setattr__(self, "report_fold_p", p)
        if not math.isfinite(p):
            raise ValueError(f"report_fold_p must be finite; got {p!r}")
        if p < 0.0:
            raise ValueError(f"report_fold_p must be >= 0; got {p!r}")
        if self.report_fold_scope not in REPORT_FOLD_SCOPES:
            raise ValueError(
                f"report_fold_scope must be one of {sorted(REPORT_FOLD_SCOPES)}; "
                f"got {self.report_fold_scope!r}"
            )
        if self.report_self_term not in REPORT_SELF_TERM_MODES:
            raise ValueError(
                f"report_self_term must be one of {sorted(REPORT_SELF_TERM_MODES)}; "
                f"got {self.report_self_term!r}"
            )
        decay = self.coverage_depth_decay
        if isinstance(decay, bool):
            raise TypeError(
                "coverage_depth_decay must be a real number, not bool; "
                f"got {decay!r}"
            )
        if not isinstance(decay, (int, float)):
            raise TypeError(
                "coverage_depth_decay must be a real number; "
                f"got {type(decay).__name__}"
            )
        try:
            canonical_decay = float(decay)
        except OverflowError:
            raise ValueError(
                "coverage_depth_decay must be finite; "
                f"got out-of-range int {decay!r}"
            ) from None
        if not math.isfinite(canonical_decay):
            raise ValueError(
                f"coverage_depth_decay must be finite; got {canonical_decay!r}"
            )
        if not 0.0 <= canonical_decay < 1.0:
            raise ValueError(
                "coverage_depth_decay must satisfy 0 <= decay < 1; "
                f"got {canonical_decay!r}"
            )
        object.__setattr__(self, "coverage_depth_decay", canonical_decay)
        # branch_norm / branch_share (g-branch-ratio-norm). Same fail-fast shape as
        # coverage_fold: an unknown mode must not silently read as "sums".
        if self.branch_norm not in BRANCH_NORM_MODES:
            raise ValueError(
                f"branch_norm must be one of {sorted(BRANCH_NORM_MODES)}; "
                f"got {self.branch_norm!r}"
            )
        share = self.branch_share
        if share is not None:
            if isinstance(share, bool):
                raise TypeError(
                    f"branch_share must be a real number or None, not bool; got {share!r}"
                )
            if not isinstance(share, (int, float)):
                raise TypeError(
                    "branch_share must be a real number or None; "
                    f"got {type(share).__name__}"
                )
            try:
                share = float(share)
            except OverflowError:
                raise ValueError(
                    f"branch_share must be finite; got out-of-range int {self.branch_share!r}"
                ) from None
            if not math.isfinite(share):
                raise ValueError(f"branch_share must be finite; got {share!r}")
            if not 0.0 <= share <= 1.0:
                raise ValueError(
                    f"branch_share must satisfy 0 <= share <= 1; got {share!r}"
                )
            if self.branch_norm == "sums":
                # lambda is INERT under "sums" — the sums arm reads gamma, never the
                # share. Reject rather than drop it: a silently-ignored value looks
                # swept but is not, and it would otherwise give two fingerprints, two
                # grid cells and two behaviour keys for byte-identical scores.
                raise ValueError(
                    "branch_share is inert under branch_norm='sums'; pass "
                    f"branch_norm='ratio' or leave branch_share=None (got {share!r})"
                )
            # An explicit share equal to the inherited gamma/(1+gamma) is behaviourally
            # identical to omitting it, so collapse the duplicate spelling to the
            # canonical None (the pattern coverage_depth_decay uses above).
            if share == self.gamma / (1.0 + self.gamma):
                share = None
            object.__setattr__(self, "branch_share", share)
        visit_k = self.report_fold_visit_k
        if visit_k is not None:
            if isinstance(visit_k, bool) or not isinstance(visit_k, (int, float)):
                raise TypeError(
                    "report_fold_visit_k must be a real number or None; "
                    f"got {visit_k!r}"
                )
            try:
                visit_k = float(visit_k)
            except OverflowError:
                raise ValueError(
                    "report_fold_visit_k must be finite; got out-of-range int"
                ) from None
            if not math.isfinite(visit_k) or visit_k <= 0.0:
                raise ValueError(
                    f"report_fold_visit_k must be finite and > 0; got {visit_k!r}"
                )
            object.__setattr__(self, "report_fold_visit_k", visit_k)
        self._validate_frontier_axes()

    def _validate_frontier_axes(self) -> None:
        for name, modes, identity, inert_when_ungated in (
            ("frontier_credit", FRONTIER_CREDIT_MODES, "charge", "neutral"),
            ("readiness_ramp", READINESS_RAMP_MODES, "step", "sessions"),
        ):
            mode = getattr(self, name)
            if mode not in modes:
                raise ValueError(f"{name} must be one of {sorted(modes)}; got {mode!r}")
            if mode != identity and self.branch_norm != "ratio":
                raise ValueError(
                    f"{name}={mode!r} is only supported with branch_norm='ratio'"
                )
            if mode == inert_when_ungated and self.coverage_fold == "off":
                # Every reply is credited in full there, so this would be a second
                # fingerprint for byte-identical scores.
                raise ValueError(
                    f"{name}={mode!r} is inert under coverage_fold='off'; "
                    f"use {name}={identity!r}"
                )

        credit = self.frontier_unprepared_credit
        if credit is not None:
            # "+ 0.0" folds -0.0 into 0.0, so the two share one fingerprint.
            credit = _canonical_real("frontier_unprepared_credit", credit) + 0.0
            object.__setattr__(self, "frontier_unprepared_credit", credit)
        if self.frontier_credit != "unprepared_charged":
            if credit is not None:
                raise ValueError(
                    "frontier_unprepared_credit is only read under "
                    f"frontier_credit='unprepared_charged'; got {credit!r}"
                )
        elif credit is None:
            raise ValueError(
                "frontier_credit='unprepared_charged' needs frontier_unprepared_credit"
            )
        elif credit == 1.0:
            raise ValueError(
                "frontier_unprepared_credit=1.0 charges nothing; "
                "use frontier_credit='charge'"
            )
        elif not 0.0 <= credit < 1.0:
            raise ValueError(
                "frontier_unprepared_credit must satisfy 0 <= credit < 1; "
                f"got {credit!r}"
            )

        ramp_k = self.readiness_ramp_k
        if ramp_k is not None:
            ramp_k = _canonical_real("readiness_ramp_k", ramp_k)
            object.__setattr__(self, "readiness_ramp_k", ramp_k)
        if self.readiness_ramp != "sessions":
            if ramp_k is not None:
                raise ValueError(
                    "readiness_ramp_k is only read under readiness_ramp='sessions'; "
                    f"got {ramp_k!r}"
                )
        elif ramp_k is None:
            raise ValueError("readiness_ramp='sessions' needs readiness_ramp_k")
        elif ramp_k <= 0.0:
            raise ValueError(f"readiness_ramp_k must be > 0; got {ramp_k!r}")

        if self.past_book_replies not in PAST_BOOK_REPLY_MODES:
            raise ValueError(
                f"past_book_replies must be one of {sorted(PAST_BOOK_REPLY_MODES)}; "
                f"got {self.past_book_replies!r}"
            )
        # The other three modes read each reply's own credit, which pooling replaces.
        if self.past_book_replies == "pooled" and (
            self.branch_norm != "ratio"
            or self.frontier_credit == "neutral"
            or self.coverage_fold == "gate_x_cov"
        ):
            raise ValueError(
                "past_book_replies='pooled' is not supported with branch_norm='sums', "
                "frontier_credit='neutral' or coverage_fold='gate_x_cov'"
            )
        cap = self.past_book_finished_cap
        if cap is not None:
            cap = _canonical_real("past_book_finished_cap", cap)
            object.__setattr__(self, "past_book_finished_cap", cap)
        if (cap is not None) != (self.past_book_replies == "pooled"):
            raise ValueError(
                "past_book_finished_cap must be set exactly when "
                f"past_book_replies='pooled'; got {cap!r}"
            )
        if cap is not None and cap < 0.0:
            raise ValueError(f"past_book_finished_cap must be >= 0; got {cap!r}")


# The report-fold axes are appended to the fingerprint payload ONLY when active, so
# a config at their identity defaults hashes byte-identically to the pre-Phase-1
# payload (the legacy fields alone). See _report_fold_fingerprint_tokens.
_COMPATIBILITY_FIELD_NAMES = (
    "coverage_depth_decay",
    "report_fold_p",
    "report_fold_scope",
    "report_self_term",
    "branch_norm",
    "branch_share",
    "report_fold_visit_k",
    "frontier_credit",
    "frontier_unprepared_credit",
    "readiness_ramp",
    "readiness_ramp_k",
    "past_book_replies",
    "past_book_finished_cap",
)


def _report_fold_fingerprint_tokens(config: RootCalcConfig) -> list[str]:
    """Behaviourally-canonical fingerprint tokens for the report-fold axes.

    Returns an empty list at the identity (so the payload is byte-unchanged) and
    only the tokens that actually alter scoring otherwise:

    - ``report_fold_p``: signed zero is canonicalized to +0.0 (a -0.0 exponent folds
      nothing, exactly like +0.0), so it is omitted; a positive p is emitted.
    - ``report_fold_scope``: emitted ONLY when p is active. With p == 0 the fold is
      off, so the scope selects nothing and is inert — two configs differing only in
      scope at p == 0 must share a fingerprint.
    - ``report_self_term``: an orthogonal pre-fold quality choice that applies even
      at p == 0, so it is emitted whenever it is not the ``"keep"`` identity.
    - ``branch_norm`` / ``branch_share``: appended after those, in that order, so every
      earlier non-identity fingerprint (including the sm-v2-6 one at
      report_fold_p=0.5) stays byte-stable. ``branch_norm`` is emitted when it is
      not the ``"sums"`` identity. ``branch_share`` is emitted ONLY under ``"ratio"``
      and only when not ``None`` — the same inert-axis rule report_fold_scope obeys at
      p == 0. RootCalcConfig.__post_init__ already rejects a share under ``"sums"``
      and canonicalizes the gamma-derived duplicate to ``None``, so both conditions
      are unreachable by construction here; they remain as the defensive statement of
      the invariant.
    - ``report_fold_visit_k``: emitted only when it is set AND p is active, since a
      fold that is off reads no visit credit.
    - ``frontier_credit`` / ``frontier_unprepared_credit`` / ``readiness_ramp`` /
      ``readiness_ramp_k``: appended next, in that order, each when it is not its
      historical identity ("charge" / None / "step" / None), which is no longer the
      class default. __post_init__ already rejects every inert combination of them.
    - ``past_book_replies`` / ``past_book_finished_cap``: appended LAST, when the mode is
      not ``"uniform"``, which is no longer the class default.
    """
    tokens: list[str] = []
    if config.coverage_depth_decay != RootCalcConfig.coverage_depth_decay:
        tokens.append(f"coverage_depth_decay={config.coverage_depth_decay!r}")
    p = config.report_fold_p
    # p == 0 (including -0.0, since -0.0 == 0.0) leaves the fold off, so BOTH p and
    # the now-inert scope are omitted — signed/plain zero and any scope collapse to
    # one fingerprint. A positive p is active: emit it and its scope.
    if p != 0.0:
        tokens.append(f"report_fold_p={p!r}")
        tokens.append(f"report_fold_scope={config.report_fold_scope!r}")
    if config.report_self_term != "keep":
        tokens.append(f"report_self_term={config.report_self_term!r}")
    if config.branch_norm != "sums":
        tokens.append(f"branch_norm={config.branch_norm!r}")
        if config.branch_share is not None:
            tokens.append(f"branch_share={config.branch_share!r}")
    if p != 0.0 and config.report_fold_visit_k is not None:
        tokens.append(f"report_fold_visit_k={config.report_fold_visit_k!r}")
    if config.frontier_credit != "charge":
        tokens.append(f"frontier_credit={config.frontier_credit!r}")
    if config.frontier_unprepared_credit is not None:
        tokens.append(
            f"frontier_unprepared_credit={config.frontier_unprepared_credit!r}"
        )
    if config.readiness_ramp != "step":
        tokens.append(f"readiness_ramp={config.readiness_ramp!r}")
    if config.readiness_ramp_k is not None:
        tokens.append(f"readiness_ramp_k={config.readiness_ramp_k!r}")
    if config.past_book_replies != "uniform":
        tokens.append(f"past_book_replies={config.past_book_replies!r}")
        tokens.append(f"past_book_finished_cap={config.past_book_finished_cap!r}")
    return tokens


def root_calc_config_fingerprint(config: RootCalcConfig | None = None) -> str:
    """Return a stable fingerprint for the active root scoring configuration.

    Rejects every non-RootCalcConfig argument (including falsy values and a raw
    GridCell) with ``TypeError`` via an explicit ``None`` branch — a GridCell must be
    routed through its ``.config`` (the calibration script's ``_cfg_fp`` is the sole
    sanctioned router), never fingerprinted directly. The report-fold axes are
    canonicalized so the historical identity keeps its pre-Phase-1 fingerprint (see
    :func:`_report_fold_fingerprint_tokens`).
    """
    if config is None:
        config = RootCalcConfig()
    elif not isinstance(config, RootCalcConfig):
        raise TypeError(
            "root_calc_config_fingerprint requires a RootCalcConfig or None; got "
            f"{type(config).__name__}"
        )
    legacy = [
        f"{config_field.name}={getattr(config, config_field.name)!r}"
        for config_field in fields(config)
        if config_field.name not in _COMPATIBILITY_FIELD_NAMES
    ]
    payload = "|".join(legacy + _report_fold_fingerprint_tokens(config))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class NodeDebug:
    fen: str
    is_user_turn: bool
    in_book: bool
    is_extension_node: bool
    p_n: float
    c_n: float
    sample_conf: float
    freshness: float
    evidence_total: float
    days_since_last_touch: float
    last_touch_at: datetime | None
    live_attempts: int
    live_passes: int
    review_attempts: int
    prepared_children: list[str]
    weights: dict[str, float]
    subtree_live_attempts: int
    subtree_review_attempts: int
    # Historical debug/API field name. This is the score-readiness evidence gate,
    # not the sm-v2-6 visited-node Coverage definition.
    covered_locally: bool
    raw_score: float
    raw_confidence: float
    raw_coverage: float
    raw_depth: float
    is_leaf: bool
    # Report-stage observability (g-report-debug-api). NULL until this FEN is
    # REPORTED as its own row in :meth:`_SharedCalculator._direct_metrics`; a FEN
    # only ever visited as a descendant during ``_calc`` (never reported) keeps all
    # four null. Back-filled idempotently on the shared, mutable per-FEN object, so a
    # descendant later reported as its own row becomes non-null through the earlier
    # RootScore snapshots that hold the same object (the shared-object contract).
    #   - pre_fold_quality: the 0..100 base actually selected by
    #     keep/drop_user/keep_fallback, BEFORE the coverage fold.
    #   - reported_score: pre_fold_quality * report_fold_multiplier — the final
    #     opening_score returned for the row.
    #   - report_fold_multiplier: bounded_coverage_fraction ** report_fold_p for an
    #     active, in-scope row, after an epsilon-tolerant bounds check and [0, 1]
    #     clamp; 1.0 for a dormant fold or an out-of-scope row. The fraction is the
    #     displayed Coverage unless report_fold_visit_k ramps the visit credit.
    #   - report_self_term_effective: which self-term arm scored the row (see
    #     :data:`ReportSelfTermEffective`).
    pre_fold_quality: float | None = None
    reported_score: float | None = None
    report_fold_multiplier: float | None = None
    report_self_term_effective: ReportSelfTermEffective | None = None


@dataclass(frozen=True)
class BranchSummary:
    opening_key: str
    opening_name: str
    value: float


@dataclass(frozen=True)
class RootScore:
    opening_key: str
    opening_name: str
    opening_family: str
    player_color: str
    opening_score: float
    confidence: float
    coverage: float
    weighted_depth: float
    sample_size: int
    game_count: int
    last_practiced_at: datetime | None
    strongest_branch: BranchSummary | None
    weakest_branch: BranchSummary | None
    underexposed_branch: BranchSummary | None
    computed_at: datetime
    debug_nodes: list[NodeDebug]


@dataclass(frozen=True)
class PositionScore:
    """One direct position-score read-model row (see ``OpeningPositionScore``).

    ``normalized_fen`` is the normalized 4-field FEN identity. ``in_book`` marks a
    reference ``OpeningGraph`` position; a row with ``in_book`` false is a connected
    observed off-book node. ``has_evidence`` is the no-data gate: when false the four
    metric values are ``None`` and the counts are zero, because no mastery evidence
    exists at or below the FEN. The metrics, when present, come from the same
    formulas as :meth:`_SharedCalculator._base_root_score`.
    """

    normalized_fen: str
    player_color: str
    in_book: bool
    has_evidence: bool
    opening_score: float | None
    confidence: float | None
    coverage: float | None
    weighted_depth: float | None
    sample_size: int
    game_count: int
    last_practiced_at: datetime | None
    computed_at: datetime


@dataclass
class PositionCalcTelemetry:
    """Optional out-param for :meth:`_SharedCalculator.compute_position_scores`.

    Mutated in place, never read by scoring. Lets the batch builder log row-volume
    drift if user evidence grows beyond the spike's measured range (~15.5k book
    nodes + observed edges). Before validation quarantine,
    ``scoreable_position_count + observed_off_book_row_count`` minus overlap (an
    off-book FEN that is itself scoreable is counted under both classes but
    persisted once) is the candidate row count. ``persisted_row_count`` excludes
    ``quarantined_position_row_count`` from those unique candidates.
    """

    domain_count: int = 0
    scoreable_position_count: int = 0
    observed_off_book_row_count: int = 0
    persisted_row_count: int = 0
    metric_key_count: int = 0
    quarantined_position_row_count: int = 0


def _normalized(fen: str) -> str:
    if len(fen.split()) == 4:
        return fen
    return normalize_fen(fen)


def _synthetic_initial_root() -> OpeningRoot:
    """Build the synthetic whole-repertoire root anchored at the initial position."""
    return OpeningRoot(
        opening_key=SYNTHETIC_INITIAL_FEN,
        opening_name=SYNTHETIC_ROOT_NAME,
        opening_family=SYNTHETIC_ROOT_FAMILY,
        eco=None,
        depth=0,
        parent_keys=frozenset(),
        child_keys=frozenset(),
    )


def _raw_middlegame_root_count(named_roots: list[OpeningRoot]) -> int:
    """Count named roots whose own board satisfies the middlegame predicate.

    Structural (depends only on the registry, not on evidence), so it is safe to
    compute on the early-return path. Distinct from the unscored-root count: a
    raw-middlegame root may still be scored via observed off-book children.
    """
    return sum(
        1 for root in named_roots if is_middlegame_position(_normalized(root.opening_key))
    )


def _iter_named_roots(roots: OpeningRoots) -> list[OpeningRoot]:
    result: list[OpeningRoot] = []
    seen: set[str] = set()
    for family in roots.get_families():
        for root in roots.get_family(family):
            if root.opening_key not in seen:
                seen.add(root.opening_key)
                result.append(root)
    return result


# One way to continue from a position in the ramped fold: settled ``(earned, available)``
# plus the weighted children whose own route still depends on the row being scored.
_FoldOption = tuple[float, float, tuple[tuple[float, str], ...]]


class _FoldNode(NamedTuple):
    """One position compiled for :meth:`_SharedCalculator._fold_coverage_fraction`."""

    credit: float
    options: tuple[_FoldOption, ...]
    # Inclusive ``(earned, available)`` when nothing at or below it is a choice.
    settled: tuple[float, float] | None
    # Inclusive ``available`` of the bare book from here on, whatever has been played.
    book_size: float


def _session_ramp(sessions: float, k: float) -> float:
    """``1 - exp(-n / k)``: the credit for n distinct sessions."""
    return -math.expm1(-sessions / k)


@dataclass(frozen=True, slots=True)
class _BookIndex:
    """What a calculator needs from the opening book alone.

    Nothing here depends on a player, a colour or a config, so every calculator over the
    same frozen graph and routing snapshot shares one. The two child maps start empty and
    calculators add each book position the first time one reaches it. Any calculator
    would add the same value, so concurrent runs need no lock. Only positions in the book
    are added, which bounds the maps by the book's size.
    """

    nodes: dict[str, OpeningGraphNode]
    routing_children: dict[str, frozenset[str]]
    reference_children: dict[str, tuple[str, ...]]
    coverage_children: dict[str, tuple[str, ...]]


def _build_book_index(
    graph: OpeningGraph, routing_snapshot: DensifiedEdges
) -> _BookIndex:
    _validate_routing_forward_potential(graph, routing_snapshot)
    routing_children: dict[str, set[str]] = {}
    for raw_parent, _uci, raw_child in routing_snapshot.edges:
        routing_children.setdefault(_normalized(raw_parent), set()).add(
            _normalized(raw_child)
        )
    return _BookIndex(
        nodes={_normalized(fen): node for fen, node in graph._nodes.items()},
        routing_children={
            parent: frozenset(children)
            for parent, children in routing_children.items()
        },
        reference_children={},
        coverage_children={},
    )


# One entry, because production scores one graph with one routing snapshot. Both are
# compared by identity. A snapshot that fails validation raises, so it is never kept.
_shared_book_index = lru_cache(maxsize=1)(_build_book_index)


def _book_index(graph: OpeningGraph, routing_snapshot: DensifiedEdges) -> _BookIndex:
    """The shared index, or a private one while the graph can still change."""
    build = _shared_book_index if graph.is_frozen else _build_book_index
    return build(graph, routing_snapshot)


def _validate_routing_forward_potential(
    graph: OpeningGraph, routing_snapshot: DensifiedEdges
) -> None:
    """Fail closed unless every routing edge moves forward in the base DAG.

    Base edges define ``longest_path_depths`` and therefore already increase
    that potential by construction. Strict artifact loading validates routing
    edges too, but validating here as well keeps direct immutable snapshots
    fail-closed without scanning and phase-parsing every base edge.
    """

    if not routing_snapshot.edges:
        return
    depths = longest_path_depths(graph)
    for raw_parent, _uci, raw_child in routing_snapshot.edges:
        parent = _normalized(raw_parent)
        child = _normalized(raw_child)
        if parent not in depths or child not in depths:
            raise DensificationError(
                "coverage routing edge references a position outside the graph"
            )
        if depths[child] <= depths[parent]:
            raise DensificationError(
                "coverage routing edge does not strictly increase the "
                "graph longest-path potential"
            )


class _SharedCalculator:
    def __init__(
        self,
        player_color: str,
        graph: OpeningGraph,
        overlay: EvidenceOverlay,
        roots: OpeningRoots,
        config: RootCalcConfig,
        now: datetime,
        debug: bool = False,
        seeds: list[str] | None = None,
        routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
    ) -> None:
        self.player_color = player_color
        self.graph = graph
        self.overlay = overlay
        self.roots = roots
        self.config = config
        self.now = now
        self.debug = debug
        self.routing_snapshot = routing_snapshot
        self._book = _book_index(graph, routing_snapshot)

        self._overlay_nodes = {
            _normalized(fen): evidence for fen, evidence in overlay.nodes.items()
        }
        self._overlay_edges = {
            (_normalized(parent), _normalized(child)): evidence
            for (parent, child), evidence in overlay.edges.items()
        }
        self._observed_children: dict[str, set[str]] = {}
        for parent, child in self._overlay_edges:
            self._observed_children.setdefault(parent, set()).add(child)
        self._traversed_children: dict[str, set[str]] = {}
        self._visited_nodes: set[str] = set()
        for (parent, child), evidence in self._overlay_edges.items():
            if evidence.traversal_count <= 0:
                continue
            self._traversed_children.setdefault(parent, set()).add(child)
            self._visited_nodes.update((parent, child))

        self._structural_cache: dict[str, tuple[str, ...]] = {}
        self._reachable_cache: dict[str, set[str]] = {}
        self._coverage_totals_cache: dict[str, tuple[int, int]] = {}
        self._middlegame_cache: dict[str, bool] = {}
        self._weights_cache: dict[str, dict[str, float]] = {}
        self._coverage_selected_cache: dict[str, tuple[str, ...]] = {}
        self._coverage_off_book_cache: dict[str, tuple[str, ...]] = {}
        self._coverage_weights_cache: dict[str, dict[str, float]] = {}
        self._coverage_masses: dict[str, tuple[float, float]] = {}
        self._fold_nodes: dict[str, _FoldNode | None] = {}
        self._visit_session_counts: dict[str, int] | None = None
        self._coverage_failures: dict[str, _CoverageFailure] = {}
        self._coverage_active: set[str] = set()
        self._coverage_reachable_cache: dict[str, set[str]] = {}
        self._score_reachable_cache: dict[str, set[str]] = {}
        self._metrics: dict[tuple[str, bool], tuple[float, float, float, float]] = {}
        self._credited_denominators: dict[str, float] = {}
        self._subtree_session_counts: dict[str, int] = {}
        # Natural-pass score of a user position divided by its mastery, for "pooled".
        self._continuations: dict[str, float] = {}
        self._edges_into: dict[str, list[EdgeEvidence]] | None = None
        if config.readiness_ramp == "sessions":
            self._require_node_sessions()
        self.debug_nodes: dict[str, NodeDebug] = {}
        self.calculation_misses = 0

        named_keys = [_normalized(root.opening_key) for root in _iter_named_roots(roots)]
        start_seeds = seeds or [graph.root_fen, *named_keys]
        self._domain = self._enumerate_domain(start_seeds)
        self._structural_parents = self._build_structural_parents()
        self._mastery_ancestors = self._ancestors_of(
            {
                fen
                for fen, evidence in self._overlay_nodes.items()
                if evidence.quality_count > 0
            }
        )
        self._ghost_ancestors = self._ancestors_of(
            {
                fen
                for fen, evidence in self._overlay_nodes.items()
                if evidence.is_ghost_target
            }
        )
        self._precut_weights = {
            fen: self._base_weights(fen, self._structural_children(fen))
            for fen in self._domain
        }
        self._scc_index, self._scc_order = self._build_scc_cut(
            self._precut_weights
        )

    def _is_middlegame(self, fen: str) -> bool:
        if fen not in self._middlegame_cache:
            self._middlegame_cache[fen] = is_middlegame_position(fen)
        return self._middlegame_cache[fen]

    def _structural_children(self, fen: str) -> tuple[str, ...]:
        fen = _normalized(fen)
        cached = self._structural_cache.get(fen)
        if cached is not None:
            return cached

        children = set(self._observed_children.get(fen, ()))
        children.update(self._reference_children(fen))
        result = tuple(sorted(children))
        self._structural_cache[fen] = result
        return result

    def _reference_children(self, fen: str) -> tuple[str, ...]:
        fen = _normalized(fen)
        cached = self._book.reference_children.get(fen)
        if cached is not None:
            return cached
        node = self._book.nodes.get(fen)
        if node is None:
            return ()

        children: set[str] = set()
        for raw_child in node.children.values():
            child = _normalized(raw_child)
            if not self._is_middlegame(child):
                children.add(child)

        result = tuple(sorted(children))
        self._book.reference_children[fen] = result
        return result

    def _enumerate_domain(self, seeds: list[str]) -> set[str]:
        visited: set[str] = set()
        stack = [_normalized(seed) for seed in seeds]
        while stack:
            fen = stack.pop()
            if fen in visited:
                continue
            visited.add(fen)
            stack.extend(self._structural_children(fen))
        return visited

    def _get_reachable(self, fen: str) -> set[str]:
        fen = _normalized(fen)
        cached = self._reachable_cache.get(fen)
        if cached is not None:
            return cached
        reachable = self._enumerate_domain([fen])
        self._reachable_cache[fen] = reachable
        return reachable

    def _build_structural_parents(self) -> dict[str, set[str]]:
        parents: dict[str, set[str]] = {}
        for parent in self._domain:
            for child in self._structural_children(parent):
                parents.setdefault(child, set()).add(parent)
        return parents

    def _ancestors_of(self, targets: set[str]) -> set[str]:
        ancestors: set[str] = set()
        stack = [fen for fen in targets if fen in self._domain]
        while stack:
            fen = stack.pop()
            if fen in ancestors:
                continue
            ancestors.add(fen)
            stack.extend(self._structural_parents.get(fen, ()))
        return ancestors

    def has_mastery_below(self, fen: str) -> bool:
        return _normalized(fen) in self._mastery_ancestors

    def _subtree_has_ghost_target(self, fen: str) -> bool:
        return _normalized(fen) in self._ghost_ancestors

    def _is_user_turn(self, fen: str) -> bool:
        return active_color(fen) == self.player_color

    def _prepared_children(
        self, fen: str, children: tuple[str, ...] | list[str]
    ) -> list[str]:
        prepared: list[str] = []
        for child in children:
            edge = self._overlay_edges.get((fen, child))
            if (
                (edge is not None and (edge.live_attempts >= 2 or edge.live_passes >= 1))
                or self._subtree_has_ghost_target(child)
            ):
                prepared.append(child)
        return prepared

    def _base_weights(
        self, fen: str, children: tuple[str, ...] | list[str]
    ) -> dict[str, float]:
        if self._is_user_turn(fen):
            weighted_children = self._prepared_children(fen, children)
            if not weighted_children:
                return {}
            bases = {
                child: (
                    self._overlay_edges.get((fen, child)).live_attempts
                    if self._overlay_edges.get((fen, child)) is not None
                    else 0
                )
                + self.config.rho
                for child in weighted_children
            }
            total = sum(bases.values())
            return {child: basis / total for child, basis in bases.items()}
        if not children:
            return {}
        reference_children = set(self._reference_children(fen))
        weighted_children = [
            child for child in children if child in reference_children
        ] or list(children)
        weight = 1.0 / len(weighted_children)
        return {child: weight for child in weighted_children}

    def _edge_was_traversed(self, fen: str, child: str) -> bool:
        edge = self._overlay_edges.get((fen, child))
        return edge is not None and edge.traversal_count > 0

    def _coverage_structural_children(self, fen: str) -> tuple[str, ...]:
        """Coverage-only ``T(v)`` from reference plus routing destinations."""

        fen = _normalized(fen)
        cached = self._book.coverage_children.get(fen)
        if cached is not None:
            return cached
        # Both kinds of edge start in the book: routing edges are validated to.
        if fen not in self._book.nodes:
            return ()
        children = set(self._reference_children(fen))
        children.update(self._book.routing_children.get(fen, ()))
        result = tuple(
            child
            for child in sorted(children)
            if coverage_structural_edge_is_eligible(
                fen, child, is_middlegame=self._is_middlegame
            )
        )
        self._book.coverage_children[fen] = result
        return result

    def _coverage_selected_structural_children(self, fen: str) -> tuple[str, ...]:
        """Chosen structural routes ``S(v)`` under the user/opponent rules."""

        fen = _normalized(fen)
        cached = self._coverage_selected_cache.get(fen)
        if cached is not None:
            return cached
        structural = self._coverage_structural_children(fen)
        traversed = self._traversed_children.get(fen, set())
        if self._is_user_turn(fen) and traversed:
            chosen_structural = tuple(
                child for child in structural if child in traversed
            )
            # An off-book-only move is not a chosen structural route. Keep the
            # known-book denominator and add the one flat novelty bucket instead
            # of letting leaving book collapse Coverage to a terminal 100%.
            result = chosen_structural or structural
        else:
            result = structural
        self._coverage_selected_cache[fen] = result
        return result

    def _coverage_off_book_children(self, fen: str) -> tuple[str, ...]:
        """Traversed destinations ``O(v)`` sharing one terminal bucket."""

        fen = _normalized(fen)
        cached = self._coverage_off_book_cache.get(fen)
        if cached is not None:
            return cached
        structural = set(self._coverage_structural_children(fen))
        result = tuple(
            sorted(self._traversed_children.get(fen, set()) - structural)
        )
        self._coverage_off_book_cache[fen] = result
        return result

    def _build_scc_cut(
        self, precut_weights: dict[str, dict[str, float]]
    ) -> tuple[dict[str, int], dict[str, int]]:
        index = 0
        indexes: dict[str, int] = {}
        lowlinks: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        components: list[list[str]] = []

        def strongconnect(fen: str) -> None:
            nonlocal index
            indexes[fen] = index
            lowlinks[fen] = index
            index += 1
            stack.append(fen)
            on_stack.add(fen)
            for child in precut_weights.get(fen, ()):
                if child not in indexes:
                    strongconnect(child)
                    lowlinks[fen] = min(lowlinks[fen], lowlinks[child])
                elif child in on_stack:
                    lowlinks[fen] = min(lowlinks[fen], indexes[child])
            if lowlinks[fen] == indexes[fen]:
                component: list[str] = []
                while True:
                    child = stack.pop()
                    on_stack.remove(child)
                    component.append(child)
                    if child == fen:
                        break
                components.append(component)

        for fen in sorted(self._domain):
            if fen not in indexes:
                strongconnect(fen)

        scc_index: dict[str, int] = {}
        scc_order: dict[str, int] = {}
        for component_index, component in enumerate(components):
            for order, fen in enumerate(sorted(component)):
                scc_index[fen] = component_index
                scc_order[fen] = order
        return scc_index, scc_order

    def _score_children(self, fen: str) -> tuple[str, ...]:
        if not self._is_user_turn(fen):
            children = self._precut_weights.get(fen, {})
        else:
            children = self._structural_children(fen)
        result: list[str] = []
        for child in children:
            same_scc = self._scc_index.get(fen) == self._scc_index.get(child)
            backward = same_scc and self._scc_order.get(child, 0) <= self._scc_order.get(
                fen, 0
            )
            if not backward:
                result.append(child)
        return tuple(result)

    def _get_weights(self, fen: str) -> dict[str, float]:
        if fen not in self._weights_cache:
            score_children = set(self._score_children(fen))
            survivors = {
                child: weight
                for child, weight in self._precut_weights.get(fen, {}).items()
                if child in score_children
            }
            total = sum(survivors.values())
            self._weights_cache[fen] = (
                {
                    child: weight / total
                    for child, weight in survivors.items()
                }
                if total > 0
                else {}
            )
        return self._weights_cache[fen]

    def _get_coverage_weights(self, fen: str) -> dict[str, float]:
        """Uniform structural buckets plus one shared flat off-book bucket."""

        fen = _normalized(fen)
        if fen not in self._coverage_weights_cache:
            structural = self._coverage_selected_structural_children(fen)
            off_book = self._coverage_off_book_children(fen)
            bucket_count = len(structural) + bool(off_book)
            if not bucket_count:
                self._coverage_weights_cache[fen] = {}
            else:
                bucket_weight = 1.0 / bucket_count
                weights = {child: bucket_weight for child in structural}
                if off_book:
                    off_book_weight = bucket_weight / len(off_book)
                    weights.update(
                        {child: off_book_weight for child in off_book}
                    )
                self._coverage_weights_cache[fen] = weights
        return self._coverage_weights_cache[fen]

    def _coverage_opportunity_mass(self, fen: str) -> tuple[float, float]:
        """Return inclusive geometric ``(earned, available)`` visit breadth."""
        fen = _normalized(fen)
        cached = self._coverage_masses.get(fen)
        if cached is not None:
            return cached
        failed = self._coverage_failures.get(fen)
        if failed is not None:
            raise OpeningCoverageValidationError(failed)
        if fen in self._coverage_active:
            failure = _CoverageFailure(
                cause="opportunity_invariant",
                normalized_fen=fen,
            )
            self._coverage_failures[fen] = failure
            raise OpeningCoverageValidationError(failure)

        self._coverage_active.add(fen)
        try:
            earned = float(fen in self._visited_nodes)
            available = 1.0
            weights = self._get_coverage_weights(fen)
            off_book = set(self._coverage_off_book_children(fen))
            for child, weight in weights.items():
                if child in off_book:
                    child_earned, child_available = 1.0, 1.0
                else:
                    child_earned, child_available = self._coverage_opportunity_mass(
                        child
                    )
                earned += self.config.coverage_depth_decay * weight * child_earned
                available += (
                    self.config.coverage_depth_decay * weight * child_available
                )
        except OpeningCoverageValidationError as error:
            # Negative-memo every ancestor in the affected dependency closure. The
            # immutable descriptor keeps the originating cause without retaining a
            # traceback; no positive mass is stored for this FEN.
            self._coverage_failures[fen] = error.failure
            raise OpeningCoverageValidationError(error.failure) from None
        finally:
            self._coverage_active.discard(fen)

        geometric_cap = 1.0 / (1.0 - self.config.coverage_depth_decay)
        if not (
            -_REPORT_FOLD_COVERAGE_EPSILON <= earned
            and earned <= available + _REPORT_FOLD_COVERAGE_EPSILON
            and available < geometric_cap + _REPORT_FOLD_COVERAGE_EPSILON
        ):
            failure = _CoverageFailure(
                cause="opportunity_invariant",
                normalized_fen=fen,
                earned=earned,
                available=available,
            )
            self._coverage_failures[fen] = failure
            raise OpeningCoverageValidationError(failure)
        result = earned, available
        self._coverage_masses[fen] = result
        return result

    def _coverage_fraction(self, fen: str) -> float:
        """Depth-weighted visited-node breadth below one card root.

        The root's own visit bit and local unit are excluded.  A true structural
        leaf (and no traversed off-book bucket) is vacuously fully covered.
        """
        fen = _normalized(fen)
        weights = self._get_coverage_weights(fen)
        if not weights:
            return 1.0
        off_book = set(self._coverage_off_book_children(fen))
        earned = available = 0.0
        for child, weight in weights.items():
            child_earned, child_available = (
                (1.0, 1.0)
                if child in off_book
                else self._coverage_opportunity_mass(child)
            )
            earned += weight * child_earned
            available += weight * child_available
        if available <= 0.0:
            return 1.0
        fraction = earned / available
        return min(1.0, max(0.0, fraction))

    def _visit_sessions(self) -> dict[str, int]:
        """Distinct sessions that traversed any edge touching each position.

        Edges are the only source that covers both turns: ``NodeEvidence.session_ids``
        exists for evaluated user moves only.
        """
        if self._visit_session_counts is None:
            sessions: dict[str, set[str]] = {}
            for (parent, child), evidence in self._overlay_edges.items():
                if evidence.traversal_count <= 0:
                    continue
                if not evidence.session_ids:
                    # An edge rebuilt from OpeningPositionEdge has no session ids.
                    # Scoring it as unvisited would silently lower the row.
                    raise ValueError(
                        "report_fold_visit_k needs session_ids on every traversed edge"
                    )
                sessions.setdefault(parent, set()).update(evidence.session_ids)
                sessions.setdefault(child, set()).update(evidence.session_ids)
            self._visit_session_counts = {
                position: len(ids) for position, ids in sessions.items()
            }
        return self._visit_session_counts

    def _fold_node(
        self, fen: str, decay: float, visit_k: float, nodes: dict[str, _FoldNode | None]
    ) -> _FoldNode:
        """Compile one position, and everything below it, for the ramped fold walk."""
        if fen in nodes:
            node = nodes[fen]
            if node is None:
                raise OpeningCoverageValidationError(
                    _CoverageFailure(cause="opportunity_invariant", normalized_fen=fen)
                )
            return node
        nodes[fen] = None  # in progress: meeting it again below is a cycle
        credit = _session_ramp(self._visit_sessions().get(fen, 0), visit_k)
        structural = self._coverage_structural_children(fen)
        off_book_sessions: set[str] = set()
        for child in self._coverage_off_book_children(fen):
            off_book_sessions |= self._overlay_edges[(fen, child)].session_ids
        admitted = _session_ramp(len(off_book_sessions), visit_k)
        below = {
            child: self._fold_node(child, decay, visit_k, nodes) for child in structural
        }
        average_size = 0.0
        # Each route: child weights, off-book mass, and uncovered padding.
        routes: list[tuple[dict[str, float], float, float]] = [({}, admitted, 0.0)]
        if structural:
            share = 1.0 / len(structural)
            average_size = share * sum(node.book_size for node in below.values())
            routes = [(dict.fromkeys(structural, share), share * admitted, 0.0)]
            if self._is_user_turn(fen) and (len(structural) > 1 or admitted):
                traversed = self._traversed_children.get(fen, set())
                routes += [
                    ({child: 1.0}, 0.0, max(0.0, average_size - node.book_size))
                    for child, node in below.items()
                    if child in traversed
                ]

        options: list[_FoldOption] = []
        for weights, off_book, padding in routes:
            earned, available = off_book, off_book + padding
            undecided: list[tuple[float, str]] = []
            for child, weight in weights.items():
                mass = below[child].settled
                if mass is None:
                    undecided.append((weight, child))
                else:
                    earned += weight * mass[0]
                    available += weight * mass[1]
            options.append((earned, available, tuple(undecided)))
        settled = None
        if len(options) == 1 and not options[0][2]:
            earned, available, _ = options[0]
            settled = credit + decay * earned, 1.0 + decay * available
        node = _FoldNode(
            credit, tuple(options), settled, 1.0 + decay * average_size
        )
        nodes[fen] = node
        return node

    def _fold_coverage_fraction(
        self,
        fen: str,
        *,
        decay: float | None = None,
        visit_k: float | None = None,
        nodes: dict[str, _FoldNode | None] | None = None,
    ) -> float:
        """The report fold's ramped coverage operand (``report_fold_visit_k`` set).

        ``earned / available`` as in :meth:`_coverage_fraction`, with four changes that
        together mean NO session can lower it:

        - A position's visit bit becomes ``1 - exp(-n / k)`` over its n sessions.
        - Displayed Coverage averages the user's chosen moves equally, so a new move
          takes a full share of the denominator before it has earned any credit. Here
          each user turn takes whichever is best for the row: ONE chosen book move, or
          the average over every book move that an unchosen position gets. A new move
          cannot count against an established one; it counts once it is the better route.
        - A chosen move with less book below it than the average book move there is
          padded, uncovered, to that average. Otherwise a dead-end move (2.a3) would be
          fully covered after a few sessions and replace a deep, well-practised route.
          So a user whose ONLY move has less book than average reads below displayed
          Coverage, most of all for a dead end: if that move alone read 100%, adding a
          real route could not read less.
        - The off-book bucket ramps in with its sessions, at full credit, ON TOP of the
          book moves' shares instead of taking weight from them. A chosen book move is
          read without the user's own off-book moves, so those cannot inflate it.

        For a fixed route both sums are the book's constants (padding included) plus
        non-negative multiples of the ramps, and a ramp that enters ``available`` enters
        ``earned`` equally. The ratio is at most 1, so it never falls as sessions are
        added. Playing only adds routes, so the maximum never falls either. It is NOT
        bounded by displayed Coverage: a row with one well-covered and one thin user move
        reads the former.

        The routes are chosen jointly for the root's ratio (choosing the best ratio at
        each position separately is not monotone), by Dinkelbach's iteration: maximize
        ``earned - ratio * available`` position by position, then raise ``ratio`` until
        it stops improving. ``decay``/``visit_k`` override the config for calibration;
        ``nodes`` is only valid for one such pair.
        """
        if decay is None:
            decay = self.config.coverage_depth_decay
        if visit_k is None:
            visit_k = self.config.report_fold_visit_k
        assert visit_k is not None
        if nodes is None:
            nodes = {}
        root = self._fold_node(_normalized(fen), decay, visit_k, nodes)

        def best(
            node: _FoldNode, ratio: float, masses: dict[str, tuple[float, float]]
        ) -> tuple[float, float]:
            chosen = 0.0, 0.0
            chosen_value = -math.inf
            for earned, available, undecided in node.options:
                for weight, child in undecided:
                    mass = masses.get(child)
                    if mass is None:
                        below = nodes[child]
                        child_earned, child_available = best(below, ratio, masses)
                        mass = (
                            below.credit + decay * child_earned,
                            1.0 + decay * child_available,
                        )
                        masses[child] = mass
                    earned += weight * mass[0]
                    available += weight * mass[1]
                value = earned - ratio * available
                if value > chosen_value:
                    chosen, chosen_value = (earned, available), value
            return chosen

        ratio = 0.0
        while True:
            earned, available = best(root, ratio, {})
            if available <= 0.0:
                return 1.0
            if earned / available <= ratio:
                return min(1.0, ratio)
            ratio = earned / available

    def _coverage_fraction_at_decay(self, fen: str, decay: float) -> float:
        """Evaluate the already-built coverage relation at another decay.

        Calibration uses this to sweep the public synthetic anchors without rebuilding
        and revalidating the 15k-node topology for every hundredth. The relation, visit
        bits, bucket weights, terminal off-book rule, and card-root exclusion are the same
        objects used by :meth:`_coverage_fraction`.
        """

        memo: dict[str, tuple[float, float]] = {}
        active: set[str] = set()

        def inclusive_mass(child_fen: str) -> tuple[float, float]:
            child_fen = _normalized(child_fen)
            cached = memo.get(child_fen)
            if cached is not None:
                return cached
            if child_fen in active:
                raise DensificationError(
                    "coverage structural relation is cyclic during decay sweep"
                )
            active.add(child_fen)
            try:
                earned = float(child_fen in self._visited_nodes)
                available = 1.0
                weights = self._get_coverage_weights(child_fen)
                off_book = set(self._coverage_off_book_children(child_fen))
                for descendant, weight in weights.items():
                    descendant_mass = (
                        (1.0, 1.0)
                        if descendant in off_book
                        else inclusive_mass(descendant)
                    )
                    earned += decay * weight * descendant_mass[0]
                    available += decay * weight * descendant_mass[1]
            finally:
                active.discard(child_fen)
            result = earned, available
            memo[child_fen] = result
            return result

        fen = _normalized(fen)
        weights = self._get_coverage_weights(fen)
        if not weights:
            return 1.0
        off_book = set(self._coverage_off_book_children(fen))
        earned = available = 0.0
        for child, weight in weights.items():
            child_mass = (
                (1.0, 1.0) if child in off_book else inclusive_mass(child)
            )
            earned += weight * child_mass[0]
            available += weight * child_mass[1]
        if available <= 0.0:
            return 1.0
        return min(1.0, max(0.0, earned / available))

    def _coverage_reachable(self, fen: str) -> set[str]:
        """Structural positions reachable under the selected Coverage relation."""

        fen = _normalized(fen)
        cached = self._coverage_reachable_cache.get(fen)
        if cached is not None:
            return cached
        reachable: set[str] = set()
        queue = deque([fen])
        while queue:
            current = queue.popleft()
            if current in reachable:
                continue
            reachable.add(current)
            queue.extend(self._coverage_selected_structural_children(current))
        self._coverage_reachable_cache[fen] = reachable
        return reachable

    def _mastery(self, fen: str) -> float:
        """Local mastery: the lower-confidence bound on the Beta posterior mean.

        Quality is treated as fractional Beta successes (``a = quality_sum + alpha``
        "successes", ``b = (quality_count - quality_sum) + beta`` "failures"); the
        posterior mean ``a / (a + b)`` is exactly today's mastery. ``lcb_z`` shifts
        the report down by ``z`` normal-approx standard deviations so thin evidence
        reads lower and rises toward the mean as reps are earned (g-zc3p Part 1).

        - ``lcb_z == 0.0`` returns the mean UNCHANGED (the pre-readiness value).
        - The bound is a clamped normal approximation ``clamp(mean - z*std, 0, 1)``,
          NOT ``scipy.stats.beta.ppf`` — scipy is not a backend dependency and numpy
          has no ``beta.ppf``.
        - The swap is GLOBAL (every caller of ``_mastery``), and applies to
          zero-quality nodes too (no ``quality_count > 0`` guard): the LCB shrinks
          the unearned prior (~0.33 → ~0.10 at z=1), the deliberate backstop for the
          gate-alone line-606 leak in ``_calc``. Reviews add no quality
          pseudo-observations — the Beta uses ``quality_count`` only.
        """
        node = self._overlay_nodes.get(fen)
        return self._mastery_of(
            node.quality_sum if node is not None else 0.0,
            node.quality_count if node is not None else 0,
        )

    def _mastery_of(self, quality_sum: float, quality_count: float) -> float:
        """The bound :meth:`_mastery` describes, for any set of quality observations."""
        mean = (quality_sum + self.config.alpha) / (
            quality_count + self.config.alpha + self.config.beta
        )
        z = self.config.lcb_z
        if z == 0.0:
            return mean
        a = quality_sum + self.config.alpha
        b = (quality_count - quality_sum) + self.config.beta
        total = a + b
        variance = a * b / (total * total * (total + 1.0))
        lcb = mean - z * math.sqrt(variance)
        return 0.0 if lcb < 0.0 else (1.0 if lcb > 1.0 else lcb)

    def _confidence_components(
        self, fen: str
    ) -> tuple[float, float, float, float, datetime | None]:
        node = self._overlay_nodes.get(fen)
        if node is None:
            return 0.0, 0.0, 0.0, 0.0, None
        touches = [
            touch for touch in (node.last_live_at, node.last_review_at) if touch is not None
        ]
        if not touches:
            return 0.0, 0.0, 0.0, 0.0, None
        last_touch = max(touches)
        evidence = node.live_attempts + self.config.lambda_review * node.review_attempts
        sample_conf = 1.0 - math.exp(-evidence / self.config.k_evidence)
        days = max(0.0, (self.now - last_touch).total_seconds() / 86400.0)
        freshness = math.exp(-days / self.config.half_life_days)
        return sample_conf * freshness, sample_conf, freshness, evidence, last_touch

    def _subtree_coverage_totals(self, fen: str) -> tuple[int, int]:
        if fen not in self._coverage_totals_cache:
            live = 0
            review = 0
            for reachable in self._get_reachable(fen):
                node = self._overlay_nodes.get(reachable)
                if node is not None:
                    live += node.live_attempts
                    review += node.review_attempts
            self._coverage_totals_cache[fen] = live, review
        return self._coverage_totals_cache[fen]

    def _subtree_passes_readiness_gate(self, fen: str) -> bool:
        live, review = self._subtree_coverage_totals(fen)
        return live >= self.config.coverage_live_threshold or (
            live >= 1 and review >= 1
        )

    def _subtree_session_count(self, fen: str) -> int:
        """Distinct sessions with user-move evidence at or below a position.

        Sessions, not attempts: one drill through four user moves is one session.
        """
        fen = _normalized(fen)
        if fen not in self._subtree_session_counts:
            self._subtree_session_counts[fen] = len(self._subtree_sessions(fen))
        return self._subtree_session_counts[fen]

    def _subtree_sessions(self, fen: str) -> set[str]:
        return {
            session_id
            for reached in self._get_reachable(fen)
            if (node := self._overlay_nodes.get(reached)) is not None
            for session_id in node.session_ids
        }

    def _require_node_sessions(self) -> None:
        """Refuse played evidence without session ids, which the ramp would read as
        never played. Review-only nodes legitimately have none."""
        for node in self._overlay_nodes.values():
            if (node.live_attempts or node.quality_count) and not node.session_ids:
                raise ValueError(
                    "readiness_ramp='sessions' needs session_ids on every played node"
                )

    def _subtree_readiness_credit(self, fen: str) -> float:
        if not self._subtree_passes_readiness_gate(fen):
            return 0.0
        if self.config.readiness_ramp == "step":
            return 1.0
        return _session_ramp(
            self._subtree_session_count(fen), self.config.readiness_ramp_k
        )

    def _branch_credit(self, reply: str, reply_coverage: float) -> float:
        """Natural-pass share of an opponent reply's score that counts.

        - "off": all of it.
        - "gate": the readiness credit ALONE (recommended). Deeper gaps are already
          folded in once by the recursive gate at deeper opponent nodes.
        - "gate_x_cov": readiness * coverage, the double-counting arm kept only so the
          calibration grid can confirm the over-penalty empirically.
        """
        fold = self.config.coverage_fold
        if fold == "off":
            return 1.0
        credit = self._subtree_readiness_credit(reply)
        return credit * reply_coverage if fold == "gate_x_cov" else credit

    def _clean_finishes(self, fen: str) -> tuple[float, float]:
        """Sessions that ended at an opponent position after a sound move into it.

        Returns them all, and those of them with no evidence at or below the position.

        A session whose last move lost ground (a drill failed on accuracy, or a game
        resigned after a blunder) says nothing good about what comes next. Evidence has
        no verdict per session, so each move into the position counts its sessions by
        its share of live passes. The same move from the same position nearly always
        gets the same verdict. A move graded only by shared analysis has no verdict, so
        its average quality is held to roughly the same threshold: quality follows win
        chance, not centipawns. Moves with neither count as sound. So does a loss under
        the pass threshold (50 cp), even if it failed a drill with a lower limit: the
        evidence does not say that a drill failed.
        """
        if self._edges_into is None:
            into: dict[str, list[EdgeEvidence]] = {}
            for (_, child), edge in self._overlay_edges.items():
                if edge.traversal_count <= 0:
                    continue
                if not edge.session_ids:
                    raise ValueError(
                        "past_book_replies='pooled' needs session_ids on every "
                        "traversed edge"
                    )
                into.setdefault(child, []).append(edge)
            self._edges_into = into
        played_on: set[str] = set()
        for child in self._traversed_children.get(fen, ()):
            played_on |= self._overlay_edges[(fen, child)].session_ids
        below = self._subtree_sessions(fen)
        clean = clean_not_below = 0.0
        # Sorted, so that rounding does not depend on the order evidence was built in.
        for edge in sorted(self._edges_into.get(fen, ()), key=lambda e: e.parent_fen):
            if edge.live_attempts:
                sound = 1.0 - edge.live_fails / edge.live_attempts
            elif edge.quality_count:
                average = edge.quality_sum / edge.quality_count
                sound = 1.0 if average > _PASSING_QUALITY else 0.0
            else:
                sound = 1.0
            ended = edge.session_ids - played_on
            clean += sound * len(ended)
            clean_not_below += sound * len(ended - below)
        return clean, clean_not_below

    def _pools_replies(self, fen: str) -> bool:
        """Whether an opponent position is scored by :meth:`_past_book_score`."""
        return (
            self.config.past_book_replies == "pooled"
            and bool(self._get_weights(fen))
            and not self._reference_children(fen)
        )

    def _past_book_score(self, fen: str, replies: dict[str, float]) -> float | None:
        """Score of an opponent position the book lists no reply for, under "pooled".

        Nothing says which replies matter here, so the replies are not separate things to
        learn. They are one: playing on from this position. With ``n_j`` sessions through
        reply ``j`` and ``e`` clean finishes here (:meth:`_clean_finishes`), at most
        ``config.past_book_finished_cap``::

            score = credit * mastery(the replies' observations + e clean ones)
                           * (e + sum_j n_j * continuation_j) / (e + sum_j n_j)

        ``credit`` is the readiness credit over all the sessions played on or cleanly
        finished here, uncapped, and ``continuation_j`` is the reply's own score divided
        by its own mastery. A reply's observations are taken per move played there, each
        by the share of that move's sessions that came through this position, so a
        different move played after another move order does not count here.

        The cap keeps finished games from hiding replies that are handled badly: without
        it, 40 of them outweigh the first ten bad games past the book.

        A position nobody played on from never gets here and keeps its full credit, so
        the first game to go further still costs something: less the more games had
        ended here, up to the cap. Returns ``None`` if no session counts here.
        """
        finished, finished_only = self._clean_finishes(fen)
        weight = min(finished, self.config.past_book_finished_cap)
        quality_sum = quality_count = sessions = continued = weight
        for reply in replies:
            through = self._overlay_edges[(fen, reply)].session_ids
            observed = 0
            for child in sorted(self._traversed_children.get(reply, ())):
                edge = self._overlay_edges[(reply, child)]
                share = len(through & edge.session_ids) / len(edge.session_ids)
                quality_sum += share * edge.quality_sum
                quality_count += share * edge.quality_count
                observed += edge.quality_count
            node = self._overlay_nodes.get(reply)
            if observed != (node.quality_count if node is not None else 0):
                raise ValueError(
                    "past_book_replies='pooled' needs every quality observation on "
                    "its move's edge as well as on its position"
                )
            sessions += len(through)
            continued += len(through) * self._continuations[reply]
        if not sessions:
            return None
        credit = 1.0
        if self.config.coverage_fold != "off":
            if not finished and not self._subtree_passes_readiness_gate(fen):
                return 0.0
            if self.config.readiness_ramp == "sessions":
                credit = _session_ramp(
                    self._subtree_session_count(fen) + finished_only,
                    self.config.readiness_ramp_k,
                )
        return (
            credit
            * self._mastery_of(quality_sum, quality_count)
            * (continued / sessions)
        )

    def _credited_denominator(self, fen: str, perfect: bool) -> float:
        """Credited mass below a user position, the divisor under "neutral".

        ``sum(w * credited)`` over its prepared moves, where a move that ends the book
        is credited 1.0 and any other move the credit of its replies. The perfect pass
        credits everything, and returns 1.0 without summing so that it stays
        bit-identical to "charge".
        """
        if perfect:
            return 1.0
        if fen not in self._credited_denominators:
            # Add up in ``_calc``'s order with a plain loop: sum() compensates for
            # rounding, so a fully met position would divide by a different total.
            total = 0.0
            for child, weight in self._get_weights(fen).items():
                if self._score_children(child):
                    credited = 0.0
                    for reply, reply_weight in self._get_weights(child).items():
                        credited += reply_weight * self._branch_credit(
                            reply, self._coverage_fraction(reply)
                        )
                else:
                    credited = 1.0
                total += weight * credited
            self._credited_denominators[fen] = total
        return self._credited_denominators[fen]

    def _book_continues(self, fen: str) -> bool:
        """Whether a book move is still available here, not counting loops back."""
        return not set(self._reference_children(fen)).isdisjoint(
            self._score_children(fen)
        )

    def _record_debug(
        self,
        fen: str,
        weights: dict[str, float],
        prepared: list[str],
        is_leaf: bool,
    ) -> None:
        if not self.debug or fen in self.debug_nodes:
            return
        node = self._overlay_nodes.get(fen)
        confidence, sample_conf, freshness, evidence, last_touch = (
            self._confidence_components(fen)
        )
        days = (
            max(0.0, (self.now - last_touch).total_seconds() / 86400.0)
            if last_touch is not None
            else 0.0
        )
        live, review = self._subtree_coverage_totals(fen)
        graph_node = self._book.nodes.get(fen)
        observed_parent = fen in self._observed_children
        self.debug_nodes[fen] = NodeDebug(
            fen=fen,
            is_user_turn=self._is_user_turn(fen),
            in_book=graph_node is not None,
            is_extension_node=graph_node is None or observed_parent,
            p_n=self._mastery(fen) if self._is_user_turn(fen) else 1.0,
            c_n=confidence if self._is_user_turn(fen) else 1.0,
            sample_conf=sample_conf,
            freshness=freshness,
            evidence_total=evidence,
            days_since_last_touch=days,
            last_touch_at=last_touch,
            live_attempts=node.live_attempts if node is not None else 0,
            live_passes=node.live_passes if node is not None else 0,
            review_attempts=node.review_attempts if node is not None else 0,
            prepared_children=prepared,
            weights=dict(weights),
            subtree_live_attempts=live,
            subtree_review_attempts=review,
            covered_locally=self._subtree_passes_readiness_gate(fen),
            raw_score=0.0,
            raw_confidence=0.0,
            raw_coverage=0.0,
            raw_depth=0.0,
            is_leaf=is_leaf,
        )

    def _calc(
        self, fen: str, perfect: bool = False
    ) -> tuple[float, float, float, float]:
        """Memoized ``(score, confidence, coverage, weighted_depth)`` for one FEN.

        The SCORE channel's normalisation is selected by ``config.branch_norm``
        (g-branch-ratio-norm):

        - ``"sums"`` (served through sm-v2-6): each node's score channel is an un-normalised
          MASS, ``p_n * (1 + gamma * sum(w * child))`` at a user non-leaf, and the
          ratio to perfect is formed once at the root. An opponent reply's influence
          is therefore proportional to its perfect-score mass, not its weight —
          deepening a branch grows its mass, so it votes louder, and a branch whose
          own ratio is below its siblings' pulls an ancestor down with no change in
          how anything is played.
        - ``"ratio"`` (default, served): the user non-leaf arm is divided by its own perfect value
          ``(1 + gamma)``, written as ``p_n * ((1 - lam) + lam * sum(w * child))``
          with ``lam = config.branch_lambda``. Every node's score channel is then a
          ratio in [0, 1] whose perfect pass is exactly 1.0, so a reply's influence is
          its weight alone. The opponent arm and the leaf arms are unchanged code.

        Two asymmetries are deliberate and worth knowing before reading a delta:

        - **The depth channel always reads gamma**, never ``branch_share``.
          ``weighted_depth`` is a served API field, so it is byte-identical across the
          whole lambda sweep and across both normalisation modes.
        - **Leaf credit.** A user LEAF returns its mastery with no continuation term,
          and its perfect pass returns 1.0 — it is credited as if its continuation
          were perfect. The moment the same node admits a prepared child it is scored
          ``p * ((1 - lam) + lam * child_ratio)`` while its perfect pass stays pinned
          at 1.0, so under ``"ratio"`` every ADMISSION charges the node for
          continuation it has not yet earned, and keeps charging for as long as the
          prepared frontier expands. That residual is a leaf-credit semantics
          decision owned by g-ratio-frontier-drag, not a tuning knob; the readiness
          gate below cannot bound it (``coverage_fold="off"`` is the CEILING of any
          gate design -- a real ramp lowers branch_cov for thin branches and moves the
          wrong way -- and it recovers under a fifth of the measured decline).
          ``config.frontier_credit`` selects the alternatives. ``"neutral"`` divides
          the continuation by its credited mass, so unmet replies drop out of the mean;
          with nothing met the node keeps its full mastery. ``"unprepared_charged"``
          instead charges a node that has no prepared child although its book
          continues. Both change the natural SCORE channel only. A leaf is never
          charged: its book is over, so there is nothing to prepare.

        Where the book lists no reply, ``config.past_book_replies`` can replace the
        opponent arm's natural SCORE with :meth:`_past_book_score`.
        """
        fen = _normalized(fen)
        key = (fen, perfect)
        cached = self._metrics.get(key)
        if cached is not None:
            return cached
        self.calculation_misses += 1

        is_user = self._is_user_turn(fen)
        score_children = self._score_children(fen)
        weights = self._get_weights(fen)
        coverage = self._coverage_fraction(fen)
        prepared = list(weights) if is_user else []
        is_leaf = not score_children
        self._record_debug(fen, weights, prepared, is_leaf)

        if is_leaf:
            if is_user:
                mastery = 1.0 if perfect else self._mastery(fen)
                confidence = 1.0 if perfect else self._confidence_components(fen)[0]
                if not perfect:
                    self._continuations[fen] = 1.0
                result = mastery, confidence, coverage, mastery
            else:
                result = 1.0, 1.0, coverage, 0.0
        elif is_user:
            mastery = 1.0 if perfect else self._mastery(fen)
            confidence = 1.0 if perfect else self._confidence_components(fen)[0]
            if not weights:
                continuation = 1.0
                if (
                    self.config.frontier_credit == "unprepared_charged"
                    and not perfect
                    # A failed off-book move makes a finished book line a non-leaf.
                    and self._book_continues(fen)
                ):
                    lam = self.config.branch_lambda
                    continuation = (
                        1.0 - lam
                    ) + lam * self.config.frontier_unprepared_credit
                if not perfect:
                    self._continuations[fen] = continuation
                result = mastery * continuation, confidence, coverage, mastery
            else:
                score_sum = confidence_sum = depth_sum = 0.0
                for child, weight in weights.items():
                    child_score, child_conf, _, child_depth = self._calc(
                        child, perfect
                    )
                    score_sum += weight * child_score
                    confidence_sum += weight * child_conf
                    depth_sum += weight * child_depth
                if self.config.branch_norm == "ratio":
                    # Per-node normalisation (g-branch-ratio-norm): divide the score
                    # channel by its own perfect value (1 + gamma), written as the
                    # equivalent convex combination of the node's own mastery and its
                    # continuation with lambda = gamma / (1 + gamma). By induction
                    # every node's score channel is a ratio in [0, 1] and the perfect
                    # pass returns exactly 1.0 (leaf -> 1.0; user -> (1-lam) + lam;
                    # opponent -> sum of weights). The opponent arm needs no edit —
                    # its children simply stop being masses.
                    lam = self.config.branch_lambda
                    if self.config.frontier_credit != "neutral":
                        continuation = (1.0 - lam) + lam * score_sum
                        if not perfect:
                            self._continuations[fen] = continuation
                        node_score = mastery * continuation
                    elif (denominator := self._credited_denominator(fen, perfect)) > 0.0:
                        # The credit is already inside score_sum (the opponent arm
                        # below applies it), so it belongs in the divisor ONLY.
                        node_score = mastery * (
                            (1.0 - lam) + lam * (score_sum / denominator)
                        )
                    else:
                        node_score = mastery
                else:
                    node_score = mastery * (1.0 + self.config.gamma * score_sum)
                result = (
                    node_score,
                    confidence * confidence_sum,
                    coverage,
                    # The DEPTH channel always reads gamma, never branch_share:
                    # weighted_depth is a served API field documented as expected
                    # comfortable depth in user decisions, so it stays byte-identical
                    # across the whole lambda sweep.
                    mastery * (1.0 + self.config.gamma * depth_sum),
                )
        else:
            # Opponent node: gate each reply's SCORE credit by subtree readiness so an
            # unprepared book reply no longer falls back to the ~0.33 mastery prior
            # (g-zc3p Part 2). Applies at opponent nodes ONLY (user-turn breadth is
            # not penalized). The coverage channel is computed independently from
            # depth-weighted visited-node breadth; this readiness gate remains a
            # score-only mechanism.
            #
            # The perfect pass MUST assume full coverage, else the gate would cancel in
            # real/perfect and do nothing.
            score_sum = confidence_sum = depth_sum = 0.0
            for child, weight in weights.items():
                child_score, child_conf, child_cov, child_depth = self._calc(
                    child, perfect
                )
                branch_cov = 1.0 if perfect else self._branch_credit(child, child_cov)
                score_sum += weight * branch_cov * child_score
                confidence_sum += weight * child_conf
                depth_sum += weight * child_depth
            if not perfect and self._pools_replies(fen):
                pooled = self._past_book_score(fen, weights)
                if pooled is not None:
                    score_sum = pooled
            result = score_sum, confidence_sum, coverage, depth_sum

        self._metrics[key] = result
        if not perfect and self.debug:
            debug = self.debug_nodes[fen]
            (
                debug.raw_score,
                debug.raw_confidence,
                debug.raw_coverage,
                debug.raw_depth,
            ) = result
        return result

    def _score_reachable(self, fen: str) -> set[str]:
        if fen not in self._score_reachable_cache:
            reachable: set[str] = set()
            queue = deque([fen])
            while queue:
                current = queue.popleft()
                if current in reachable:
                    continue
                reachable.add(current)
                queue.extend(self._get_weights(current))
            self._score_reachable_cache[fen] = reachable
        return self._score_reachable_cache[fen]

    def _aggregate_metadata(
        self, fen: str
    ) -> tuple[int, int, datetime | None]:
        """Transposition-safe sample/game/last-practiced metadata for a position.

        Shared by named-root rows and arbitrary position rows so both report
        identical evidence semantics over the structural reachable set:

        - ``sample_size``: summed ``quality_count`` (move-observations);
        - ``game_count``: distinct ``session_ids`` (a game played through nine
          subtree positions counts once, unlike ``sample_size``);
        - ``last_practiced_at``: max live/review touch.
        """
        fen = _normalized(fen)
        reachable = self._get_reachable(fen)
        sample_size = sum(
            node.quality_count
            for reached in reachable
            if (node := self._overlay_nodes.get(reached)) is not None
        )
        game_count = self._subtree_session_count(fen)
        touches = [
            touch
            for reached in reachable
            if (node := self._overlay_nodes.get(reached)) is not None
            for touch in (node.last_live_at, node.last_review_at)
            if touch is not None
        ]
        return sample_size, game_count, (max(touches) if touches else None)

    def _prefold_quality(
        self, key: str, node_score: float, node_perfect_score: float
    ) -> tuple[float, ReportSelfTermEffective]:
        """Pre-fold 0..100 quality for a reported row, plus the effective self-term.

        Returns ``(pre_fold_quality, report_self_term_effective)``: the base the
        coverage fold will then multiply by ``coverage ** report_fold_p`` exactly once,
        and the truthful record of which arm produced it (see
        :data:`ReportSelfTermEffective`). Orthogonal to the fold; never touches
        confidence, coverage, weighted_depth, or ``_calc``'s recursion.

        ``"keep"`` (default): the ordinary aggregate node ratio
        ``100 * node_score / node_perfect_score`` (0 when the perfect denominator is
        not positive) — byte-identical to the pre-B1 scorer — reported ``"keep"``.

        ``"drop_user"`` (B1, g-drop-user-score): for a user-turn row whose prepared-
        child weight set is nonempty AND whose child perfect denominator is positive,
        the CHILD-ONLY ratio ``100 * sum(w * child_natural) / sum(w * child_perfect)``,
        reported ``"drop_user"``. The node's own mastery self-term is dropped, scoring
        the row purely by the quality its prepared replies lead to. Under
        ``frontier_credit="neutral"`` each sum is divided by its credited mass, as in
        ``_calc``. The child sums are
        recomputed directly from ``_get_weights`` and the memoized ``_calc`` passes —
        never algebraically recovered from the aggregate node score, since that
        recovery divides by the node's mastery and ``gamma`` and collapses at their
        zeros. Every ``_calc`` call here is already memoized by the two node-level
        passes in :meth:`_direct_metrics`, so this adds no recursion or misses and is
        idempotent.

        Every other shape keeps the ordinary ratio. An OPPONENT-turn row reports
        ``"keep"`` (its self-term is the opponent's, not the user's). A drop_user
        USER-turn row that cannot take the child ratio — a leaf or empty prepared-
        child set (no child ratio exists), a non-positive child perfect denominator
        (guarded exactly like the node ratio's own zero denominator), or under
        "neutral" children that have met no reply yet (0/0, not a ratio) — reports
        ``"keep_fallback"``: numerically the ordinary ratio, but flagged so the
        fallback is visible in the debug/API surface.
        """
        ordinary = (
            100.0 * node_score / node_perfect_score
            if node_perfect_score > 0
            else 0.0
        )
        if self.config.report_self_term != "drop_user" or not self._is_user_turn(key):
            # report_self_term="keep", or a drop_user opponent-turn row: the ordinary
            # node ratio scored the row, so the effective self-term is a plain "keep".
            return ordinary, "keep"
        weights = self._get_weights(key)
        if not weights:
            # User leaf or a user row whose children are all unprepared/cut: no
            # child ratio to compute, so fall back to the ordinary node ratio.
            return ordinary, "keep_fallback"
        child_natural_sum = 0.0
        child_perfect_sum = 0.0
        for child, weight in weights.items():
            child_natural_sum += weight * self._calc(child, False)[0]
            child_perfect_sum += weight * self._calc(child, True)[0]
        if child_perfect_sum <= 0.0:
            return ordinary, "keep_fallback"
        if self.config.frontier_credit == "neutral":
            credited = self._credited_denominator(key, False)
            if credited <= 0.0:
                return ordinary, "keep_fallback"
            child_natural_sum /= credited
            child_perfect_sum /= self._credited_denominator(key, True)
        return 100.0 * child_natural_sum / child_perfect_sum, "drop_user"

    def _direct_metrics(
        self, fen: str
    ) -> tuple[float, float, float, float]:
        """Direct opening_score/confidence/coverage/weighted_depth for a FEN.

        Same formulas as :meth:`_base_root_score`, but usable for any scoreable
        position. Reuses the one shared memoized ``_calc`` traversal: at most two
        metric records per reachable FEN (natural + perfect), never one root walk
        per position.

        Report-time pre-fold quality (g-drop-user-score): the pre-fold opening_score
        is selected by ``report_self_term`` in :meth:`_prefold_quality` — the ordinary
        node ratio for ``"keep"``, the child-only ratio for a qualifying user-turn row
        under ``"drop_user"``. This is orthogonal to the coverage fold below.

        Report-time coverage fold (Option A, g-report-fold-score): when
        ``report_fold_p`` is active and the row is in scope, the selected pre-fold
        quality is multiplied by ``coverage_fraction ** report_fold_p`` exactly once.
        For that power only, the raw fraction passes an epsilon-tolerant bounds check
        and its exponent operand is clamped to ``[0, 1]``. The fold touches ONLY
        ``opening_score`` — confidence, displayed coverage, and weighted_depth stay
        byte-identical to the pre-fold scorer, and ``_calc``'s coverage channel is
        untouched. With ``report_fold_visit_k`` set, the fraction is the session-ramped
        :meth:`_fold_coverage_fraction` instead of the displayed one. Scope ``"all"``
        folds both turns; scope ``"user"`` folds only user-turn rows. Rows that are out
        of scope, or that run at ``report_fold_p == 0``, take an effective multiplier of
        1.0 and never evaluate the power or validate coverage.
        """
        key = _normalized(fen)
        score, confidence, coverage, depth = self._calc(key, False)
        perfect_score, perfect_confidence, _, _ = self._calc(key, True)

        # Pre-fold 0..100 quality ratio (keep vs drop_user); the fold multiplies it
        # once. self_term_effective records which arm actually scored the row.
        opening_score, self_term_effective = self._prefold_quality(
            key, score, perfect_score
        )
        pre_fold_quality = opening_score
        multiplier = 1.0
        p = self.config.report_fold_p
        if p != 0.0 and (
            self.config.report_fold_scope == "all" or self._is_user_turn(key)
        ):
            # Active, in-scope row: tolerate only float accumulation drift around the
            # mathematical [0, 1] bounds, then clamp the exponent operand. Materially
            # out-of-range (including NaN) values still fail closed rather than
            # returning a complex/NaN opening_score. Keep ``coverage`` itself raw so
            # the displayed channel remains byte-identical to the dormant scorer.
            fold_coverage = (
                coverage
                if self.config.report_fold_visit_k is None
                else self._fold_coverage_fraction(key, nodes=self._fold_nodes)
            )
            if not (
                -_REPORT_FOLD_COVERAGE_EPSILON
                <= fold_coverage
                <= 1.0 + _REPORT_FOLD_COVERAGE_EPSILON
            ):
                raise OpeningCoverageValidationError(
                    _CoverageFailure(
                        cause="report_fold_bounds",
                        normalized_fen=key,
                        coverage=fold_coverage,
                    )
                )
            bounded_coverage = min(1.0, max(0.0, fold_coverage))
            multiplier = bounded_coverage**p
            opening_score *= multiplier

        if self.debug:
            # This FEN is being REPORTED, so back-fill its report-stage observability.
            # _calc(key, False) above already created the shared per-FEN NodeDebug (it
            # calls _record_debug on a miss, or the node exists from a prior miss on a
            # cache hit), so debug_nodes[key] is present. The same mutable object is
            # already referenced by any earlier RootScore snapshot, so this write is
            # visible through those views (the shared-object contract). reported_score
            # is exactly the opening_score returned below.
            debug = self.debug_nodes[key]
            debug.pre_fold_quality = pre_fold_quality
            debug.reported_score = opening_score
            debug.report_fold_multiplier = multiplier
            debug.report_self_term_effective = self_term_effective

        return (
            opening_score,
            (
                100.0 * confidence / perfect_confidence
                if perfect_confidence > 0
                else 0.0
            ),
            100.0 * coverage,
            depth,
        )

    def compute_position_scores(
        self,
        *,
        telemetry: PositionCalcTelemetry | None = None,
        failure_policy: CoverageFailurePolicy = "raise",
        row_isolation: RowIsolationTelemetry | None = None,
    ) -> list[PositionScore]:
        """Direct position-score rows for the tree read model (g-tree-score-model).

        Iterates the selected scorer domain once, reusing this calculator's
        ``_metrics``/SCC-cut/weights/reachable caches (the same ones the named-root
        rows use), and emits only the rows the database needs:

        - in-book positions with mastery evidence at/below the FEN — full metrics;
        - connected observed off-book positions (not in ``OpeningGraph``) — metrics
          when evidence exists at/below, otherwise a no-data row so the API can
          distinguish a navigable observed off-book node from an unknown FEN.

        Static in-book positions with no evidence below are intentionally skipped:
        they are represented by ``OpeningGraph``, and the API returns no-data for an
        in-graph FEN absent from the batch. Score visibility is gated purely by
        ``has_mastery_below`` regardless of side to move, so a no-evidence user-turn
        row never surfaces the alpha/beta prior and a no-evidence opponent-turn leaf
        never surfaces ``_calc``'s perfect-looking ``(1.0, 1.0, 1.0, 0.0)`` result.
        """
        isolation = _row_isolation_collector(failure_policy, row_isolation)
        results: list[PositionScore] = []
        scoreable_count = 0
        off_book_count = 0
        for fen in sorted(self._domain):
            in_book = fen in self._book.nodes
            has_evidence = self.has_mastery_below(fen)
            if not has_evidence and in_book:
                # Static in-book no-evidence node: represented by OpeningGraph, not
                # materialized here.
                continue
            if not in_book:
                off_book_count += 1
            if has_evidence:
                scoreable_count += 1
                try:
                    opening_score, confidence, coverage, depth = self._direct_metrics(
                        fen
                    )
                except OpeningCoverageValidationError as error:
                    if isolation is None:
                        raise
                    isolation.record_position(error)
                    continue
                sample_size, game_count, last_practiced_at = self._aggregate_metadata(
                    fen
                )
                results.append(
                    PositionScore(
                        normalized_fen=fen,
                        player_color=self.player_color,
                        in_book=in_book,
                        has_evidence=True,
                        opening_score=opening_score,
                        confidence=confidence,
                        coverage=coverage,
                        weighted_depth=depth,
                        sample_size=sample_size,
                        game_count=game_count,
                        last_practiced_at=last_practiced_at,
                        computed_at=self.now,
                    )
                )
            else:
                # Connected observed off-book node with no evidence at/below: a
                # navigable no-data row, never a fabricated prior.
                results.append(
                    PositionScore(
                        normalized_fen=fen,
                        player_color=self.player_color,
                        in_book=False,
                        has_evidence=False,
                        opening_score=None,
                        confidence=None,
                        coverage=None,
                        weighted_depth=None,
                        sample_size=0,
                        game_count=0,
                        last_practiced_at=None,
                        computed_at=self.now,
                    )
                )
        if telemetry is not None:
            telemetry.domain_count = len(self._domain)
            telemetry.scoreable_position_count = scoreable_count
            telemetry.observed_off_book_row_count = off_book_count
            telemetry.persisted_row_count = len(results)
            telemetry.metric_key_count = len(self._metrics)
            telemetry.quarantined_position_row_count = (
                isolation.omitted_position_row_count if isolation is not None else 0
            )
        return results

    def _base_root_score(self, root: OpeningRoot) -> RootScore:
        key = _normalized(root.opening_key)
        opening_score, confidence, coverage, depth = self._direct_metrics(key)
        sample_size, game_count, last_practiced_at = self._aggregate_metadata(key)
        return RootScore(
            opening_key=root.opening_key,
            opening_name=root.opening_name,
            opening_family=root.opening_family,
            player_color=self.player_color,
            opening_score=opening_score,
            confidence=confidence,
            coverage=coverage,
            weighted_depth=depth,
            sample_size=sample_size,
            game_count=game_count,
            last_practiced_at=last_practiced_at,
            strongest_branch=None,
            weakest_branch=None,
            underexposed_branch=None,
            computed_at=self.now,
            debug_nodes=list(self.debug_nodes.values()) if self.debug else [],
        )

    def compute_roots(
        self,
        roots_to_compute: list[OpeningRoot],
        *,
        include_branch_summaries: bool,
        failure_policy: CoverageFailurePolicy = "raise",
        row_isolation: RowIsolationTelemetry | None = None,
    ) -> dict[str, RootScore]:
        isolation = _row_isolation_collector(failure_policy, row_isolation)
        scores: dict[str, RootScore] = {}
        for root in roots_to_compute:
            try:
                scores[root.opening_key] = self._base_root_score(root)
            except OpeningCoverageValidationError as error:
                if isolation is None:
                    raise
                isolation.record_root(error)
        if not include_branch_summaries:
            return scores

        enriched: dict[str, RootScore] = {}
        for root in roots_to_compute:
            if root.opening_key not in scores:
                continue
            score = scores[root.opening_key]
            score_reachable = self._score_reachable(_normalized(root.opening_key))
            coverage_reachable = self._coverage_reachable(
                _normalized(root.opening_key)
            )
            immediate = [
                scores[key]
                for key in sorted(root.child_keys)
                if key in scores and _normalized(key) in score_reachable
            ]
            strongest = (
                max(immediate, key=lambda item: (item.opening_score, item.opening_key))
                if immediate
                else None
            )
            weakest = (
                min(immediate, key=lambda item: (item.opening_score, item.opening_key))
                if immediate
                else None
            )
            underexposed_candidates = [
                scores[child_key]
                for child_key in sorted(root.child_keys)
                if child_key in scores
                and _normalized(child_key) in coverage_reachable
                and scores[child_key].coverage
                < 100.0 * (1.0 - _REPORT_FOLD_COVERAGE_EPSILON)
            ]
            underexposed = (
                min(
                    underexposed_candidates,
                    key=lambda item: (item.coverage, item.opening_key),
                )
                if underexposed_candidates
                else None
            )
            enriched[root.opening_key] = replace(
                score,
                strongest_branch=(
                    BranchSummary(
                        strongest.opening_key,
                        strongest.opening_name,
                        strongest.opening_score,
                    )
                    if strongest
                    else None
                ),
                weakest_branch=(
                    BranchSummary(
                        weakest.opening_key,
                        weakest.opening_name,
                        weakest.opening_score,
                    )
                    if weakest
                    else None
                ),
                underexposed_branch=(
                    BranchSummary(
                        underexposed.opening_key,
                        underexposed.opening_name,
                        1.0 - underexposed.coverage / 100.0,
                    )
                    if underexposed
                    else None
                ),
            )
        return enriched


def _select_named_roots(
    calculator: _SharedCalculator,
    named_roots: list[OpeningRoot],
    *,
    include_synthetic_root: bool,
) -> tuple[list[OpeningRoot], set[str]]:
    eligible = {
        root.opening_key
        for root in named_roots
        if calculator.has_mastery_below(root.opening_key)
    }
    selected = [root for root in named_roots if root.opening_key in eligible]
    if include_synthetic_root and not any(
        root.opening_key == SYNTHETIC_INITIAL_FEN for root in selected
    ):
        # Reuse the same calculator/DAG pass for the whole-repertoire hero row.
        selected = [_synthetic_initial_root(), *selected]
    return selected, eligible


def _populate_root_telemetry(
    telemetry: CalcTelemetry,
    calculator: _SharedCalculator,
    named_roots: list[OpeningRoot],
    result: dict[str, RootScore],
    row_isolation: RowIsolationTelemetry | None,
) -> None:
    telemetry.named_root_count = len(named_roots)
    telemetry.actual_key_count = sum(1 for key in calculator._metrics if not key[1])
    telemetry.perfect_key_count = sum(1 for key in calculator._metrics if key[1])
    telemetry.calculation_misses = calculator.calculation_misses
    telemetry.raw_middlegame_root_count = _raw_middlegame_root_count(named_roots)
    telemetry.unscored_root_count = sum(
        1 for root in named_roots if root.opening_key not in result
    )
    telemetry.quarantined_root_row_count = (
        row_isolation.omitted_root_row_count if row_isolation is not None else 0
    )


def _compute_scores(
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    config: RootCalcConfig | None,
    now: datetime | None,
    *,
    debug: bool,
    include_branch_summaries: bool,
    include_synthetic_root: bool,
    telemetry: CalcTelemetry | None,
    include_position_scores: bool,
    position_telemetry: PositionCalcTelemetry | None,
    failure_policy: CoverageFailurePolicy,
    row_isolation: RowIsolationTelemetry | None,
    routing_snapshot: DensifiedEdges,
) -> tuple[dict[str, RootScore], set[str], list[PositionScore]]:
    """Build one shared calculator and derive named-root and direct position rows.

    Single source of truth behind ``compute_all_root_scores`` (root rows only) and
    ``compute_all_scores`` (root + position rows). One ``_SharedCalculator`` per call
    means the named rows, the synthetic repertoire row, and the direct FEN rows all
    reuse the same ``_metrics``, score SCC cut, weights, and reachable caches.
    """
    config = config or RootCalcConfig()
    row_isolation = _row_isolation_collector(failure_policy, row_isolation)
    now = now or datetime.now(timezone.utc)
    named_roots = _iter_named_roots(roots)
    has_quality = any(node.quality_count > 0 for node in overlay.nodes.values())
    if not has_quality:
        # No quality evidence anywhere: no named root and no in-book position is
        # scoreable. Connected observed off-book positions still deserve navigable
        # no-data rows (so the API can tell them from unknown FENs), so only the
        # presence of such off-book endpoints justifies building the calculator on
        # the position path. Otherwise return before any calculator is built.
        need_off_book_rows = include_position_scores and bool(
            observed_off_book_fens(overlay, graph)
        )
        if not need_off_book_rows:
            # Populate telemetry with well-formed zeros (+ structural root counts)
            # so empty/low-evidence pairs get counters rather than None.
            if telemetry is not None:
                telemetry.named_root_count = len(named_roots)
                telemetry.raw_middlegame_root_count = _raw_middlegame_root_count(
                    named_roots
                )
                telemetry.unscored_root_count = len(named_roots)
            return {}, set(), []
    calculator = _SharedCalculator(
        player_color,
        graph,
        overlay,
        roots,
        config,
        now,
        debug=debug,
        routing_snapshot=routing_snapshot,
    )
    if has_quality:
        selected, eligible = _select_named_roots(
            calculator, named_roots, include_synthetic_root=include_synthetic_root
        )
        result = calculator.compute_roots(
            selected,
            include_branch_summaries=include_branch_summaries,
            failure_policy=failure_policy,
            row_isolation=row_isolation,
        )
    else:
        # No quality: emit no named-root rows and no synthetic repertoire row — only
        # the connected observed off-book no-data position rows computed below.
        eligible, result = set(), {}
    position_scores = (
        calculator.compute_position_scores(
            telemetry=position_telemetry,
            failure_policy=failure_policy,
            row_isolation=row_isolation,
        )
        if include_position_scores
        else []
    )
    if telemetry is not None:
        _populate_root_telemetry(
            telemetry, calculator, named_roots, result, row_isolation
        )
    return result, eligible, position_scores


def compute_all_root_scores(
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    config: RootCalcConfig | None = None,
    now: datetime | None = None,
    *,
    debug: bool = False,
    include_branch_summaries: bool = True,
    include_synthetic_root: bool = False,
    telemetry: CalcTelemetry | None = None,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
) -> tuple[dict[str, RootScore], set[str]]:
    result, eligible, _ = _compute_scores(
        player_color,
        graph,
        overlay,
        roots,
        config,
        now,
        debug=debug,
        include_branch_summaries=include_branch_summaries,
        include_synthetic_root=include_synthetic_root,
        telemetry=telemetry,
        include_position_scores=False,
        position_telemetry=None,
        failure_policy="raise",
        row_isolation=None,
        routing_snapshot=routing_snapshot,
    )
    return result, eligible


def compute_scoped_root_scores(
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    opening_keys: list[str] | tuple[str, ...],
    config: RootCalcConfig | None = None,
    now: datetime | None = None,
    *,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
) -> dict[str, RootScore]:
    """Score only the requested named roots from one reachability-closed domain.

    This is the terminal-delta fast path: it creates one shared calculator for the
    union of every coalesced session's played roots, emits no synthetic repertoire
    row or direct position rows, and skips branch summaries because the delta
    surface consumes only ``opening_score``.  Missing keys stay missing when the
    requested root has no mastery at/below it; callers must not fabricate the
    calculator prior as an ``after`` value.

    Seeding the calculator with the union, rather than looping over
    :func:`compute_root_score`, preserves shared traversal/SCC work and makes the
    result structurally equivalent to the corresponding entries from
    :func:`compute_all_root_scores`.
    """
    if not any(node.quality_count > 0 for node in overlay.nodes.values()):
        return {}

    requested: list[OpeningRoot] = []
    seen: set[str] = set()
    for opening_key in opening_keys:
        if opening_key in seen:
            continue
        seen.add(opening_key)
        root = roots.get_root(opening_key)
        if root is not None:
            requested.append(root)
    if not requested:
        return {}

    config = config or RootCalcConfig()
    now = now or datetime.now(timezone.utc)
    calculator = _SharedCalculator(
        player_color,
        graph,
        overlay,
        roots,
        config,
        now,
        seeds=[root.opening_key for root in requested],
        routing_snapshot=routing_snapshot,
    )
    selected = [
        root
        for root in requested
        if calculator.has_mastery_below(root.opening_key)
    ]
    return calculator.compute_roots(
        selected,
        include_branch_summaries=False,
    )


def compute_all_scores(
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    config: RootCalcConfig | None = None,
    now: datetime | None = None,
    *,
    debug: bool = False,
    include_branch_summaries: bool = True,
    include_synthetic_root: bool = False,
    telemetry: CalcTelemetry | None = None,
    position_telemetry: PositionCalcTelemetry | None = None,
    failure_policy: CoverageFailurePolicy = "raise",
    row_isolation: RowIsolationTelemetry | None = None,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
) -> tuple[dict[str, RootScore], set[str], list[PositionScore]]:
    """Named-root scores plus direct position-score rows from one shared traversal.

    The position-row generation path for the opening tree read model: it returns
    the same ``(scores, eligible)`` pair as :func:`compute_all_root_scores` together
    with the list of :class:`PositionScore` rows to persist for ``(batch_id,
    normalized_fen)`` lookup. Both share a single ``_SharedCalculator`` so named and
    direct metrics can never disagree. Coverage failures raise by default; the
    durable batch writer is the only production caller that explicitly selects
    ``failure_policy="isolate_rows"`` and supplies aggregate telemetry.
    """
    return _compute_scores(
        player_color,
        graph,
        overlay,
        roots,
        config,
        now,
        debug=debug,
        include_branch_summaries=include_branch_summaries,
        include_synthetic_root=include_synthetic_root,
        telemetry=telemetry,
        include_position_scores=True,
        position_telemetry=position_telemetry,
        failure_policy=failure_policy,
        row_isolation=row_isolation,
        routing_snapshot=routing_snapshot,
    )


def compute_root_score(
    opening_key: str,
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    config: RootCalcConfig | None = None,
    now: datetime | None = None,
    debug: bool = False,
    include_branch_summaries: bool = True,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
) -> RootScore:
    root = roots.get_root(opening_key)
    if root is None:
        raise ValueError(f"Unknown root: {opening_key}")
    config = config or RootCalcConfig()
    now = now or datetime.now(timezone.utc)
    calculator = _SharedCalculator(
        player_color,
        graph,
        overlay,
        roots,
        config,
        now,
        debug=debug,
        seeds=[opening_key],
        routing_snapshot=routing_snapshot,
    )
    selected = [
        candidate
        for candidate in _iter_named_roots(roots)
        if candidate.opening_key == opening_key
        or (
            calculator.has_mastery_below(candidate.opening_key)
            and _normalized(candidate.opening_key)
            in calculator._get_reachable(_normalized(opening_key))
        )
    ]
    return calculator.compute_roots(
        selected, include_branch_summaries=include_branch_summaries
    )[opening_key]


def compute_root_coverage_decay_sweep(
    opening_key: str,
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    decays: tuple[float, ...],
    *,
    visit_k: float | None = None,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
    now: datetime | None = None,
) -> dict[float, float]:
    """Evaluate one immutable coverage topology across calibration decays.

    ``visit_k=None`` gives displayed Coverage; a positive value gives the operand the
    report fold reads under ``RootCalcConfig(report_fold_visit_k=visit_k)``. ``now`` pins
    the clock for callers that may not read it; it does not change the result.
    """

    if roots.get_root(opening_key) is None:
        raise ValueError(f"Unknown root: {opening_key}")
    canonical_decays = tuple(
        RootCalcConfig(coverage_depth_decay=decay).coverage_depth_decay
        for decay in decays
    )
    visit_k = RootCalcConfig(report_fold_visit_k=visit_k).report_fold_visit_k
    calculator = _SharedCalculator(
        player_color,
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        now or datetime.now(timezone.utc),
        debug=False,
        seeds=[opening_key],
        routing_snapshot=routing_snapshot,
    )
    return {
        decay: calculator._coverage_fraction_at_decay(opening_key, decay)
        if visit_k is None
        else calculator._fold_coverage_fraction(
            opening_key, decay=decay, visit_k=visit_k
        )
        for decay in canonical_decays
    }
