"""Memory decay: the pure reducer, and how the scorer weighs it (g-retain-evidence)."""

from __future__ import annotations

import itertools
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app.opening_rootcalc as rootcalc
from app.fen import active_color
from app.opening_evidence import (
    EdgeEvidence,
    EvidenceOverlay,
    LiveAttempt,
    NodeEvidence,
    PracticeEpisode,
    ReviewAttempt,
)
from app.opening_retention import (
    RetentionParams,
    episode_outcome,
    reduce_episodes,
    retention_at,
)
from app.opening_rootcalc import (
    RootCalcConfig,
    _SharedCalculator,
    compute_all_root_scores,
    compute_all_scores,
    compute_root_score,
    compute_scoped_root_scores,
    root_calc_config_fingerprint,
)
from test_opening_rootcalc import _graph, _root, _roots, _san_line

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
ADAPTIVE = RetentionParams(mode="adaptive")
FIXED = RetentionParams(mode="fixed")


def _day(days: float) -> datetime:
    return T0 + timedelta(days=days)


def _live(loss=0, quality=1.0, number=1) -> LiveAttempt:
    return LiveAttempt(number, "e4", loss, quality, "session_eval")


def _review(passed=True, loss=0, review_id=1) -> ReviewAttempt:
    return ReviewAttempt(review_id, "e4", passed, loss)


_ids = itertools.count()


def _episode(day: float | None, passed: bool | None = True) -> PracticeEpisode:
    loss = {True: 0, False: 200, None: None}[passed]
    return PracticeEpisode(
        f"s{next(_ids)}", None if day is None else _day(day), live=(_live(loss),)
    )


def _state(episodes, params=ADAPTIVE, at=10_000.0):
    return reduce_episodes(episodes, params, _day(at)).state


# ---------------------------------------------------------------------------
# The curve
# ---------------------------------------------------------------------------


def test_the_half_life_is_a_true_half_life():
    state = _state([_episode(0)])
    assert state.half_life_days == 60.0
    assert [retention_at(state, _day(d)) for d in (0, 60, 120)] == [1.0, 0.5, 0.25]
    assert retention_at(state, _day(7)) == pytest.approx(0.922, abs=5e-4)
    assert retention_at(state, _day(30)) == pytest.approx(0.707, abs=5e-4)
    assert retention_at(state, _day(-3)) == 1.0


def test_spaced_successes_lengthen_the_half_life_and_cramming_does_not():
    spaced = _state([_episode(day) for day in (0, 7, 14, 21)])
    assert spaced.half_life_days == 81.0
    assert retention_at(spaced, _day(51)) == pytest.approx(0.774, abs=5e-4)
    crammed = _state([_episode(hour / 24) for hour in (0, 0.25, 0.5, 1)])
    assert crammed.half_life_days == 60.0
    assert crammed.anchor_at == _day(1 / 24)  # it still refreshes readiness
    assert _state([_episode(0), _episode(1)]).half_life_days == 61.0  # exactly a day


def test_growth_is_limited_by_the_half_life_itself_and_by_the_maximum():
    assert _state([_episode(0), _episode(1000)]).half_life_days == 120.0
    long = _state([_episode(day) for day in (0, 1000, 2000, 3000, 4000)])
    assert long.half_life_days == 365.0


@pytest.mark.parametrize("readiness, half_life", [(1.0, 1.0), (1.0, 0.75), (0.9, 0.75)])
def test_a_lapse_never_restores_readiness(readiness, half_life):
    params = replace(
        ADAPTIVE,
        lapse_readiness_multiplier=readiness,
        lapse_half_life_multiplier=half_life,
    )
    before = _state([_episode(0)], params)
    after = _state([_episode(0), _episode(60, False)], params)
    assert after.anchor_retention == pytest.approx(readiness * 0.5)
    assert after.half_life_days == 60.0 * half_life
    assert after.has_success and after.last_episode_at == _day(60)
    for day in (60, 61, 90, 400):
        assert retention_at(after, _day(day)) <= retention_at(before, _day(day)) + 1e-12
    repeated = _state([_episode(0)] + [_episode(d, False) for d in range(1, 40)], params)
    assert repeated.half_life_days == (60.0 if half_life == 1.0 else 30.0)
    # A later genuine success recovers.
    assert _state([_episode(0), _episode(60, False), _episode(70)], params).anchor_retention == 1.0


def test_a_first_episode_that_is_a_lapse_starts_from_full_readiness():
    state = _state([_episode(5, False)])
    assert (state.anchor_retention, state.half_life_days, state.has_success) == (
        1.0, 45.0, False,
    )
    # The first success after it starts from the initial half-life.
    assert _state([_episode(5, False), _episode(50)]).half_life_days == 60.0


def test_spacing_is_measured_from_the_previous_episode_of_any_outcome():
    """A pass an hour after a lapse must not earn the gap since the older success."""
    state = _state([_episode(0), _episode(40, False), _episode(40 + 1 / 24)])
    assert state.half_life_days == 45.0


def test_fixed_mode_applies_outcomes_with_a_constant_half_life():
    state = _state([_episode(0), _episode(30), _episode(90, False)], FIXED)
    assert (state.half_life_days, state.anchor_retention) == (60.0, 0.5)


def test_order_never_matters_and_ties_must_all_pass():
    episodes = [_episode(0), _episode(20, False), _episode(20), _episode(45), _episode(46)]
    results = {_state(order) for order in itertools.permutations(episodes)}
    assert len(results) == 1
    tied = _state([_episode(0), _episode(20, False), _episode(20)])
    assert tied == _state([_episode(0), _episode(20, False)])
    # The same instant written with another UTC offset is still a tie.
    shifted = replace(
        _episode(20), at=_day(20).astimezone(timezone(timedelta(hours=9)))
    )
    assert _state([_episode(0), _episode(20, False), shifted]) == tied


def test_gaps_are_elapsed_time_across_a_clock_change():
    """PostgreSQL drivers can return zoned times, whose plain difference is wall time."""
    zone = ZoneInfo("America/New_York")  # clocks went forward on 2026-03-08
    winter, spring = (datetime(2026, 3, day, 12, tzinfo=zone) for day in (7, 9))
    episodes = [replace(_episode(0), at=at) for at in (winter, spring)]
    assert _state(episodes).half_life_days == pytest.approx(60 + 47 / 24, rel=1e-12)


def test_unusable_episodes_are_counted_and_change_nothing():
    usable = [_episode(0), _episode(10)]
    noise = [_episode(None), _episode(5, None), _episode(30)]
    result = reduce_episodes(usable + noise, ADAPTIVE, _day(20))
    assert (result.applied, result.ungraded, result.untimed, result.future) == (2, 1, 1, 1)
    assert result.state == _state(usable)
    assert reduce_episodes(noise, ADAPTIVE, _day(20)).state is None
    assert reduce_episodes([], ADAPTIVE, _day(20)).state is None
    # An episode exactly at as_of counts.
    assert reduce_episodes([_episode(20)], ADAPTIVE, _day(20)).state is not None


def test_the_reducer_refuses_off_mode_and_naive_times():
    with pytest.raises(ValueError, match="off"):
        reduce_episodes([], RetentionParams(), T0)
    with pytest.raises(ValueError, match="timezone-aware"):
        reduce_episodes([], ADAPTIVE, T0.replace(tzinfo=None))


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "live, reviews, expected",
    [
        ([49], [], True),
        ([50], [], False),
        ([51], [True], False),
        ([10, 60], [], False),
        ([None], [], None),
        ([None], [True], True),
        ([None], [False], False),
        ([10, None], [], None),
        ([10, None], [True], True),
        ([None, 80], [True], False),
        ([10], [False], True),
        ([], [True, True], True),
        ([], [True, False], False),
        ([], [], None),
    ],
)
def test_srs_aligned_grading(live, reviews, expected):
    episode = PracticeEpisode(
        "s",
        T0,
        tuple(_live(loss, number=i) for i, loss in enumerate(live)),
        tuple(_review(passed, review_id=i) for i, passed in enumerate(reviews)),
    )
    assert episode_outcome(episode, ADAPTIVE) is expected


@pytest.mark.parametrize("policy", ["srs_aligned", "quality_threshold"])
def test_replacing_a_taken_back_failure_does_not_erase_it(policy):
    """The takeback deleted the failed d4; only its review is left beside the good e4."""
    params = replace(ADAPTIVE, outcome_policy=policy)
    failed = replace(_review(False, 200), move_san="d4")
    kept = PracticeEpisode("s", _day(30), (_live(),), (failed,))
    assert episode_outcome(kept, params) is False
    before = _state([_episode(0)], params)
    after = _state([_episode(0), kept], params)
    assert retention_at(after, _day(30)) == retention_at(before, _day(30)) < 1.0
    assert after.half_life_days == 45.0
    # A later review of the replacement does not erase it either.
    again = replace(kept, reviews=(failed, _review(True, review_id=2)))
    assert episode_outcome(again, params) is False
    # The live result still wins for the move it graded, and for a pass of another move.
    assert episode_outcome(replace(kept, reviews=(_review(False),)), params) is True
    passed = replace(failed, passed=True)
    assert episode_outcome(replace(kept, reviews=(passed,)), params) is True


@pytest.mark.parametrize("loss", range(0, 50, 7))
def test_a_reviewed_pass_stays_a_pass_when_its_live_move_arrives(loss):
    reviewed = PracticeEpisode("s", T0, reviews=(_review(True, loss),))
    played = PracticeEpisode("s", T0, live=(_live(loss, math.exp(-loss / 100)),))
    both = replace(reviewed, live=played.live)
    assert [episode_outcome(e, ADAPTIVE) for e in (reviewed, played, both)] == [True] * 3


def test_quality_threshold_uses_the_worst_live_quality_then_reviews():
    params = replace(ADAPTIVE, outcome_policy="quality_threshold", success_quality=0.63)
    graded = PracticeEpisode("s", T0, live=(_live(0, 0.9), _live(0, 0.63, 2)))
    assert episode_outcome(graded, params) is True
    assert episode_outcome(graded, replace(params, success_quality=0.8)) is False
    assert episode_outcome(PracticeEpisode("s", T0, reviews=(_review(False),)), params) is False
    # The discontinuity this arm exists to measure: an unchanged 49cp SRS pass lapses.
    flipped = PracticeEpisode("s", T0, (_live(49, math.exp(-0.49)),), (_review(True, 49),))
    assert episode_outcome(flipped, params) is False
    assert episode_outcome(flipped, ADAPTIVE) is True


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "on"},
        {"outcome_policy": "fsrs"},
        {"initial_half_life_days": 20.0},
        {"initial_half_life_days": 400.0},
        {"min_half_life_days": 0.0},
        {"min_spacing_days": 0.0},
        {"spacing_gain": -0.1},
        {"lapse_half_life_multiplier": 1.01},
        {"lapse_readiness_multiplier": -0.01},
        {"success_quality": math.nan},
        {"max_half_life_days": math.inf},
        {"max_half_life_days": 10**400},
    ],
)
def test_invalid_settings_are_refused_even_while_off(bad):
    with pytest.raises(ValueError):
        RetentionParams(**bad)
    with pytest.raises(ValueError):
        RootCalcConfig(**{f"retention_{name}": value for name, value in bad.items()})


def test_boolean_settings_are_refused():
    with pytest.raises(TypeError):
        RootCalcConfig(retention_spacing_gain=True)


def test_only_settings_that_can_change_a_score_reach_the_fingerprint():
    def fingerprint(**settings):
        return root_calc_config_fingerprint(
            RootCalcConfig(**{f"retention_{k}": v for k, v in settings.items()})
        )

    default = root_calc_config_fingerprint()
    assert fingerprint(initial_half_life_days=90, success_quality=0.8) == default
    adaptive = fingerprint(mode="adaptive")
    fixed = fingerprint(mode="fixed")
    assert len({default, adaptive, fixed}) == 3
    assert fingerprint(mode="adaptive", success_quality=0.8) == adaptive
    assert fingerprint(mode="adaptive", initial_half_life_days=60) == adaptive
    for knob in (
        {"min_half_life_days": 40}, {"max_half_life_days": 300}, {"min_spacing_days": 2},
        {"spacing_gain": 0.5}, {"lapse_half_life_multiplier": 1},
    ):
        assert fingerprint(mode="fixed", **knob) == fixed
        assert fingerprint(mode="adaptive", **knob) != adaptive
    for knob in ({"initial_half_life_days": 90}, {"lapse_readiness_multiplier": 0.9}):
        assert fingerprint(mode="fixed", **knob) != fixed
    threshold = fingerprint(mode="fixed", outcome_policy="quality_threshold")
    assert threshold != fixed
    assert threshold != fingerprint(
        mode="fixed", outcome_policy="quality_threshold", success_quality=0.8
    )


# ---------------------------------------------------------------------------
# The scorer
# ---------------------------------------------------------------------------

NOW = _day(500)
SUMS = {
    "branch_norm": "sums", "frontier_credit": "charge", "frontier_unprepared_credit": None,
    "readiness_ramp": "step", "readiness_ramp_k": None, "report_fold_visit_k": None,
}
RATIO = {**SUMS, "branch_norm": "ratio"}
SM_V2_7 = {
    **RATIO, "frontier_credit": "unprepared_charged", "frontier_unprepared_credit": 0.0,
    "readiness_ramp": "sessions", "readiness_ramp_k": 1.0, "report_fold_visit_k": 3.0,
}
ARMS = {
    "sums": SUMS,
    "sums-off": {**SUMS, "coverage_fold": "off"},
    "sums-gate-x-cov": {**SUMS, "coverage_fold": "gate_x_cov"},
    "ratio": RATIO,
    "ratio-share": {**RATIO, "branch_share": 0.7},
    "ratio-neutral": {**RATIO, "frontier_credit": "neutral"},
    "ratio-partial": {
        **RATIO, "frontier_credit": "unprepared_charged", "frontier_unprepared_credit": 0.4,
    },
    "sm-v2-7": SM_V2_7,
}
arms = pytest.mark.parametrize("arm", ARMS.values(), ids=ARMS)


def _config(arm=SUMS, mode="adaptive", **extra) -> RootCalcConfig:
    return RootCalcConfig(**{**arm, "retention_mode": mode, **extra})


class _World:
    """White's repertoire over played SAN lines; every played white move is good."""

    def __init__(self, *lines: str, sessions: int = 3) -> None:
        self.overlay = EvidenceOverlay(1, "white")
        paths = []
        for index, line in enumerate(lines):
            fens, ucis = _san_line(line.split())
            paths.append(ucis)
            ids = {f"{index}-{n}" for n in range(sessions)}
            for ply, uci in enumerate(ucis):
                key = (fens[ply], fens[ply + 1])
                edge = self.overlay.edges.setdefault(key, EdgeEvidence(*key, uci))
                edge.traversal_count += sessions
                edge.session_ids |= ids
                if active_color(fens[ply]) == "white":
                    edge.live_attempts += sessions
                    edge.live_passes += sessions
                    self.evidence(fens[ply], ids)
            if active_color(fens[-1]) == "white":
                self.evidence(fens[-1], ids)  # so no scored line ends unevidenced
        self.graph = _graph(paths)
        self.fens = _san_line(lines[0].split())[0]
        self.start = self.fens[0]

    def evidence(self, fen: str, ids: set[str], quality: float = 0.9) -> None:
        node = self.overlay.nodes.setdefault(fen, NodeEvidence(fen))
        node.live_attempts += len(ids)
        node.live_passes += len(ids)
        node.quality_count += len(ids)
        node.quality_sum += quality * len(ids)
        node.session_ids |= ids

    def practise(self, days_ago: float, *fens: str, passed: bool = True) -> "_World":
        for fen in fens or self.overlay.nodes:
            node = self.overlay.nodes[fen]
            sid = f"p{len(node.episodes)}"
            node.episodes[sid] = PracticeEpisode(
                sid, NOW - timedelta(days=days_ago), live=(_live(0 if passed else 200),)
            )
        return self

    def roots(self, *fens: str):
        return _roots(*(_root(fen) for fen in fens or (self.start,)))

    def score(self, config, fen=None, now=NOW, debug=False):
        fen = fen or self.start
        return compute_root_score(
            fen, "white", self.graph, self.overlay, self.roots(fen), config, now, debug
        )

    def calculator(self, config) -> _SharedCalculator:
        return _SharedCalculator(
            "white", self.graph, self.overlay, self.roots(), config, NOW
        )


LONG_LINE = (
    "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7 Re1 b5 Bb3 d6 c3 O-O h3 Nb8 d4 Nbd7"
)
BRANCHES = ("e4 e5 Nf3 Nc6", "e4 c5 Nf3 d6", "e4 e6", "d4 d5 c4 e6")
UNDECAYED = ("confidence", "coverage", "weighted_depth", "sample_size", "game_count",
             "last_practiced_at")


@arms
def test_evidence_mass_is_the_natural_score_when_everything_is_evidenced(arm):
    """``_evidence_shares`` must have an arm for every way ``_calc`` scores a position."""
    world = _World(*BRANCHES)
    # An unprepared position whose book continues, and a reply nobody has met.
    extra = [_san_line(line.split())[1] for line in (*BRANCHES, "e4 e6 d4 d5", "e4 g6 d4 d5")]
    world.graph = _graph(extra)
    calculator = world.calculator(_config(arm))
    checked = 0
    for fen in calculator._domain:
        reached = calculator._score_reachable(fen)
        complete = all(
            (node := world.overlay.nodes.get(item)) is not None and node.quality_count
            if active_color(item) == "white"
            else calculator._get_weights(item)
            for item in reached
        )
        mass = calculator._retention_mass(fen)
        score = calculator._calc(fen)[0]
        assert 0.0 <= mass.retained <= mass.evidence <= score + 1e-12
        if complete:
            assert mass.evidence == pytest.approx(score, rel=1e-12)
            checked += 1
    assert checked >= 3
    # The whole repertoire has an unmet reply, which only an ungated score credits.
    gated = arm.get("coverage_fold") != "off"
    root = calculator._retention_mass(world.start).evidence
    assert (root == pytest.approx(calculator._calc(world.start)[0])) is gated


@arms
@pytest.mark.parametrize("decisions", [1, 2, 5, 10])
def test_uniform_retention_scales_the_score_the_same_at_every_depth(arm, decisions):
    world = _World(" ".join(LONG_LINE.split()[: 2 * decisions])).practise(60)
    off = world.score(_config(arm, "off"))
    on = world.score(_config(arm))
    assert off.opening_score > 0 and off.retention is None
    assert on.retention.factor == pytest.approx(0.5, rel=1e-12)
    assert on.opening_score == pytest.approx(0.5 * off.opening_score, rel=1e-12)
    assert on.retention.undecayed_score == off.opening_score
    assert on.retention.decay_rate_points_per_day == pytest.approx(
        math.log(2) / 60 * on.opening_score
    )
    for name in UNDECAYED:
        assert getattr(on, name) == getattr(off, name)


@arms
def test_practice_today_or_unknown_history_changes_no_score(arm):
    off = _World(*BRANCHES).score(_config(arm, "off"))
    today = _World(*BRANCHES).practise(0).score(_config(arm))
    assert today.opening_score == off.opening_score
    assert today.retention.decay_rate_points_per_day > 0
    unknown = _World(*BRANCHES).score(_config(arm))
    assert unknown.opening_score == off.opening_score
    assert unknown.retention.decay_rate_points_per_day == 0.0


@pytest.mark.parametrize("lines", [
    ("Nf3 Nf6 Ng1 Ng8", "Nf3 Nf6 d4 d5"),  # returns to the start position
    ("e4 e5 Nf3 Nc6 d4 d6", "Nf3 Nc6 e4 e5 d4 d6"),  # two move orders, one position
], ids=["cycle", "transposition"])
@arms
def test_cycles_and_transpositions_share_memory_and_stay_bounded(arm, lines):
    world = _World(*lines).practise(120)
    # The book is acyclic, so a loop can only come from the moves played.
    world.graph = _graph([_san_line(lines[-1].split())[1]])
    calculator = world.calculator(_config(arm))
    for fen in calculator._domain:
        mass = calculator._retention_mass(fen)
        assert 0.0 <= mass.retained <= mass.evidence < math.inf
        if mass.evidence:
            assert mass.retained / mass.evidence == pytest.approx(0.25, rel=1e-12)
    off = world.score(_config(arm, "off")).opening_score
    assert world.score(_config(arm)).opening_score == pytest.approx(0.25 * off)


@pytest.mark.parametrize("idle, expected", [(60, 0.5), (120, 0.25)])
def test_an_untouched_deep_opening_fades_more_than_the_repertoire_above_it(idle, expected):
    world = _World(LONG_LINE)
    deep = world.fens[8]
    order = [fen for fen in world.fens if fen in world.overlay.nodes]
    split = order.index(deep)
    world.practise(0, *order[:split]).practise(idle, *order[split:])
    config = _config()
    assert world.score(config, deep).retention.factor == pytest.approx(expected)
    assert expected < world.score(config).retention.factor < 1.0


def test_a_position_can_fade_without_affecting_its_siblings():
    world = _World(*BRANCHES).practise(0)
    sicilian = _san_line("e4 c5".split())[0][2]
    before = world.calculator(_config())
    world.overlay.nodes[sicilian].episodes.clear()
    world.practise(365, sicilian)
    after = world.calculator(_config())
    for fen in world.overlay.nodes:
        old = before._local_retention(fen, NodeEvidence(fen))  # unknown history: 1.0
        new = after._local_retention(fen, world.overlay.nodes[fen]).retention
        assert (new < old.retention) is (fen == sicilian)


# -- the reported row -------------------------------------------------------


@pytest.mark.parametrize("arm", [SUMS, RATIO, ARMS["ratio-neutral"]])
def test_drop_user_rows_fade_with_their_children_only(arm):
    config = _config(arm, report_self_term="drop_user")
    world = _World("e4 e5 Nf3 Nc6")
    world.practise(0, *[fen for fen in world.overlay.nodes if fen != world.start])
    world.practise(120, world.start)
    row = world.score(config, debug=True)
    node = next(node for node in row.debug_nodes if node.fen == world.start)
    assert node.report_self_term_effective == "drop_user"
    assert row.retention.factor == 1.0
    kept = world.score(_config(arm))
    assert kept.retention.factor < 1.0
    # A row that cannot drop its own term fades with it.
    leaf = world.fens[-1]
    fallback = _World("e4 e5 Nf3 Nc6").practise(60).score(config, leaf, debug=True)
    assert fallback.debug_nodes[0].report_self_term_effective == "keep_fallback"
    assert fallback.retention.factor == pytest.approx(0.5)


def test_debug_output_separates_mastery_from_memory():
    world = _World("e4 e5 Nf3 Nc6").practise(60, _san_line([])[0][0])
    row = world.score(_config(), debug=True)
    off = world.score(_config(mode="off"), debug=True)
    nodes = {node.fen: node for node in row.debug_nodes}
    start = nodes[world.start]
    assert start.p_n == next(n for n in off.debug_nodes if n.fen == world.start).p_n
    assert (start.retention, start.retention_half_life_days) == (0.5, 60.0)
    assert start.retention_missing_history is False
    other = nodes[world.fens[2]]
    assert (other.retention, other.retention_missing_history) == (1.0, True)
    assert start.reported_score == row.opening_score
    assert all(node.retention is None for node in off.debug_nodes)


@arms
def test_reviews_alone_add_no_mass_and_no_row(arm):
    config = _config(arm)
    world = _World("e4 e5 Nf3 Nc6").practise(60)
    unscored = _san_line("e4 c5".split())[0][2]
    world.graph = _graph([_san_line(line.split())[1] for line in ("e4 e5 Nf3 Nc6", "e4 c5")])
    baseline = world.score(config)
    world.overlay.nodes[unscored] = NodeEvidence(
        unscored,
        review_attempts=1,
        review_passes=1,
        episodes={"r": PracticeEpisode("r", NOW, reviews=(_review(),))},
    )
    after = world.score(config)
    assert after.retention.factor == baseline.retention.factor == pytest.approx(0.5)
    assert after.opening_score == baseline.opening_score
    scores, _ = compute_all_root_scores(
        "white", world.graph, world.overlay, world.roots(unscored), config, NOW
    )
    assert scores == {}


# -- the derivative ----------------------------------------------------------


@arms
def test_the_rate_is_the_derivative_of_the_score(arm):
    world = _World(*BRANCHES)
    order = list(world.overlay.nodes)
    # Different ages and half-lives, a lapse, and one position left with no history,
    # which contributes a term that never decays.
    for index, fen in enumerate(order[:-1]):
        world.practise(110 + 12 * index, fen).practise(100 + 7 * index, fen)
    world.practise(40, order[0], passed=False)
    config = _config(arm)
    row = world.score(config)
    half_lives = {
        world.calculator(config)._local_retention(fen, world.overlay.nodes[fen]).half_life_days
        for fen in order
    }
    assert None in half_lives and len(half_lives) > 3
    step = timedelta(hours=1)
    later = world.score(config, now=NOW + step).opening_score
    earlier = world.score(config, now=NOW - step).opening_score
    assert later < row.opening_score < earlier
    slope = (earlier - later) / (2 / 24)
    assert row.retention.decay_rate_points_per_day == pytest.approx(slope, rel=1e-6)


def test_the_rate_survives_total_decay():
    world = _World("e4 e5 Nf3 Nc6").practise(60)
    row = world.score(_config(), now=NOW + timedelta(days=200_000))
    assert (row.opening_score, row.retention.decay_rate_points_per_day) == (0.0, 0.0)
    assert row.retention.undecayed_score > 0


# -- one replay per position --------------------------------------------------


@pytest.fixture
def replays(monkeypatch):
    calls: list[int] = []

    def counting(episodes, params, as_of):
        episodes = list(episodes)
        calls.append(len(episodes))
        return reduce_episodes(episodes, params, as_of)

    monkeypatch.setattr(rootcalc, "reduce_episodes", counting)
    return calls


def test_each_position_is_replayed_once_per_scoring_call(replays):
    world = _World(*BRANCHES)
    for index in range(400):  # one episode per game at the start position
        world.practise(400 - index, world.start)
    keys = [world.start, *(_san_line(line.split())[0][1] for line in ("e4", "d4"))]
    roots = world.roots(*keys)
    evidenced = sum(node.quality_count > 0 for node in world.overlay.nodes.values())

    scoped = compute_scoped_root_scores(
        "white", world.graph, world.overlay, roots, keys, _config(), NOW
    )
    assert len(scoped) == 3 and len(replays) == evidenced
    assert sorted(replays)[-1] == 400 and sum(replays) == 400

    replays.clear()
    full, _, _ = compute_all_scores(
        "white", world.graph, world.overlay, roots, _config(), NOW, include_synthetic_root=True
    )
    assert len(replays) == evidenced
    for key in keys:
        assert full[key].opening_score == scoped[key].opening_score
        assert full[key].retention == scoped[key].retention


def test_off_mode_never_replays(replays):
    world = _World(*BRANCHES).practise(60)
    assert world.score(_config(mode="off")).retention is None
    assert replays == []


def test_nothing_is_reused_across_calls(replays):
    world = _World("e4 e5").practise(60)
    first = world.score(_config())
    assert world.score(_config(), now=NOW + timedelta(days=60)).opening_score < first.opening_score
    assert (
        world.score(_config(retention_initial_half_life_days=90)).opening_score
        > first.opening_score
    )
    world.practise(0)
    assert world.score(_config()).opening_score > first.opening_score
