"""How well a position is still remembered, from its practice history (g-1u6de).

Pure functions: no database, no clock, no graph. ``app.opening_evidence`` supplies the
episodes and ``app.opening_rootcalc`` weighs the result into a score.

The model is a project heuristic with a true half-life, not a fitted FSRS model, and its
output is a readiness multiplier rather than a recall probability. Between episodes

    R(t) = A * 2 ** (-days_since_anchor / H)

so readiness is exactly half of ``A`` after ``H`` days. A success restores ``A`` to 1 and,
when practice was spaced, lengthens ``H``. A lapse carries the already decayed value
forward and shortens ``H``: failing can never restore readiness.

Switched off by default. Every default below is a proposal awaiting comparison
(g-retain-compare), not a selected value.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Iterable

from app.opening_evidence import PASS_THRESHOLD, PracticeEpisode

# Bump when the meaning of an ACTIVE configuration changes without a field changing.
RETENTION_MODEL_VERSION = "retention-v1"

# "off" leaves every score alone. "fixed" uses the same episodes with a constant
# half-life. "adaptive" also lengthens and shortens it.
RETENTION_MODES = frozenset({"off", "fixed", "adaptive"})

# "srs_aligned" grades a live move by the SRS rule (recorded loss under 50cp), so a pass
# stays a pass when its live move arrives. "quality_threshold" grades by continuous
# quality instead. It can turn that same pass into a lapse, and exists to measure that.
RETENTION_OUTCOME_POLICIES = frozenset({"srs_aligned", "quality_threshold"})

_UNIT_INTERVAL_FIELDS = (
    "lapse_half_life_multiplier",
    "lapse_readiness_multiplier",
    "success_quality",
)
_POSITIVE_FIELDS = (
    "initial_half_life_days",
    "min_half_life_days",
    "max_half_life_days",
    "min_spacing_days",
)


@dataclass(frozen=True)
class RetentionParams:
    """Validated retention settings. ``RootCalcConfig`` carries each as ``retention_*``."""

    mode: str = "off"
    initial_half_life_days: float = 60.0
    min_half_life_days: float = 30.0
    max_half_life_days: float = 365.0
    # A success at least this long after the previous episode lengthens the half-life by
    # ``spacing_gain`` times the gap, counting at most one current half-life of gap.
    min_spacing_days: float = 1.0
    spacing_gain: float = 1.0
    lapse_half_life_multiplier: float = 0.75
    # 1.0 carries the decayed value forward with no further penalty.
    lapse_readiness_multiplier: float = 1.0
    outcome_policy: str = "srs_aligned"
    # Read under "quality_threshold" only.
    success_quality: float = 0.63

    def __post_init__(self) -> None:
        if self.mode not in RETENTION_MODES:
            raise ValueError(
                f"retention mode must be one of {sorted(RETENTION_MODES)}; "
                f"got {self.mode!r}"
            )
        if self.outcome_policy not in RETENTION_OUTCOME_POLICIES:
            raise ValueError(
                "retention outcome_policy must be one of "
                f"{sorted(RETENTION_OUTCOME_POLICIES)}; got {self.outcome_policy!r}"
            )
        for item in fields(self):
            if item.name in ("mode", "outcome_policy"):
                continue
            value = getattr(self, item.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(
                    f"retention {item.name} must be a real number; got {value!r}"
                )
            try:
                # Adding 0.0 turns -0.0 into 0.0, so the two share one fingerprint.
                value = float(value) + 0.0
            except OverflowError:
                value = math.inf
            if not math.isfinite(value):
                raise ValueError(f"retention {item.name} must be finite")
            object.__setattr__(self, item.name, value)
        for name in _POSITIVE_FIELDS:
            if getattr(self, name) <= 0.0:
                raise ValueError(f"retention {name} must be > 0")
        for name in _UNIT_INTERVAL_FIELDS:
            if not 0.0 <= getattr(self, name) <= 1.0:
                raise ValueError(f"retention {name} must be within [0, 1]")
        if self.spacing_gain < 0.0:
            raise ValueError("retention spacing_gain must be >= 0")
        if not (
            self.min_half_life_days
            <= self.initial_half_life_days
            <= self.max_half_life_days
        ):
            raise ValueError(
                "retention half-lives must satisfy min <= initial <= max; got "
                f"{self.min_half_life_days!r}, {self.initial_half_life_days!r}, "
                f"{self.max_half_life_days!r}"
            )


def retention_fingerprint_tokens(params: RetentionParams) -> list[str]:
    """Fingerprint tokens for the settings that can change a score.

    Empty when off, so an off configuration keeps the fingerprint it had before retention
    existed. Settings the chosen mode or policy never reads are left out, so two
    configurations that score identically share a fingerprint.
    """
    if params.mode == "off":
        return []
    names = ["mode", "initial_half_life_days"]
    if params.mode == "adaptive":
        names += [
            "min_half_life_days",
            "max_half_life_days",
            "min_spacing_days",
            "spacing_gain",
            "lapse_half_life_multiplier",
        ]
    names += ["lapse_readiness_multiplier", "outcome_policy"]
    if params.outcome_policy == "quality_threshold":
        names.append("success_quality")
    return [f"retention_model={RETENTION_MODEL_VERSION!r}"] + [
        f"retention_{name}={getattr(params, name)!r}" for name in names
    ]


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------


def loss_passes(loss_cp: int | None) -> bool | None:
    """The SRS rule for one recorded loss. None when no loss was recorded."""
    return None if loss_cp is None else loss_cp < PASS_THRESHOLD


def review_outcome(episode: PracticeEpisode) -> bool | None:
    """True when every explicit review passed, None when there were none."""
    if not episode.reviews:
        return None
    return all(review.passed for review in episode.reviews)


def has_taken_back_failure(episode: PracticeEpisode) -> bool:
    """True when a failed review graded a move that is not among the live moves.

    Taking a move back deletes it but keeps its review, and the replacement move is not
    reviewed again. Such a review is the only record of a separate, failed attempt. With
    no live moves at all it is simply a failed review.
    """
    played = {attempt.move_san for attempt in episode.live}
    return any(
        not review.passed and review.move_san not in played
        for review in episode.reviews
    )


def episode_outcome(episode: PracticeEpisode, params: RetentionParams) -> bool | None:
    """Whether this episode counts as a success, a lapse (False) or neither (None).

    A live result takes precedence over a review of the SAME MOVE at that position in the
    same session. A failed review of another move is its own attempt, so the episode
    lapses whatever was played instead. Reviews otherwise decide only what the live moves
    leave open.
    """
    if has_taken_back_failure(episode):
        return False
    if params.outcome_policy == "quality_threshold":
        qualities = [
            attempt.quality for attempt in episode.live if attempt.quality is not None
        ]
        if qualities:
            return min(qualities) >= params.success_quality
        return review_outcome(episode)

    grades = [loss_passes(attempt.loss_cp) for attempt in episode.live]
    if False in grades:
        return False
    if grades and None not in grades:
        return True
    return review_outcome(episode)


# ---------------------------------------------------------------------------
# Memory state
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RetentionState:
    """The curve after the latest applied episode."""

    anchor_at: datetime
    anchor_retention: float
    half_life_days: float
    last_episode_at: datetime
    has_success: bool


@dataclass(frozen=True, slots=True)
class RetentionReduction:
    """One position's state plus what was left out of it.

    ``state`` is None when nothing usable remained. Such a position keeps its full
    readiness: missing history is not evidence of forgetting.
    """

    state: RetentionState | None
    applied: int
    ungraded: int
    untimed: int
    future: int


def _days(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds() / 86400.0


def _require_aware(as_of: datetime) -> None:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("retention needs a timezone-aware as_of")


def retention_at(state: RetentionState, as_of: datetime) -> float:
    """Readiness in [0, 1]. A time before the anchor reads as the anchor itself."""
    elapsed = max(0.0, _days(state.anchor_at, as_of))
    return state.anchor_retention * 2.0 ** (-elapsed / state.half_life_days)


def _apply(
    state: RetentionState | None, at: datetime, passed: bool, params: RetentionParams
) -> RetentionState:
    adaptive = params.mode == "adaptive"
    if not passed:
        half_life = params.initial_half_life_days
        readiness = 1.0
        if state is not None:
            half_life = state.half_life_days
            readiness = retention_at(state, at)
        if adaptive:
            half_life = max(
                params.min_half_life_days, params.lapse_half_life_multiplier * half_life
            )
        return RetentionState(
            anchor_at=at,
            anchor_retention=params.lapse_readiness_multiplier * readiness,
            half_life_days=half_life,
            last_episode_at=at,
            has_success=state is not None and state.has_success,
        )

    # A first success starts from the initial half-life, whatever lapses came before it.
    half_life = params.initial_half_life_days
    if state is not None and state.has_success:
        half_life = state.half_life_days
        # Measured from the previous episode of ANY outcome. Measuring from the previous
        # success would let a pass right after a lapse earn the whole older gap.
        gap = _days(state.last_episode_at, at)
        if adaptive and gap >= params.min_spacing_days:
            half_life = min(
                params.max_half_life_days,
                half_life + params.spacing_gain * min(gap, half_life),
            )
    return RetentionState(
        anchor_at=at,
        anchor_retention=1.0,
        half_life_days=half_life,
        last_episode_at=at,
        has_success=True,
    )


def reduce_episodes(
    episodes: Iterable[PracticeEpisode], params: RetentionParams, as_of: datetime
) -> RetentionReduction:
    """Replay a position's episodes, in time order, into its state at ``as_of``.

    The order of ``episodes`` does not matter. Episodes at exactly the same time become
    one event that succeeds only if all of them did, so no arbitrary tie-break can invent
    elapsed time or a recovery. Episodes after ``as_of`` are ignored, as are ungraded ones,
    which neither earn strength nor count as practice when the next gap is measured.
    """
    if params.mode == "off":
        raise ValueError("retention is off; there is no state to reduce")
    _require_aware(as_of)
    outcomes: dict[datetime, bool] = {}
    applied = ungraded = untimed = future = 0
    for episode in episodes:
        if episode.at is None:
            untimed += 1
            continue
        if episode.at > as_of:
            future += 1
            continue
        passed = episode_outcome(episode, params)
        if passed is None:
            ungraded += 1
            continue
        applied += 1
        at = episode.at.astimezone(timezone.utc)
        outcomes[at] = outcomes.get(at, True) and passed

    state: RetentionState | None = None
    for at in sorted(outcomes):
        state = _apply(state, at, outcomes[at], params)
    return RetentionReduction(state, applied, ungraded, untimed, future)
