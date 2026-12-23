"""Practice episodes in the evidence overlay, and the counts over them (g-retain-evidence)."""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.fen import active_color
from app.models import SessionMove
from app.opening_evidence import (
    EvidenceOverlay,
    LiveAttempt,
    NodeEvidence,
    PracticeEpisode,
    ReviewAttempt,
    overlay_evidence,
    overlay_evidence_with_active_prefix,
    raw_evidence_inputs_digest,
    reset_session_evidence_cache,
)
from app.opening_retention import RetentionParams, episode_outcome
from app.opening_retention_diagnostics import (
    grading_diagnostics,
    load_session_modes,
    loss_bucket,
)
from app.opening_roots import OpeningRoot, OpeningRoots
from test_opening_evidence import (
    FEN_E4,
    FEN_E4C5,
    FEN_E4E5,
    FEN_ROOT,
    RAW_E4,
    RAW_ROOT,
    _insert_blunder,
    _insert_line,
    _insert_position,
    _insert_review,
    _insert_session,
    _insert_user,
    branching_graph,  # noqa: F401  (fixture)
)

PARAMS = RetentionParams(mode="adaptive")
SOURCE_START = "2026-01-01 10:00:00"
PLAYED_START = "2026-02-01 10:00:00"
PLAYED_AT = datetime(2026, 2, 1, 10, tzinfo=timezone.utc)


@pytest.fixture
def db(db_session):
    _insert_user(db_session)
    return db_session


def _blunder(db, raw_fen=RAW_ROOT, color="white") -> int:
    """A blunder made in an old session that has no moves of its own here."""
    source = _insert_session(db, player_color=color, started_at=SOURCE_START)
    position = _insert_position(db, 1, raw_fen, uuid.uuid4().hex, active_color(raw_fen))
    return _insert_blunder(db, 1, position, source_session_id=source)


def _session(db, **values) -> str:
    return _insert_session(db, **{"started_at": PLAYED_START, **values})


def _episodes(db, graph, fen=FEN_ROOT, color="white"):
    node = overlay_evidence(db, 1, color, graph).nodes.get(fen)
    return node.episodes if node is not None else {}


def _review_of(db, blunder: int, sid: str, passed: bool, san: str) -> None:
    _insert_review(db, blunder, sid, passed)
    db.execute(
        text(
            "UPDATE blunder_reviews SET move_played_san = :san"
            " WHERE id = (SELECT MAX(id) FROM blunder_reviews)"
        ),
        {"san": san},
    )
    db.commit()


def _set_loss(db, sid: str, loss: int | None) -> None:
    db.execute(
        text("UPDATE session_moves SET eval_delta = :loss WHERE session_id = :sid"),
        {"loss": loss, "sid": sid},
    )
    db.commit()


# ---------------------------------------------------------------------------
# What becomes an episode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("loss, passes", [(49, True), (50, False), (51, False), (-30, True)])
def test_a_live_move_is_graded_by_its_recorded_loss(db, branching_graph, loss, passes):  # noqa: F811
    sid = _session(db)
    _insert_line(db, sid, ["e2e4"], eval_delta=loss)
    (episode,) = _episodes(db, branching_graph).values()
    assert (episode.session_id, episode.at) == (sid, PLAYED_AT)
    assert [(a.move_san, a.loss_cp) for a in episode.live] == [("e4", max(loss, 0))]
    assert episode_outcome(episode, PARAMS) is passes


def test_quality_without_a_recorded_loss_is_never_turned_into_one(db, branching_graph):  # noqa: F811
    _insert_line(db, _session(db), ["e2e4"], eval_delta=None, eval_cp=-200, best_move_eval_cp=30)
    node = overlay_evidence(db, 1, "white", branching_graph).nodes[FEN_ROOT]
    assert node.quality_count == 1
    (episode,) = node.episodes.values()
    assert episode.live[0].quality is not None and episode.live[0].loss_cp is None
    assert episode_outcome(episode, PARAMS) is None


def test_a_position_repeated_in_one_session_is_one_episode(db, branching_graph):  # noqa: F811
    line = ["g1f3", "g8f6", "f3g1", "f6g8", "e2e4", "e7e5"]
    first, second = _session(db), _session(db)
    _insert_line(db, first, line)
    _insert_line(db, second, line)
    node = overlay_evidence(db, 1, "white", branching_graph).nodes[FEN_ROOT]
    assert set(node.episodes) == {first, second}
    assert [a.move_san for a in node.episodes[first].live] == ["Nf3", "e4"]
    assert node.quality_count == 4  # quality still counts every move


@pytest.mark.parametrize(
    "values",
    [
        {"status": "active", "ended_at": None},
        {"status": "abandoned"},
        {
            "status": "active", "ended_at": None, "session_mode": "drill",
            "is_rated": False, "drill_state": "failed", "drill_terminal_reason": "off_route",
        },
    ],
    ids=["active", "abandoned", "off-route"],
)
def test_a_review_counts_without_an_eligible_game(db, branching_graph, values):  # noqa: F811
    blunder = _blunder(db)
    baseline = overlay_evidence(db, 1, "white", branching_graph)
    sid = _session(db, **values)
    _insert_line(db, sid, ["e2e4"])
    _insert_review(db, blunder, sid, passed=True)
    overlay = overlay_evidence(db, 1, "white", branching_graph)
    (episode,) = overlay.nodes[FEN_ROOT].episodes.values()
    assert (episode.session_id, episode.at, episode.live) == (sid, PLAYED_AT, ())
    assert episode_outcome(episode, PARAMS) is True
    # Nothing that mastery, Coverage or Games read has moved.
    node = overlay.nodes[FEN_ROOT]
    assert (node.quality_count, node.live_attempts, node.session_ids) == (0, 0, set())
    assert (overlay.edges, overlay.source_counts) == (baseline.edges, baseline.source_counts)


def test_an_episode_is_dated_by_the_review_session(db, branching_graph):  # noqa: F811
    """Not by the game the mistake came from, and not by the review's own timestamp."""
    _insert_review(db, _blunder(db), _session(db), True, reviewed_at="2026-02-01 10:40:00")
    (episode,) = _episodes(db, branching_graph).values()
    assert episode.at == PLAYED_AT


@pytest.mark.parametrize("owner, color", [(2, "white"), (1, "black")])
def test_a_review_from_a_mismatched_session_is_not_recall(db, branching_graph, owner, color):  # noqa: F811
    _insert_user(db, 2)
    _insert_review(db, _blunder(db), _session(db, user_id=owner, player_color=color), True)
    node = overlay_evidence(db, 1, "white", branching_graph).nodes[FEN_ROOT]
    assert node.review_attempts == 1  # the existing counter keeps its meaning
    assert node.episodes == {}


def test_only_positions_the_player_moves_from_get_episodes(db, branching_graph):  # noqa: F811
    blunder = _blunder(db, RAW_E4)  # Black to move, in a White repertoire
    sid = _session(db)
    _insert_line(db, sid, ["e2e4", "e7e5", "g1f3"])
    _insert_review(db, blunder, sid, True)
    overlay = overlay_evidence(db, 1, "white", branching_graph)
    assert overlay.nodes[FEN_E4].review_attempts == 1
    with_episodes = {fen for fen, node in overlay.nodes.items() if node.episodes}
    assert with_episodes == {FEN_ROOT, FEN_E4E5}
    assert {active_color(fen) for fen in with_episodes} == {"white"}


@pytest.mark.parametrize("live_first", [True, False])
@pytest.mark.parametrize(
    "passed, loss, expected", [(True, 10, True), (True, 80, False), (False, 10, True)]
)
def test_a_review_and_its_live_move_are_one_episode(
    db, branching_graph, live_first, passed, loss, expected  # noqa: F811
):
    """Either can be stored first. The live loss decides once it is there."""
    blunder, sid = _blunder(db), _session(db)
    steps = [
        lambda: _insert_line(db, sid, ["e2e4"], eval_delta=loss),
        lambda: _review_of(db, blunder, sid, passed, "e4"),
    ]
    first, second = steps if live_first else reversed(steps)
    first()
    (before,) = _episodes(db, branching_graph).values()
    second()
    (episode,) = _episodes(db, branching_graph).values()
    assert (episode.session_id, episode.at) == (before.session_id, before.at)
    assert (len(episode.live), len(episode.reviews)) == (1, 1)
    assert episode_outcome(episode, PARAMS) is expected


def test_a_failed_review_outlives_the_move_that_was_taken_back(db, branching_graph):  # noqa: F811
    """A takeback deletes the move, keeps its review, and records no new one."""
    blunder, sid = _blunder(db), _session(db)
    _insert_line(db, sid, ["d2d4"], eval_delta=200)
    _review_of(db, blunder, sid, False, "d4")
    db.execute(text("DELETE FROM session_moves WHERE session_id = :sid"), {"sid": sid})
    _insert_line(db, sid, ["e2e4"], eval_delta=0)
    overlay = overlay_evidence(db, 1, "white", branching_graph)
    (episode,) = overlay.nodes[FEN_ROOT].episodes.values()
    assert [a.move_san for a in episode.live] == ["e4"]
    assert episode_outcome(episode, PARAMS) is False
    assert grading_diagnostics(overlay, {}).taken_back_failures == 1


def test_a_corrected_loss_regrades_the_episode(db, branching_graph):  # noqa: F811
    sid = _session(db)
    _insert_line(db, sid, ["e2e4"], eval_delta=10, eval_cp=20, best_move_eval_cp=30)
    outcomes = []
    for loss in (10, 90, None, 20):
        _set_loss(db, sid, loss)
        (episode,) = _episodes(db, branching_graph).values()
        outcomes.append(episode_outcome(episode, PARAMS))
    assert outcomes == [True, False, None, True]


def test_an_active_prefix_adds_its_episode_to_that_overlay_only(db, branching_graph):  # noqa: F811
    past = _session(db)
    _insert_line(db, past, ["e2e4", "e7e5"])
    active = _session(db, status="active", ended_at=None)
    _insert_line(db, active, ["e2e4", "c7c5"], eval_delta=70)
    rows = [
        row
        for row in db.query(SessionMove).order_by(SessionMove.id).all()
        if str(row.session_id) == active
    ]
    combined = overlay_evidence_with_active_prefix(
        db, 1, "white", branching_graph, rows, through_ply=2, session_ts=PLAYED_AT
    )
    assert combined is not None
    episodes = combined.nodes[FEN_ROOT].episodes
    assert len(episodes) == 2 and past in episodes
    (added,) = [episode for key, episode in episodes.items() if key != past]
    assert (added.at, added.live[0].loss_cp) == (PLAYED_AT, 70)
    assert set(_episodes(db, branching_graph)) == {past}


def test_episodes_survive_the_replay_cache(db, branching_graph):  # noqa: F811
    sid = _session(db)
    _insert_line(db, sid, ["e2e4", "e7e5", "g1f3"], eval_delta=33)
    _insert_review(db, _blunder(db), sid, False)
    cold = overlay_evidence(db, 1, "white", branching_graph)
    db.commit()
    warm = overlay_evidence(db, 1, "white", branching_graph)
    reset_session_evidence_cache()
    restarted = overlay_evidence(db, 1, "white", branching_graph)
    assert restarted.replay_cache_stats.raw_derivations == 0
    assert cold.nodes == warm.nodes == restarted.nodes
    assert len(cold.nodes[FEN_ROOT].episodes) == 1


# ---------------------------------------------------------------------------
# Freshness: every column an episode reads is in the digest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE blunder_reviews SET passed = 0",
        "UPDATE blunder_reviews SET eval_delta_cp = 51",
        "UPDATE blunder_reviews SET move_played_san = 'd4'",
        "UPDATE blunder_reviews SET session_id = :other",
        "UPDATE game_sessions SET started_at = '2026-02-02 10:00:00' WHERE id = :sid",
        "UPDATE game_sessions SET player_color = 'black' WHERE id = :sid",
        "UPDATE game_sessions SET user_id = 2 WHERE id = :sid",
        "UPDATE session_moves SET eval_delta = 51 WHERE session_id = :other",
    ],
)
def test_every_input_of_an_episode_is_in_the_digest(db, branching_graph, statement):  # noqa: F811
    _insert_user(db, 2)
    other = _session(db)
    _insert_line(db, other, ["e2e4"])
    sid = _session(db, status="active", ended_at=None)
    _insert_review(db, _blunder(db), sid, True)
    digest = raw_evidence_inputs_digest(db, 1, "white")
    episodes = _episodes(db, branching_graph)
    ids = {"sid": sid, "other": other}
    db.execute(text(statement), {k: v for k, v in ids.items() if f":{k}" in statement})
    db.commit()
    assert _episodes(db, branching_graph) != episodes
    assert raw_evidence_inputs_digest(db, 1, "white") != digest


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

_ids = itertools.count(1)


def _live(loss, san="e4", quality=0.9, source="session_eval", number=1):
    return LiveAttempt(number, san, loss, quality, source)


def _review(passed, loss, san="e4"):
    return ReviewAttempt(next(_ids), san, passed, loss)


def _overlay(**by_fen) -> EvidenceOverlay:
    overlay = EvidenceOverlay(1, "white")
    for fen, groups in by_fen.items():
        node = overlay.nodes[FENS[fen]] = NodeEvidence(FENS[fen])
        for live, reviews in groups:
            sid = f"s{next(_ids)}"
            node.episodes[sid] = PracticeEpisode(sid, PLAYED_AT, tuple(live), tuple(reviews))
    return overlay


FENS = {"root": FEN_ROOT, "open": FEN_E4E5, "sicilian": FEN_E4C5}


@pytest.mark.parametrize(
    "loss, label",
    [(None, "missing"), (0, "0-24"), (39, "25-39"), (49, "40-49"), (50, "50-59"),
     (60, "60-99"), (100, "100+")],
)
def test_loss_buckets_split_at_the_pass_boundary(loss, label):
    assert loss_bucket(loss) == label


def test_likely_duplicates_are_separated_from_ambiguous_groups():
    overlay = _overlay(root=[
        ([_live(10)], [_review(True, 10)]),  # agree
        ([_live(52)], [_review(True, 48)]),  # one move, two verdicts
        ([_live(None)], [_review(False, 90)]),  # no live grade
        ([_live(10, san="d4")], [_review(False, 90)]),  # another move
        ([_live(10), _live(70, number=5)], [_review(True, 10)]),  # which one was reviewed?
        ([_live(10)], []),
        ([], [_review(True, 0)]),
    ])
    report = grading_diagnostics(overlay, {})
    assert (report.episodes, report.live_only, report.review_only) == (7, 1, 1)
    likely, ambiguous = report.likely_duplicate, report.ambiguous
    assert (likely.groups, ambiguous.groups) == (3, 2)
    assert likely.agreement == {
        ("unknown", "pass/pass"): 1,
        ("unknown", "pass/fail"): 1,
        ("unknown", "fail/unknown"): 1,
    }
    assert ambiguous.agreement == {
        ("unknown", "fail/pass"): 1, ("unknown", "pass/fail"): 1,
    }
    assert likely.live_loss[("pass/fail", "50-59")] == 1
    assert (sum(likely.live_loss.values()), sum(ambiguous.live_loss.values())) == (3, 3)
    assert report.taken_back_failures == 1  # the failed e4 beside a good d4
    assert (
        report.likely_duplicate_losses_compared, report.likely_duplicate_losses_differ
    ) == (2, 1)


def test_reviews_that_contradict_their_own_loss_are_counted():
    report = grading_diagnostics(_overlay(root=[
        ([], [_review(True, 49), _review(True, 50), _review(False, 49), _review(False, None)]),
    ]), {})
    assert (report.reviews, report.reviews_without_loss) == (4, 1)
    assert (report.review_pass_with_failing_loss, report.review_fail_with_passing_loss) == (1, 1)
    assert report.review_loss == {"40-49": 2, "50-59": 1, "missing": 1}


def test_quality_without_loss_is_split_by_mode_and_source(branching_graph):  # noqa: F811
    overlay = _overlay(
        root=[([_live(10)], [])],
        open=[
            ([_live(None, source="analysis_cache")], []),
            ([_live(None)], []),
            ([_live(None, quality=None, source=None)], []),  # nothing to grade at all
        ],
        sicilian=[([_live(10)], [])],
    )
    ids = list(overlay.nodes[FEN_E4E5].episodes)
    roots = {
        fen: OpeningRoot(
            opening_key=fen, opening_name=fen, opening_family=fen, eco="A00", depth=0,
            parent_keys=frozenset(), child_keys=frozenset(),
        )
        for fen in (FEN_ROOT, FEN_E4E5, FEN_E4C5)
    }
    report = grading_diagnostics(
        overlay,
        {ids[0]: "drill", ids[1]: "normal"},
        graph=branching_graph,
        roots=OpeningRoots(roots, {}),
    )
    assert report.quality_without_loss == {
        ("drill", "analysis_cache"): 1, ("normal", "session_eval"): 1,
    }
    assert sum(report.quality_observations.values()) == 4
    assert report.positions_without_loss == 1
    assert report.roots_without_loss == 2  # the position itself and the start above it
    assert (report.history_all.positions, report.history_all.largest) == (3, 3)
    assert (report.history_without_loss.positions, report.history_without_loss.median) == (1, 3.0)


def test_an_empty_overlay_reports_zeros(branching_graph):  # noqa: F811
    report = grading_diagnostics(EvidenceOverlay(1, "white"), {})
    assert (report.episodes, report.reviews, report.history_all.positions) == (0, 0, 0)
    assert report.roots_without_loss is None


def test_diagnostics_read_real_sessions_and_change_nothing(db, branching_graph):  # noqa: F811
    drill = _session(
        db, session_mode="drill", is_rated=False, drill_state="failed",
        drill_terminal_reason="accuracy",
    )
    _insert_line(db, drill, ["e2e4"], eval_delta=10)
    _review_of(db, _blunder(db), drill, True, "e4")
    overlay = overlay_evidence(db, 1, "white", branching_graph)
    modes = load_session_modes(db, overlay)
    assert modes == {drill: "drill"}
    report = grading_diagnostics(overlay, modes)
    assert report.likely_duplicate.agreement == {("drill", "pass/pass"): 1}
    assert overlay.nodes == overlay_evidence(db, 1, "white", branching_graph).nodes
    assert load_session_modes(db, EvidenceOverlay(1, "white")) == {}
