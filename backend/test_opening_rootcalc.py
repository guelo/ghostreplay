import copy
import json
import math
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import cache
from itertools import pairwise
from pathlib import Path

import chess
import pytest

from app.drill_steering import post_root_structural_moves
from app.fen import active_color, normalize_fen
from app.opening_densify import RoutingView
from app.opening_evidence import EdgeEvidence, EvidenceOverlay, NodeEvidence
from app.opening_graph import OpeningGraph, OpeningGraphNode, get_opening_graph
from app.opening_rootcalc import (
    BRANCH_NORM_MODES,
    FRONTIER_CREDIT_MODES,
    PAST_BOOK_REPLY_MODES,
    READINESS_RAMP_MODES,
    REPORT_FOLD_SCOPES,
    REPORT_SCORER_CONTRACT_ID,
    REPORT_SELF_TERM_MODES,
    SYNTHETIC_INITIAL_FEN,
    SYNTHETIC_ROOT_FAMILY,
    SYNTHETIC_ROOT_NAME,
    CalcTelemetry,
    OpeningCoverageValidationError,
    PositionCalcTelemetry,
    RowIsolationTelemetry,
    RootCalcConfig,
    _normalized,
    _SharedCalculator,
    compute_all_root_scores,
    compute_all_scores,
    compute_root_coverage_decay_sweep,
    compute_root_score,
    compute_scoped_root_scores,
    root_calc_config_fingerprint,
)
from app.opening_roots import OpeningRoot, OpeningRoots
import scripts.sign_test_opening_score as sign_test
from app.opening_transposition_artifact import DensificationError, DensifiedEdges


def _fen(board: chess.Board) -> str:
    return normalize_fen(board.fen())


def _positions(moves: list[str]) -> list[str]:
    board = chess.Board()
    result = [_fen(board)]
    for uci in moves:
        board.push_uci(uci)
        result.append(_fen(board))
    return result


def _san_line(sans: list[str]) -> tuple[list[str], list[str]]:
    board = chess.Board()
    fens = [_fen(board)]
    ucis: list[str] = []
    for san in sans:
        move = board.parse_san(san)
        ucis.append(move.uci())
        board.push(move)
        fens.append(_fen(board))
    return fens, ucis


def _played_node(fen: str, **values) -> NodeEvidence:
    """Node evidence as the builder leaves it: played evidence names its sessions, here
    one per move, and review-only evidence names none."""
    count = max(values.get("live_attempts", 0), values.get("quality_count", 0))
    values.setdefault("session_ids", {f"s{i}" for i in range(count)})
    return NodeEvidence(fen, **values)


def _played_edge(parent: str, child: str, uci: str, **values) -> EdgeEvidence:
    """Edge evidence with one session per traversal, like :func:`_played_node`."""
    count = values.get("traversal_count", 0)
    values.setdefault("session_ids", {f"s{i}" for i in range(count)})
    return EdgeEvidence(parent, child, uci, **values)


def _played_line_overlay(sans: list[str], player_color: str) -> EvidenceOverlay:
    fens, ucis = _san_line(sans)
    overlay = EvidenceOverlay(1, player_color)
    for ply, uci in enumerate(ucis):
        parent, child = fens[ply], fens[ply + 1]
        edge = overlay.edges.setdefault(
            (parent, child), EdgeEvidence(parent, child, uci)
        )
        edge.traversal_count += 1
        edge.session_ids.add("line")
        if active_color(parent) == player_color:
            edge.live_attempts += 1
            edge.live_passes += 1
            edge.quality_sum += 0.9
            edge.quality_count += 1
            node = overlay.nodes.setdefault(parent, NodeEvidence(parent))
            node.live_attempts += 1
            node.live_passes += 1
            node.quality_sum += 0.9
            node.quality_count += 1
            node.session_ids.add("line")
    return overlay


def _assert_coverage_invariants(calculator: _SharedCalculator) -> None:
    cap = 1.0 / (1.0 - calculator.config.coverage_depth_decay)
    for earned, available in calculator._coverage_masses.values():
        assert 0.0 <= earned <= available + 1e-9
        assert available < cap + 1e-9


def test_coverage_decay_sweep_matches_independent_public_scores():
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    root, played = _positions(["e2e4"])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(root, played)] = _played_edge(
        root, played, "e2e4", traversal_count=1
    )
    decays = (0.5, 0.79, 0.95)
    swept = compute_root_coverage_decay_sweep(
        root, "white", graph, overlay, roots, decays
    )
    for decay in decays:
        direct = compute_root_score(
            root,
            "white",
            graph,
            overlay,
            roots,
            RootCalcConfig(coverage_depth_decay=decay),
        )
        assert swept[decay] == pytest.approx(direct.coverage / 100.0)


def _graph(paths: list[list[str]]) -> OpeningGraph:
    nodes: dict[str, OpeningGraphNode] = {}
    root_fen = _fen(chess.Board())
    for moves in paths:
        board = chess.Board()
        parent = _fen(board)
        nodes.setdefault(parent, OpeningGraphNode(parent, active_color(parent)))
        for uci in moves:
            board.push_uci(uci)
            child = _fen(board)
            nodes.setdefault(child, OpeningGraphNode(child, active_color(child)))
            nodes[parent].children[uci] = child
            nodes[child].parents.add((parent, uci))
            parent = child
    return OpeningGraph(nodes, root_fen)


def test_post_root_steering_matches_real_scorer_structural_sets():
    parent = _positions(["g1f3", "d7d5"])[2]
    reference_child = _positions(["g1f3", "d7d5", "c2c4"])[3]
    overlay_child = _positions(["g1f3", "d7d5", "d2d4"])[3]
    assert overlay_child == _positions(["d2d4", "d7d5", "g1f3"])[3]
    graph = _graph(
        [
            ["g1f3", "d7d5", "c2c4"],
            ["d2d4", "d7d5", "g1f3"],
        ]
    )
    routing_snapshot = DensifiedEdges(((parent, "d2d4", overlay_child),))
    calculator = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        _roots(_root(parent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[parent],
        routing_snapshot=routing_snapshot,
    )

    served = post_root_structural_moves(
        RoutingView(graph, routing_snapshot),
        parent,
    )

    assert reference_child in calculator._reference_children(parent)
    assert {move.resulting_fen for move in served} == set(
        calculator._reference_children(parent)
    )
    assert overlay_child in calculator._coverage_structural_children(parent)
    assert overlay_child not in {move.resulting_fen for move in served}


def test_post_root_overlay_fallback_is_in_real_scorer_coverage_set():
    parent = _positions(["g1f3", "d7d5"])[2]
    overlay_child = _positions(["g1f3", "d7d5", "d2d4"])[3]
    assert overlay_child == _positions(["d2d4", "d7d5", "g1f3"])[3]
    graph = _graph(
        [
            ["g1f3", "d7d5"],
            ["d2d4", "d7d5", "g1f3"],
        ]
    )
    routing_snapshot = DensifiedEdges(((parent, "d2d4", overlay_child),))
    calculator = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        _roots(_root(parent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[parent],
        routing_snapshot=routing_snapshot,
    )

    served = post_root_structural_moves(
        RoutingView(graph, routing_snapshot),
        parent,
    )

    assert [move.resulting_fen for move in served] == [overlay_child]
    assert overlay_child in calculator._coverage_structural_children(parent)


def _root(
    fen: str,
    name: str = "Test",
    *,
    parents: set[str] | None = None,
    children: set[str] | None = None,
) -> OpeningRoot:
    return OpeningRoot(
        opening_key=fen,
        opening_name=name,
        opening_family="Test Family",
        eco=None,
        depth=0,
        parent_keys=frozenset(parents or ()),
        child_keys=frozenset(children or ()),
    )


def _roots(*items: OpeningRoot) -> OpeningRoots:
    return OpeningRoots(
        {item.opening_key: item for item in items},
        {item.opening_key: frozenset([item.opening_key]) for item in items},
    )


def _quality(
    fen: str,
    value: float,
    count: int = 1,
    *,
    at: datetime | None = None,
) -> NodeEvidence:
    return _played_node(
        fen,
        live_attempts=count,
        quality_sum=value,
        quality_count=count,
        last_live_at=at,
    )


# The traversal and fold axes sm-v2-7 and sm-v2-8 turned on, at their sm-v2-6 values.
# "sums" needs all of them spelled, because most of the served values are "ratio"-only.
_SM_V2_6_AXES = dict(
    branch_norm="sums",
    report_fold_visit_k=None,
    frontier_credit="charge",
    frontier_unprepared_credit=None,
    readiness_ramp="step",
    readiness_ramp_k=None,
    past_book_replies="uniform",
    past_book_finished_cap=None,
)


def _sm_v2_6_config(**overrides) -> RootCalcConfig:
    """The served defaults with the later axes put back to sm-v2-6."""
    return RootCalcConfig(**{**_SM_V2_6_AXES, **overrides})


def _neutral_config(**overrides) -> RootCalcConfig:
    values = dict(
        _SM_V2_6_AXES,
        lcb_z=0.0,
        coverage_fold="off",
        coverage_live_threshold=2,
        report_fold_p=0.0,
        report_fold_scope="all",
        report_self_term="keep",
    )
    values.update(overrides)
    return RootCalcConfig(**values)


def _sm_v2_3_config(**overrides) -> RootCalcConfig:
    """Historical served config, explicit so default changes cannot move it."""
    values = dict(
        _SM_V2_6_AXES,
        lcb_z=1.0,
        coverage_fold="gate",
        coverage_live_threshold=1,
        report_fold_p=0.0,
        report_fold_scope="all",
        report_self_term="keep",
    )
    values.update(overrides)
    return RootCalcConfig(**values)


def _prepared(
    overlay: EvidenceOverlay,
    parent: str,
    child: str,
    uci: str = "move",
    attempts: int = 2,
) -> None:
    overlay.edges[(parent, child)] = _played_edge(
        parent,
        child,
        uci,
        traversal_count=attempts,
        live_attempts=attempts,
    )


def test_unknown_root_raises():
    graph = _graph([[]])
    with pytest.raises(ValueError):
        compute_root_score(
            "unknown", "white", graph, EvidenceOverlay(1, "white"), _roots()
        )


def test_mastery_uses_continuous_quality():
    fen = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(fen))
    config = _neutral_config(alpha=1.0, beta=2.0)

    prior = compute_root_score(
        fen, "white", graph, EvidenceOverlay(1, "white"), roots, config
    )
    assert prior.opening_score == pytest.approx(100.0 / 3.0)

    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[fen] = _quality(fen, 1.5, count=3)
    score = compute_root_score(fen, "white", graph, overlay, roots, config)
    assert score.opening_score == pytest.approx(100.0 * 2.5 / 6.0)
    assert score.sample_size == 3


def test_confidence_preserves_sample_freshness_and_review_discount():
    fen = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(fen))
    config = RootCalcConfig(k_evidence=5.0, half_life_days=45.0, lambda_review=0.5)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    overlay = EvidenceOverlay(1, "white")

    overlay.nodes[fen] = _played_node(fen, live_attempts=5, last_live_at=now)
    recent = compute_root_score(fen, "white", graph, overlay, roots, config, now)
    expected = 1.0 - math.exp(-1.0)
    assert recent.confidence == pytest.approx(100.0 * expected)

    overlay.nodes[fen].last_live_at = now - timedelta(days=45)
    stale = compute_root_score(fen, "white", graph, overlay, roots, config, now)
    assert stale.confidence == pytest.approx(100.0 * expected * math.exp(-1.0))

    overlay.nodes[fen] = _played_node(
        fen, review_attempts=10, last_review_at=now
    )
    review = compute_root_score(fen, "white", graph, overlay, roots, config, now)
    assert review.confidence == pytest.approx(100.0 * expected)


def test_prepared_children_and_rho_weights():
    root, e4, d4, c4 = (
        _positions(["e2e4"])[0],
        _positions(["e2e4"])[1],
        _positions(["d2d4"])[1],
        _positions(["c2c4"])[1],
    )
    graph = _graph([["e2e4"], ["d2d4"], ["c2c4"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4", attempts=3)
    overlay.edges[(root, d4)] = _played_edge(
        root, d4, "d2d4", live_attempts=1, live_passes=1
    )
    overlay.nodes[c4] = _played_node(c4, is_ghost_target=True)

    score = compute_root_score(root, "white", graph, overlay, roots, debug=True)
    debug = next(node for node in score.debug_nodes if node.fen == root)
    assert set(debug.prepared_children) == {e4, d4, c4}
    assert debug.weights[e4] == pytest.approx(4.0 / 7.0)
    assert debug.weights[d4] == pytest.approx(2.0 / 7.0)
    assert debug.weights[c4] == pytest.approx(1.0 / 7.0)


def test_config_fingerprint_changes_with_scoring_parameters():
    assert root_calc_config_fingerprint() != root_calc_config_fingerprint(
        RootCalcConfig(alpha=1.25)
    )


def test_score_recursion_and_weighted_depth():
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[root] = _quality(root, 0.5)
    overlay.nodes[e5] = _quality(e5, 0.5)
    config = _neutral_config(alpha=1.0, beta=1.0, gamma=0.5)

    score = compute_root_score(root, "white", graph, overlay, roots, config)
    assert score.opening_score == pytest.approx(100.0 * 0.625 / 1.5)
    assert score.weighted_depth == pytest.approx(0.625)


def test_coverage_opponent_weights_add_one_shared_off_book_bucket():
    root, opponent, reference = _positions(["e2e4", "e7e5"])
    off_book_a = _positions(["e2e4", "c7c5"])[2]
    off_book_b = _positions(["e2e4", "d7d5"])[2]
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, opponent, "e2e4")
    overlay.edges[(opponent, off_book_a)] = _played_edge(
        opponent, off_book_a, "c7c5", traversal_count=1
    )
    overlay.edges[(opponent, off_book_b)] = _played_edge(
        opponent, off_book_b, "d7d5", traversal_count=1
    )
    overlay.nodes[reference] = _quality(reference, 1.0)
    overlay.nodes[off_book_a] = _quality(off_book_a, 0.0)

    calculator = _SharedCalculator(
        "white", graph, overlay, roots, RootCalcConfig(), FOLD_NOW
    )
    assert calculator._get_weights(opponent) == {reference: 1.0}
    assert calculator._get_coverage_weights(opponent) == pytest.approx(
        {reference: 0.5, off_book_a: 0.25, off_book_b: 0.25}
    )


def test_coverage_opponent_weights_fall_back_to_observed_only_without_reference():
    opponent = _positions(["e2e4"])[1]
    observed_a = _positions(["e2e4", "c7c5"])[2]
    observed_b = _positions(["e2e4", "d7d5"])[2]
    graph = OpeningGraph(
        {opponent: OpeningGraphNode(opponent, "black")}, opponent
    )
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, observed_a)] = _played_edge(
        opponent, observed_a, "c7c5", traversal_count=1
    )
    overlay.edges[(opponent, observed_b)] = _played_edge(
        opponent, observed_b, "d7d5", traversal_count=1
    )
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        _roots(_root(opponent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    assert calculator._get_coverage_weights(opponent) == pytest.approx(
        {observed_a: 0.5, observed_b: 0.5}
    )


@pytest.mark.parametrize("excursion_length", [1, 3, 5])
def test_off_book_excursion_length_is_one_flat_terminal_bucket(excursion_length):
    opponent, reference = _positions(["e2e4", "e7e5"])[1:]
    off_book_line = ["e2e4", "c7c5", "g1f3", "d7d6", "d2d4", "c5d4"]
    fens = _positions(off_book_line)
    graph = _graph([["e2e4", "e7e5"]])
    overlay = EvidenceOverlay(1, "white")
    for ply in range(1, 1 + excursion_length):
        parent, child = fens[ply], fens[ply + 1]
        overlay.edges[(parent, child)] = _played_edge(
            parent,
            child,
            off_book_line[ply],
            traversal_count=1,
        )

    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        _roots(_root(opponent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    first_off_book = fens[2]
    assert calculator._coverage_structural_children(opponent) == (reference,)
    assert calculator._coverage_off_book_children(opponent) == (first_off_book,)
    assert calculator._get_coverage_weights(opponent) == pytest.approx(
        {reference: 0.5, first_off_book: 0.5}
    )
    assert calculator._coverage_fraction(opponent) == pytest.approx(0.5)


def test_off_book_only_user_choice_retains_structural_fallback_breadth():
    root = _positions([])[0]
    e4 = _positions(["e2e4"])[1]
    d4 = _positions(["d2d4"])[1]
    c4 = _positions(["c2c4"])[1]
    off_book = _positions(["a2a3"])[1]
    graph = _graph([["e2e4"], ["d2d4"], ["c2c4"]])
    roots = _roots(_root(root))
    off_book_overlay = EvidenceOverlay(1, "white")
    off_book_overlay.edges[(root, off_book)] = _played_edge(
        root, off_book, "a2a3", traversal_count=1
    )
    off_book_calc = _SharedCalculator(
        "white", graph, off_book_overlay, roots, RootCalcConfig(), FOLD_NOW
    )

    assert off_book_calc._coverage_selected_structural_children(root) == tuple(
        sorted((e4, d4, c4))
    )
    assert off_book_calc._get_coverage_weights(root) == pytest.approx(
        {e4: 0.25, d4: 0.25, c4: 0.25, off_book: 0.25}
    )
    assert off_book_calc._coverage_fraction(root) == pytest.approx(0.25)

    book_overlay = EvidenceOverlay(1, "white")
    book_overlay.edges[(root, e4)] = _played_edge(
        root, e4, "e2e4", traversal_count=1
    )
    book_calc = _SharedCalculator(
        "white", graph, book_overlay, roots, RootCalcConfig(), FOLD_NOW
    )
    assert book_calc._coverage_fraction(root) == pytest.approx(1.0)
    assert off_book_calc._coverage_fraction(root) < book_calc._coverage_fraction(root)


def test_zero_traversal_and_preparation_evidence_do_not_visit_positions():
    opponent, child = _positions(["e2e4", "e7e5"])[1:]
    graph = _graph([["e2e4", "e7e5"]])
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, child)] = _played_edge(
        opponent,
        child,
        "e7e5",
        traversal_count=0,
        live_attempts=5,
        live_passes=5,
        quality_sum=5.0,
        quality_count=5,
    )
    overlay.nodes[child] = _played_node(
        child,
        live_attempts=5,
        live_passes=5,
        quality_sum=5.0,
        quality_count=5,
        review_attempts=3,
        review_passes=3,
        is_ghost_target=True,
    )
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        _roots(_root(opponent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    assert calculator._visited_nodes == set()
    assert calculator._coverage_fraction(opponent) == pytest.approx(0.0)
    assert calculator._coverage_fraction(child) == pytest.approx(1.0)


def test_routing_breadth_changes_only_coverage_and_report_folded_score_inputs():
    root = _positions([])[0]
    e4 = _positions(["e2e4"])[1]
    d4, d5 = _positions(["d2d4", "d7d5"])[1:]
    graph = _graph([["e2e4"], ["d2d4", "d7d5"]])
    roots = _roots(_root(root))
    touched_at = datetime(2026, 7, 1, tzinfo=timezone.utc)
    overlay = EvidenceOverlay(1, "black")
    overlay.edges[(root, e4)] = _played_edge(
        root, e4, "e2e4", traversal_count=1
    )
    overlay.nodes[root] = _played_node(
        root,
        quality_sum=0.8,
        quality_count=1,
        session_ids={"session-1"},
        last_live_at=touched_at,
    )
    config = _neutral_config()
    base = _SharedCalculator(
        "black",
        graph,
        overlay,
        roots,
        config,
        FOLD_NOW,
        seeds=[root],
    )
    routed = _SharedCalculator(
        "black",
        graph,
        overlay,
        roots,
        config,
        FOLD_NOW,
        seeds=[root],
        routing_snapshot=DensifiedEdges(((root, "route-to-d5", d5),)),
    )

    assert base._domain == routed._domain
    assert {
        fen: base._get_weights(fen) for fen in base._domain
    } == {
        fen: routed._get_weights(fen) for fen in routed._domain
    }
    base_metrics = base._direct_metrics(root)
    routed_metrics = routed._direct_metrics(root)
    assert routed_metrics[2] < base_metrics[2]
    assert routed_metrics[:2] + routed_metrics[3:] == pytest.approx(
        base_metrics[:2] + base_metrics[3:]
    )

    base_rows = {row.normalized_fen: row for row in base.compute_position_scores()}
    routed_rows = {
        row.normalized_fen: row for row in routed.compute_position_scores()
    }
    assert set(base_rows) == set(routed_rows)
    assert len(base_rows) == len(routed_rows)
    for fen, base_row in base_rows.items():
        routed_row = routed_rows[fen]
        assert routed_row.sample_size == base_row.sample_size
        assert routed_row.game_count == base_row.game_count
        assert routed_row.last_practiced_at == base_row.last_practiced_at
    assert routed_rows[root].opening_score == pytest.approx(
        base_rows[root].opening_score
    )


def test_constructor_validates_only_routing_forward_potential():
    root, child = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    calculator = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        _roots(_root(root)),
        RootCalcConfig(),
        FOLD_NOW,
    )
    # Construction no longer materializes Coverage children for every graph node.
    assert calculator._book.coverage_children == {}

    backward_snapshot = DensifiedEdges(((child, "backward", root),))
    with pytest.raises(DensificationError, match="does not strictly increase"):
        _SharedCalculator(
            "white",
            graph,
            EvidenceOverlay(1, "white"),
            _roots(_root(root)),
            RootCalcConfig(),
            FOLD_NOW,
            routing_snapshot=backward_snapshot,
        )


def _book_calc(graph, overlay, color="white", **kwargs) -> _SharedCalculator:
    return _SharedCalculator(
        color,
        graph,
        overlay,
        _roots(_root(graph.root_fen)),
        RootCalcConfig(),
        FOLD_NOW,
        **kwargs,
    )


def test_calculators_over_a_frozen_book_share_what_depends_only_on_it():
    line = ["e2e4", "e7e5", "g1f3"]
    start, _e4, after_e5, off_book = _positions(line)
    book = [["e2e4", "e7e5"], ["e2e4", "c7c5"]]
    snapshot = DensifiedEdges(((start, "routed", after_e5),))
    played = EvidenceOverlay(1, "white")
    played.edges[(after_e5, off_book)] = EdgeEvidence(
        after_e5, off_book, "g1f3", traversal_count=1, live_attempts=1
    )

    def results(calc):
        fens = [*sorted(calc._domain), off_book]
        return (
            [calc._reference_children(fen) for fen in fens],
            [calc._coverage_structural_children(fen) for fen in fens],
            calc.compute_position_scores(),
        )

    frozen, growing = _graph(book), _graph(book)
    frozen.freeze()
    first = _book_calc(frozen, played, routing_snapshot=snapshot)
    expected = results(_book_calc(growing, played, routing_snapshot=snapshot))
    assert results(first) == expected

    # Another player's calculator reuses it and must not see the first one's moves.
    other = _book_calc(
        frozen, EvidenceOverlay(2, "black"), "black", routing_snapshot=snapshot
    )
    assert other._book is first._book
    assert off_book not in other._domain
    assert results(_book_calc(frozen, played, routing_snapshot=snapshot)) == expected

    # Off-book positions come from players and have no limit, so none is kept.
    assert set(first._book.reference_children) <= set(frozen._nodes)
    assert set(first._book.coverage_children) <= set(frozen._nodes)

    # Different routing, or a graph that can still change, gets its own.
    unrouted = _book_calc(frozen, played)
    assert unrouted._book is not first._book
    assert after_e5 not in unrouted._coverage_structural_children(start)
    assert _book_calc(growing, played)._book is not _book_calc(growing, played)._book


def test_a_rejected_routing_snapshot_is_rejected_every_time():
    root, child = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    graph.freeze()
    backward = DensifiedEdges(((child, "backward", root),))
    for _ in range(2):
        with pytest.raises(DensificationError, match="does not strictly increase"):
            _book_calc(graph, EvidenceOverlay(1, "white"), routing_snapshot=backward)


def test_short_observed_route_keeps_answered_prefix_exposure():
    sans = ["g3", "d5", "Bg2", "e5", "b3"]
    fens, _ = _san_line(sans)
    graph = get_opening_graph()
    overlay = _played_line_overlay(sans, "black")
    seed = fens[1]
    calculator = _SharedCalculator(
        "black",
        graph,
        overlay,
        _roots(_root(seed, "After 1.g3")),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[seed],
    )

    after_e5 = fens[4]
    after_b3 = fens[5]
    graph_node = graph.get_node(after_e5)
    assert graph_node is not None
    assert set(graph_node.children) == {"b2b4", "c2c4", "d2d4"}
    reference_children = set(calculator._reference_children(after_e5))
    assert after_b3 not in reference_children
    weights = calculator._get_coverage_weights(after_e5)
    assert set(weights) == reference_children | {after_b3}
    assert all(weight == pytest.approx(0.25) for weight in weights.values())

    earned, available = calculator._coverage_opportunity_mass(after_e5)
    assert 0.0 < earned < available
    assert 0.0 < calculator._coverage_fraction(after_e5) < earned / available
    assert 0.0 < calculator._coverage_fraction(seed) < 1.0
    assert calculator._direct_metrics(after_e5)[2] == pytest.approx(
        100.0 * calculator._coverage_fraction(after_e5)
    )
    assert calculator._calc(seed, False)[2] == calculator._calc(seed, True)[2]

    named = calculator.compute_roots(
        [calculator.roots.get_root(seed)], include_branch_summaries=False
    )[seed]
    direct = {
        row.normalized_fen: row for row in calculator.compute_position_scores()
    }[seed]
    assert (
        named.opening_score,
        named.confidence,
        named.coverage,
        named.weighted_depth,
    ) == pytest.approx(
        (
            direct.opening_score,
            direct.confidence,
            direct.coverage,
            direct.weighted_depth,
        )
    )
    _assert_coverage_invariants(calculator)


def test_long_observed_only_route_credits_terminal_opponent_reply():
    sans = ["g3", "d5", "Bg2", "Nf6", "d4", "Bf5", "Nf3", "e6", "O-O"]
    fens, _ = _san_line(sans)
    graph = get_opening_graph()
    overlay = _played_line_overlay(sans, "black")
    seed = fens[1]
    calculator = _SharedCalculator(
        "black",
        graph,
        overlay,
        _roots(_root(seed, "After 1.g3")),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[seed],
    )

    after_d5_node = graph.get_node(fens[2])
    assert after_d5_node is not None
    assert set(after_d5_node.children) == {"f1g2", "g1f3"}
    assert calculator._reference_children(fens[4]) == ()
    for parent in fens[4:9]:
        assert calculator._reference_children(parent) == ()
    assert calculator._structural_children(fens[9]) == ()

    assert calculator._coverage_opportunity_mass(fens[8]) == pytest.approx(
        (1.0 + RootCalcConfig().coverage_depth_decay,) * 2
    )
    assert calculator._coverage_fraction(fens[8]) == pytest.approx(1.0)
    for fen in fens[3:]:
        assert calculator._coverage_fraction(fen) == pytest.approx(1.0)
    # Exact committed-topology operands: fens[2] retains both known White replies;
    # the user-turn seed then inherits that recursive mass through its chosen route.
    assert calculator._coverage_fraction(fens[2]) == pytest.approx(
        0.4371450991673018
    )
    assert calculator._coverage_fraction(seed) == pytest.approx(
        0.6140680002345913
    )
    assert calculator._direct_metrics(seed)[2] == pytest.approx(
        100.0 * calculator._coverage_fraction(seed)
    )
    _assert_coverage_invariants(calculator)


def test_local_reply_credit_survives_zero_descendant_coverage():
    opponent, answered, user_move, unseen = _positions(
        ["e2e4", "e7e5", "g1f3", "b8c6"]
    )[1:]
    graph = _graph([["e2e4", "e7e5", "g1f3", "b8c6"]])
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, answered)] = _played_edge(
        opponent, answered, "e7e5", traversal_count=1
    )
    overlay.edges[(answered, user_move)] = _played_edge(
        answered,
        user_move,
        "g1f3",
        traversal_count=1,
        live_attempts=1,
        live_passes=1,
    )
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        _roots(_root(opponent)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    decay = RootCalcConfig().coverage_depth_decay
    assert calculator._coverage_fraction(answered) == pytest.approx(
        1.0 / (1.0 + decay)
    )
    assert calculator._coverage_fraction(opponent) == pytest.approx(
        (1.0 + decay) / (1.0 + decay + decay**2)
    )
    assert calculator._coverage_fraction(user_move) == pytest.approx(0.0)
    assert calculator._edge_was_traversed(user_move, unseen) is False
    _assert_coverage_invariants(calculator)


def test_transposed_fen_visit_is_shared_across_eligible_parent_routes():
    parent_a = _positions(["e2e4"])[1]
    parent_b = _positions(["d2d4"])[1]
    shared = _positions(["e2e4", "e7e5"])[2]
    deep = _positions(["e2e4", "e7e5", "g1f3"])[3]
    leaf = _positions(["e2e4", "e7e5", "g1f3", "b8c6"])[4]
    nodes = {
        fen: OpeningGraphNode(fen, active_color(fen))
        for fen in (parent_a, parent_b, shared, deep, leaf)
    }
    nodes[parent_a].children["a-shared"] = shared
    nodes[parent_b].children["b-shared"] = shared
    nodes[shared].children["shared-deep"] = deep
    nodes[deep].children["deep-leaf"] = leaf
    graph = OpeningGraph(nodes, parent_a)
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(parent_a, shared)] = _played_edge(
        parent_a, shared, "a-shared", traversal_count=1
    )
    overlay.edges[(shared, deep)] = _played_edge(
        shared,
        deep,
        "shared-deep",
        traversal_count=1,
        live_attempts=1,
        live_passes=1,
    )
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        _roots(_root(parent_a), _root(parent_b)),
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[parent_a, parent_b],
    )

    shared_earned, shared_available = calculator._coverage_opportunity_mass(shared)
    assert 0.0 < shared_earned < shared_available
    assert calculator._coverage_fraction(parent_a) == pytest.approx(
        calculator._coverage_fraction(parent_b)
    )
    _assert_coverage_invariants(calculator)


def test_coverage_user_routes_ignore_unchosen_and_ghost_only_alternatives():
    root = _positions([])[0]
    e4 = _positions(["e2e4"])[1]
    d4 = _positions(["d2d4"])[1]
    c4 = _positions(["c2c4"])[1]
    graph = _graph([["e2e4"], ["d2d4"], ["c2c4"]])
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4", attempts=3)
    overlay.nodes[d4] = _played_node(d4, is_ghost_target=True)
    calculator = _SharedCalculator(
        "white", graph, overlay, _roots(_root(root)), RootCalcConfig(), FOLD_NOW
    )

    assert set(calculator._get_weights(root)) == {e4, d4}
    assert calculator._get_coverage_weights(root) == {e4: 1.0}
    assert c4 not in calculator._get_coverage_weights(root)
    assert calculator._coverage_fraction(root) == pytest.approx(1.0)


def test_coverage_user_routes_are_uniform_and_ignore_repetition_counts():
    root = _positions([])[0]
    e4 = _positions(["e2e4"])[1]
    d4 = _positions(["d2d4"])[1]
    graph = _graph([["e2e4"], ["d2d4"]])
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4", attempts=3)
    _prepared(overlay, root, d4, "d2d4", attempts=1)
    calculator = _SharedCalculator(
        "white", graph, overlay, _roots(_root(root)), RootCalcConfig(), FOLD_NOW
    )

    assert calculator._get_coverage_weights(root) == pytest.approx(
        {e4: 0.5, d4: 0.5}
    )


def test_terminal_traversal_changes_coverage_without_fabricating_score_credit():
    opponent, child, unplayed = _positions(
        ["e2e4", "e7e5", "g1f3"]
    )[1:]
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    roots = _roots(_root(opponent))
    absent = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, child)] = _played_edge(
        opponent, child, "e7e5", traversal_count=1
    )
    traversed = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    assert absent._coverage_fraction(opponent) == pytest.approx(0.0)
    assert 0.0 < traversed._coverage_fraction(opponent) < 1.0
    assert traversed._coverage_fraction(opponent) > absent._coverage_fraction(opponent)
    assert traversed._coverage_fraction(child) == pytest.approx(0.0)
    assert traversed._calc(opponent, False)[0] == absent._calc(opponent, False)[0]
    assert traversed._calc(opponent, False)[0] == pytest.approx(0.0)
    assert traversed._edge_was_traversed(child, unplayed) is False


def test_fixed_opponent_topology_traversal_is_coverage_monotone():
    opponent, a = _positions(["e2e4", "e7e5"])[1:]
    b = _positions(["e2e4", "c7c5"])[2]
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    roots = _roots(_root(opponent))
    before = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, a)] = _played_edge(
        opponent, a, "e7e5", traversal_count=1
    )
    after = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )
    replayed_overlay = EvidenceOverlay(1, "white")
    replayed_overlay.edges[(opponent, a)] = _played_edge(
        opponent, a, "e7e5", traversal_count=10_000
    )
    replayed = _SharedCalculator(
        "white",
        graph,
        replayed_overlay,
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    assert a in after._get_coverage_weights(opponent)
    assert b in after._get_coverage_weights(opponent)
    assert after._coverage_fraction(opponent) >= before._coverage_fraction(opponent)
    assert after._coverage_fraction(opponent) == pytest.approx(0.5)
    assert replayed._get_coverage_weights(opponent) == pytest.approx(
        after._get_coverage_weights(opponent)
    )
    assert replayed._coverage_fraction(opponent) == pytest.approx(
        after._coverage_fraction(opponent)
    )


def test_route_extension_can_reveal_a_deeper_coverage_gap():
    opponent, terminal, extended, unseen, deepest = _positions(
        ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"]
    )[1:]
    alternatives = [
        _positions(["e2e4", "e7e5", move])[3]
        for move in ("d2d4", "f2f4", "f1c4")
    ]
    graph = _graph(
        [
            ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"],
            ["e2e4", "e7e5", "d2d4"],
            ["e2e4", "e7e5", "f2f4"],
            ["e2e4", "e7e5", "f1c4"],
        ]
    )
    roots = _roots(_root(opponent))
    terminal_overlay = EvidenceOverlay(1, "white")
    terminal_overlay.edges[(opponent, terminal)] = _played_edge(
        opponent, terminal, "e7e5", traversal_count=1
    )
    visit_source = _positions(["c2c4"])[1]
    for index, alternative in enumerate(alternatives):
        terminal_overlay.edges[(visit_source, alternative)] = _played_edge(
            visit_source,
            alternative,
            f"visited-{index}",
            traversal_count=1,
        )
    terminal_calc = _SharedCalculator(
        "white",
        graph,
        terminal_overlay,
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )
    extended_overlay = EvidenceOverlay(1, "white")
    extended_overlay.edges.update(terminal_overlay.edges)
    extended_overlay.edges[(terminal, extended)] = _played_edge(
        terminal,
        extended,
        "g1f3",
        traversal_count=1,
        live_attempts=1,
        live_passes=1,
    )
    extended_calc = _SharedCalculator(
        "white",
        graph,
        extended_overlay,
        roots,
        RootCalcConfig(),
        FOLD_NOW,
        seeds=[opponent],
    )

    before = terminal_calc._coverage_fraction(opponent)
    assert extended_calc._edge_was_traversed(extended, unseen) is False
    assert extended_calc._edge_was_traversed(unseen, deepest) is False
    after = extended_calc._coverage_fraction(opponent)
    assert 0.0 < after < before < 1.0


def test_observed_continuations_cross_raw_middlegame_but_book_edges_stop():
    root = _positions([])[0]
    observed_middle = "8/8/8/8/8/8/4k3/4K3 b - -"
    observed_continuation = "8/8/8/8/8/4k3/8/4K3 w - -"
    book_middle = "8/8/8/8/8/8/3k4/4K3 b - -"
    graph = _graph([[]])
    graph._nodes[observed_middle] = OpeningGraphNode(observed_middle, "black")
    graph._nodes[observed_continuation] = OpeningGraphNode(
        observed_continuation, "white"
    )
    graph._nodes[book_middle] = OpeningGraphNode(book_middle, "black")
    graph._nodes[root].children = {
        "observed": observed_middle,
        "reference": book_middle,
    }
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, observed_middle, "observed")
    overlay.edges[(observed_middle, observed_continuation)] = _played_edge(
        observed_middle, observed_continuation, "continuation"
    )
    overlay.nodes[observed_continuation] = _quality(observed_continuation, 1.0)
    moved = "8/8/8/8/8/4k3/8/3K4 b - -"  # the move that quality was measured on
    overlay.edges[(observed_continuation, moved)] = _played_edge(
        observed_continuation, moved, "moved", traversal_count=1, quality_sum=1.0,
        quality_count=overlay.nodes[observed_continuation].quality_count,
    )

    score = compute_root_score(root, "white", graph, overlay, roots, debug=True)
    debug_fens = {node.fen for node in score.debug_nodes}
    assert observed_middle in debug_fens
    assert observed_continuation in debug_fens
    assert book_middle not in debug_fens


def test_cycle_cut_is_seed_independent_and_renormalized():
    a, b = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    roots = _roots(
        _root(a, "A", children={b}),
        _root(b, "B", parents={a}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, a, b, "e2e4")
    _prepared(overlay, b, a, "repeat")
    overlay.nodes[a] = _quality(a, 0.8)
    overlay.nodes[b] = _quality(b, 0.6)

    config = _neutral_config()
    all_scores, _ = compute_all_root_scores("white", graph, overlay, roots, config)
    seeded_b = compute_root_score(b, "white", graph, overlay, roots, config)
    assert all_scores[b].opening_score == pytest.approx(seeded_b.opening_score)
    assert all_scores[b].opening_score == pytest.approx(45.0)
    assert all_scores[b].coverage == pytest.approx(100.0)

    calc = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        config,
        datetime.now(timezone.utc),
        seeds=[a],
    )
    for total in (
        sum(calc._get_weights(a).values()),
        sum(calc._get_weights(b).values()),
        sum(calc._get_coverage_weights(a).values()),
        sum(calc._get_coverage_weights(b).values()),
    ):
        assert total == 0 or total == pytest.approx(1.0)
    assert not (calc._score_children(a) and calc._score_children(b))
    # The observed back-edge is off-book for Coverage and therefore one terminal
    # bucket; it never re-enters the recursive structural relation.
    assert calc._coverage_selected_structural_children(a) == (b,)
    assert calc._coverage_selected_structural_children(b) == ()
    assert calc._coverage_off_book_children(b) == (a,)
    assert calc._coverage_fraction(a) == pytest.approx(1.0)
    assert calc._coverage_fraction(b) == pytest.approx(1.0)
    _assert_coverage_invariants(calc)


def test_scoped_root_scores_match_full_named_rows_at_fixed_now():
    root, e4, e4e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(
        _root(root, "Root", children={e4}),
        _root(e4, "E4", parents={root}, children={e4e5}),
        _root(e4e5, "E4 E5", parents={e4}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.edges[(e4, e4e5)] = _played_edge(e4, e4e5, "e7e5")
    overlay.nodes[e4e5] = _quality(e4e5, 0.7, count=2)
    now = datetime(2026, 7, 30, tzinfo=timezone.utc)

    full, _ = compute_all_root_scores(
        "white", graph, overlay, roots, now=now
    )
    scoped = compute_scoped_root_scores(
        "white", graph, overlay, roots, [root, e4, e4e5], now=now
    )

    assert set(scoped) == set(full)
    for opening_key in scoped:
        assert scoped[opening_key].opening_score == full[opening_key].opening_score
        assert scoped[opening_key].strongest_branch is None
        assert scoped[opening_key].weakest_branch is None
        assert scoped[opening_key].underexposed_branch is None


def test_scoped_root_scores_omit_requested_root_without_mastery_below():
    root, e4 = _positions(["e2e4"])
    d4 = _positions(["d2d4"])[1]
    graph = _graph([["e2e4"], ["d2d4"]])
    roots = _roots(_root(e4, "Requested"), _root(d4, "Elsewhere"))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[d4] = _quality(d4, 0.8)

    assert compute_scoped_root_scores(
        "white", graph, overlay, roots, [e4]
    ) == {}


def test_scoped_root_scores_empty_when_overlay_has_no_quality():
    root = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[root] = _played_node(root, review_attempts=1)

    assert compute_scoped_root_scores(
        "white", graph, overlay, roots, [root]
    ) == {}


def test_scc_cut_does_not_activate_observed_opponent_fallback_cycle():
    opponent = _positions(["e2e4"])[1]
    reference = _positions(["e2e4", "e7e5"])[2]
    observed = _positions(["e2e4", "c7c5"])[2]
    graph = OpeningGraph(
        {
            opponent: OpeningGraphNode(opponent, "black"),
            reference: OpeningGraphNode(reference, "white"),
        },
        opponent,
    )
    graph._nodes[opponent].children["reference"] = reference
    roots = _roots(_root(opponent))
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(opponent, observed)] = _played_edge(
        opponent, observed, "observed"
    )
    _prepared(overlay, reference, opponent, "repeat-reference")
    _prepared(overlay, observed, opponent, "repeat-observed")
    overlay.nodes[observed] = _quality(observed, 1.0)

    calc = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        datetime.now(timezone.utc),
        seeds=[opponent],
    )
    assert calc._precut_weights[opponent] == {reference: 1.0}
    assert calc._get_weights(opponent) == {}
    assert observed not in calc._get_weights(opponent)

    score = compute_root_score(opponent, "white", graph, overlay, roots)
    assert score.opening_score == pytest.approx(100.0)


def test_named_root_behind_unprepared_ancestor_is_still_scored():
    root, child = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    roots = _roots(
        _root(root, "Outer", children={child}),
        _root(child, "Inner", parents={root}),
    )
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[child] = _quality(child, 0.8)

    scores, eligible = compute_all_root_scores("white", graph, overlay, roots)
    assert child in eligible
    assert child in scores
    assert scores[root].strongest_branch is None


def test_transposition_sample_size_counts_unique_nodes():
    root = _positions([])[0]
    e4 = _positions(["e2e4"])[1]
    nf3 = _positions(["g1f3"])[1]
    diamond = _positions(["e2e4", "e7e5"])[2]
    graph = _graph([["e2e4"], ["g1f3"]])
    graph._nodes.setdefault(diamond, OpeningGraphNode(diamond, active_color(diamond)))
    graph._nodes[e4].children["to-d"] = diamond
    graph._nodes[nf3].children["to-d"] = diamond
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    _prepared(overlay, root, nf3, "g1f3")
    overlay.edges[(e4, diamond)] = _played_edge(e4, diamond, "to-d")
    overlay.edges[(nf3, diamond)] = _played_edge(nf3, diamond, "to-d")
    overlay.nodes[diamond] = _quality(diamond, 1.2, count=2)

    score = compute_root_score(root, "white", graph, overlay, roots)
    assert score.sample_size == 2


def test_prior_only_ghost_or_review_does_not_create_rows():
    root = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[root] = _played_node(
        root,
        review_attempts=1,
        last_review_at=datetime.now(timezone.utc),
        is_ghost_target=True,
    )
    scores, eligible = compute_all_root_scores("white", graph, overlay, roots)
    assert scores == {}
    assert eligible == set()


def test_unprepared_descendant_is_not_an_underexposed_branch():
    root = _positions([])[0]
    prepared = _positions(["e2e4"])[1]
    ignored = _positions(["d2d4"])[1]
    graph = _graph([["e2e4"], ["d2d4"]])
    roots = _roots(
        _root(root, "Root", children={prepared, ignored}),
        _root(prepared, "Prepared", parents={root}),
        _root(ignored, "Ignored", parents={root}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, prepared, "e2e4")
    overlay.nodes[prepared] = _quality(prepared, 0.8, count=2)
    overlay.nodes[ignored] = _quality(ignored, 0.2)

    scores, _ = compute_all_root_scores("white", graph, overlay, roots, _neutral_config())
    summary = scores[root].underexposed_branch
    assert summary is None or summary.opening_key != ignored


def test_underexposed_value_is_fractional_coverage_gap():
    root, opponent, child, _unprepared = _positions(
        ["e2e4", "e7e5", "g1f3"]
    )
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    roots = _roots(
        _root(root, "Root", children={child}),
        _root(child, "Child", parents={root}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, opponent, "e2e4")
    overlay.nodes[child] = _quality(child, 1.0)

    scores, _ = compute_all_root_scores("white", graph, overlay, roots, _neutral_config())
    assert scores[child].coverage == pytest.approx(0.0)
    summary = scores[root].underexposed_branch
    assert summary is not None
    assert summary.opening_key == child
    assert summary.value == pytest.approx(1.0)


def test_underexposed_branch_stays_on_immediate_named_children():
    root, immediate, deepest, unvisited = _positions(
        ["e2e4", "e7e5", "g1f3"]
    )
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    roots = _roots(
        _root(root, "Root", children={immediate}),
        _root(
            immediate,
            "Immediate",
            parents={root},
            children={deepest},
        ),
        _root(deepest, "Deepest", parents={immediate}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, immediate, "e2e4")
    overlay.edges[(immediate, deepest)] = _played_edge(
        immediate, deepest, "e7e5", traversal_count=1
    )
    overlay.nodes[deepest] = _quality(deepest, 0.8)

    scores, _ = compute_all_root_scores(
        "white", graph, overlay, roots, _neutral_config()
    )
    assert scores[deepest].coverage == pytest.approx(0.0)
    assert scores[immediate].coverage > scores[deepest].coverage
    assert unvisited not in scores
    summary = scores[root].underexposed_branch
    assert summary is not None
    assert summary.opening_key == immediate


def test_underexposed_branch_uses_route_coverage_not_readiness_gate():
    root, opponent = _positions(["e2e4"])
    observed = _positions(["e2e4", "e7e5"])[2]
    unseen = _positions(["e2e4", "c7c5"])[2]
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    roots = _roots(
        _root(root, "Root", children={opponent}),
        _root(opponent, "Opponent replies", parents={root}),
    )
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, opponent, "e2e4")
    overlay.edges[(opponent, observed)] = _played_edge(
        opponent, observed, "e7e5", traversal_count=1
    )
    overlay.nodes[observed] = _quality(observed, 1.0)

    partial, _ = compute_all_root_scores(
        "white", graph, overlay, roots, _neutral_config()
    )
    assert partial[opponent].coverage == pytest.approx(50.0)
    summary = partial[root].underexposed_branch
    assert summary is not None
    assert summary.opening_key == opponent
    assert summary.value == pytest.approx(0.5)

    overlay.edges[(opponent, unseen)] = _played_edge(
        opponent, unseen, "c7c5", traversal_count=1
    )
    full, _ = compute_all_root_scores(
        "white", graph, overlay, roots, _neutral_config()
    )
    assert full[opponent].coverage == pytest.approx(100.0)
    assert full[root].underexposed_branch is None


def test_scores_are_name_independent():
    root, child = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, child, "e2e4")
    overlay.nodes[root] = _quality(root, 0.7)
    overlay.nodes[child] = _quality(child, 0.9)
    without_boundary = _roots(_root(root, "Outer"))
    with_boundary = _roots(
        _root(root, "Outer", children={child}),
        _root(child, "Inner", parents={root}),
    )

    first = compute_root_score(root, "white", graph, overlay, without_boundary)
    second = compute_root_score(root, "white", graph, overlay, with_boundary)
    assert first.opening_score == pytest.approx(second.opening_score)
    assert first.coverage == pytest.approx(second.coverage)


def test_shared_memo_computes_diamond_nodes_once_per_pass():
    root = _positions([])[0]
    left = _positions(["e2e4"])[1]
    right = _positions(["d2d4"])[1]
    leaf = _positions(["e2e4", "e7e5"])[2]
    graph = _graph([["e2e4"], ["d2d4"]])
    graph._nodes.setdefault(leaf, OpeningGraphNode(leaf, active_color(leaf)))
    graph._nodes[left].children["left-leaf"] = leaf
    graph._nodes[right].children["right-leaf"] = leaf
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, left, "e2e4")
    _prepared(overlay, root, right, "d2d4")
    overlay.edges[(left, leaf)] = _played_edge(
        left, leaf, "left-leaf", traversal_count=1
    )
    overlay.edges[(right, leaf)] = _played_edge(
        right, leaf, "right-leaf", traversal_count=1
    )
    overlay.nodes[root] = _quality(root, 0.8)
    overlay.nodes[leaf] = _quality(leaf, 0.9)
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        datetime.now(timezone.utc),
    )

    calculator.compute_roots([roots.get_root(root)], include_branch_summaries=False)
    assert calculator.calculation_misses == 8
    assert len(calculator._metrics) == 8
    # The reported card root excludes its local unit; only its three child terms
    # need inclusive-mass memo entries, and the shared leaf is computed once.
    assert len(calculator._coverage_masses) == 3
    _assert_coverage_invariants(calculator)


def test_synthetic_initial_root_emitted_only_when_requested():
    a, b = _positions(["e2e4"])
    assert a == SYNTHETIC_INITIAL_FEN
    graph = _graph([["e2e4"]])
    roots = _roots(_root(b, "King's Pawn"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, a, b, "e2e4")
    overlay.nodes[b] = _quality(b, 0.8)

    without, _ = compute_all_root_scores("white", graph, overlay, roots)
    assert SYNTHETIC_INITIAL_FEN not in without

    with_syn, _ = compute_all_root_scores(
        "white", graph, overlay, roots, include_synthetic_root=True
    )
    assert SYNTHETIC_INITIAL_FEN in with_syn
    syn = with_syn[SYNTHETIC_INITIAL_FEN]
    assert syn.opening_family == SYNTHETIC_ROOT_FAMILY
    assert syn.opening_name == SYNTHETIC_ROOT_NAME
    assert 0.0 <= syn.opening_score <= 100.0
    # The named root score is unchanged whether or not the synthetic row is added
    # (same shared DAG pass).
    assert with_syn[b].opening_score == pytest.approx(without[b].opening_score)


# A king-and-king position: majors_and_minors == 0 satisfies the middlegame
# predicate, so it is a raw-middlegame root that carries no quality evidence.
_MIDGAME_FEN = "8/8/8/4k3/4K3/8/8/8 w - -"


def test_telemetry_counts_keys_and_roots_separately():
    root, _e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root, "Mainline"), _root(_MIDGAME_FEN, "Bare kings"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, _positions(["e2e4"])[1], "e2e4")
    overlay.nodes[root] = _quality(root, 0.5)
    overlay.nodes[e5] = _quality(e5, 0.5)

    tel = CalcTelemetry()
    scores, _ = compute_all_root_scores(
        "white", graph, overlay, roots, telemetry=tel
    )

    assert tel.named_root_count == 2
    # The natural and perfect passes traverse the same FEN set, so their distinct
    # memo-key classes are equal in count and never conflated into one number.
    assert tel.actual_key_count == tel.perfect_key_count
    assert tel.actual_key_count > 0
    # Each memo miss writes exactly one (fen, perfect) key, across both passes.
    assert tel.calculation_misses == tel.actual_key_count + tel.perfect_key_count
    # raw-middlegame and unscored counts are independent: the bare-kings root is
    # raw-middlegame AND unscored, the mainline root is neither.
    assert tel.raw_middlegame_root_count == 1
    assert tel.unscored_root_count == 1
    assert _MIDGAME_FEN not in scores


def test_score_ordering_is_reproducible_across_recomputes():
    # Rank stability (v1-free replacement for rank-change comparison): two
    # consecutive recomputes of the same snapshot (fixed `now`) are identical.
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[root] = _quality(root, 0.7)
    overlay.nodes[e5] = _quality(e5, 0.6)
    now = datetime(2026, 6, 6, tzinfo=timezone.utc)

    first, _ = compute_all_root_scores("white", graph, overlay, roots, now=now)
    second, _ = compute_all_root_scores("white", graph, overlay, roots, now=now)

    assert {k: v.opening_score for k, v in first.items()} == {
        k: v.opening_score for k, v in second.items()
    }


def test_monotonic_sanity_strong_outranks_weak():
    # Known-strong vs known-weak: a root whose user moves are near-best must
    # outrank one whose moves are poor, holding tree shape constant.
    root, e4 = _positions(["e2e4"])
    graph = _graph([["e2e4"]])

    def score_for(quality_sum: float) -> float:
        roots = _roots(_root(root))
        overlay = EvidenceOverlay(1, "white")
        _prepared(overlay, root, e4, "e2e4")
        overlay.nodes[root] = _quality(root, quality_sum, count=4)
        scores, _ = compute_all_root_scores("white", graph, overlay, roots)
        return scores[root].opening_score

    # Four near-best observations (sum 3.8) vs four poor ones (sum 0.8).
    assert score_for(0.95 * 4) > score_for(0.2 * 4)


def test_telemetry_populated_on_empty_early_return():
    root = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(root, "Start"), _root(_MIDGAME_FEN, "Bare kings"))
    overlay = EvidenceOverlay(1, "white")  # no quality observations at all

    tel = CalcTelemetry()
    scores, eligible = compute_all_root_scores(
        "white", graph, overlay, roots, telemetry=tel
    )

    assert scores == {}
    assert eligible == set()
    # Well-formed zeros + structural counts, never None, on the early-return path.
    assert tel.named_root_count == 2
    assert tel.actual_key_count == 0
    assert tel.perfect_key_count == 0
    assert tel.calculation_misses == 0
    assert tel.unscored_root_count == 2
    # Structural, so still reported even though no calculator was built.
    assert tel.raw_middlegame_root_count == 1


# ---------------------------------------------------------------------------
# Direct position-score read model (g-tree-score-model).
#
# compute_position_scores emits one direct row per evidence-bearing reachable
# position plus connected observed off-book nodes, reusing the SAME shared
# calculator/_metrics traversal the named-root rows use (no per-position root
# walk). Rows are keyed by normalized FEN; no-evidence in-book nodes are not
# materialized; no-evidence connected off-book nodes are no-data rows.
# ---------------------------------------------------------------------------


def _position_rows(calculator, *, telemetry=None):
    return {row.normalized_fen: row for row in calculator.compute_position_scores(telemetry=telemetry)}


def _calculator(graph, overlay, roots, *, seeds=None, now=None):
    return _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        now or datetime.now(timezone.utc),
        seeds=seeds,
    )


def test_position_row_metrics_match_named_root_score():
    # A scoreable position's direct row carries the SAME opening_score/confidence/
    # coverage/weighted_depth/sample_size as the named-root computation for that FEN.
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root, "Mainline"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[root] = _quality(root, 0.5, at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    overlay.nodes[e5] = _quality(e5, 0.5, at=datetime(2026, 1, 2, tzinfo=timezone.utc))
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)

    named = compute_root_score(root, "white", graph, overlay, roots, now=now)
    rows = _position_rows(_calculator(graph, overlay, roots, now=now))

    assert root in rows
    row = rows[root]
    assert row.in_book is True
    assert row.has_evidence is True
    assert row.opening_score == pytest.approx(named.opening_score)
    assert row.confidence == pytest.approx(named.confidence)
    assert row.coverage == pytest.approx(named.coverage)
    assert row.weighted_depth == pytest.approx(named.weighted_depth)
    assert row.sample_size == named.sample_size
    assert row.game_count == named.game_count
    assert row.last_practiced_at == named.last_practiced_at


def test_position_rows_skip_in_book_no_evidence_nodes():
    # Static in-book positions with no evidence below are represented by the graph,
    # not materialized as rows. The no-evidence opponent-turn leaf must NOT surface
    # _calc's perfect-looking (1.0, 1.0, 1.0, 0.0) result.
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    unplayed = _positions(["d2d4"])[1]  # in-book sibling with no evidence below
    graph = _graph([["e2e4", "e7e5"], ["d2d4"]])
    roots = _roots(_root(root, "Mainline"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[e5] = _quality(e5, 0.5)  # evidence only deep on the e4 line

    rows = _position_rows(_calculator(graph, overlay, roots))

    # The user-turn leaf e5 (has its own quality) and its ancestors are scored.
    assert e5 in rows and rows[e5].has_evidence is True
    assert root in rows and rows[root].has_evidence is True
    assert e4 in rows and rows[e4].has_evidence is True
    # The opponent-turn no-evidence in-book sibling is absent — no fabricated score.
    assert unplayed not in rows


def test_position_rows_include_connected_observed_off_book_as_no_data():
    # An observed off-book continuation with no evidence at/below is persisted as a
    # navigable no-data row (in_book False, metrics None) so the API can tell it
    # apart from an arbitrary unknown FEN.
    root = _positions([])[0]
    off_book = "8/8/8/8/8/8/4k3/4K3 b - -"  # not in graph
    graph = _graph([[]])
    roots = _roots(_root(root, "Start"))
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(root, off_book)] = _played_edge(root, off_book, "observed")
    overlay.nodes[root] = _quality(root, 0.5)  # evidence at root, none at/below off_book

    rows = _position_rows(_calculator(graph, overlay, roots))

    assert off_book in rows
    off_row = rows[off_book]
    assert off_row.in_book is False
    assert off_row.has_evidence is False
    assert off_row.opening_score is None
    assert off_row.confidence is None
    assert off_row.coverage is None
    assert off_row.weighted_depth is None
    assert off_row.sample_size == 0
    assert off_row.game_count == 0
    assert off_row.last_practiced_at is None


def test_position_rows_score_observed_off_book_with_evidence_below():
    # An observed off-book node WITH quality at/below gets a scored row (in_book
    # False, has_evidence True).
    root = _positions([])[0]
    off_book = "8/8/8/8/8/8/4k3/4K3 b - -"
    graph = _graph([[]])
    roots = _roots(_root(root, "Start"))
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(root, off_book)] = _played_edge(root, off_book, "observed")
    overlay.nodes[off_book] = _quality(off_book, 1.0)

    rows = _position_rows(_calculator(graph, overlay, roots))

    assert off_book in rows
    off_row = rows[off_book]
    assert off_row.in_book is False
    assert off_row.has_evidence is True
    assert off_row.opening_score is not None
    assert off_row.sample_size == 1


def test_position_rows_dedupe_transpositions_to_one_row_per_fen():
    # Two distinct UCI lines that reach the same normalized FEN collapse to ONE
    # position row (position identity is normalized FEN).
    root = _positions([])[0]
    left = _positions(["e2e4"])[1]
    right = _positions(["d2d4"])[1]
    leaf = _positions(["e2e4", "e7e5"])[2]
    graph = _graph([["e2e4"], ["d2d4"]])
    graph._nodes.setdefault(leaf, OpeningGraphNode(leaf, active_color(leaf)))
    graph._nodes[left].children["left-leaf"] = leaf
    graph._nodes[right].children["right-leaf"] = leaf
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, left, "e2e4")
    _prepared(overlay, root, right, "d2d4")
    overlay.edges[(left, leaf)] = _played_edge(left, leaf, "left-leaf")
    overlay.edges[(right, leaf)] = _played_edge(right, leaf, "right-leaf")
    overlay.nodes[root] = _quality(root, 0.8)
    overlay.nodes[leaf] = _quality(leaf, 0.9)

    all_rows = _calculator(graph, overlay, roots).compute_position_scores()
    leaf_rows = [row for row in all_rows if row.normalized_fen == leaf]
    assert len(leaf_rows) == 1


def test_position_rows_stop_at_book_middlegame_boundary():
    # Reference-only book branches stop at the raw middlegame predicate, so a
    # book middlegame child gets no position row; an observed continuation that
    # crosses the boundary off-book still does.
    root = _positions([])[0]
    observed_middle = "8/8/8/8/8/8/4k3/4K3 b - -"
    observed_continuation = "8/8/8/8/8/4k3/8/4K3 w - -"
    book_middle = "8/8/8/8/8/8/3k4/4K3 b - -"
    graph = _graph([[]])
    graph._nodes[observed_middle] = OpeningGraphNode(observed_middle, "black")
    graph._nodes[observed_continuation] = OpeningGraphNode(observed_continuation, "white")
    graph._nodes[book_middle] = OpeningGraphNode(book_middle, "black")
    graph._nodes[root].children = {"observed": observed_middle, "reference": book_middle}
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, observed_middle, "observed")
    overlay.edges[(observed_middle, observed_continuation)] = _played_edge(
        observed_middle, observed_continuation, "continuation"
    )
    overlay.nodes[observed_continuation] = _quality(observed_continuation, 1.0)
    moved = "8/8/8/8/8/4k3/8/3K4 b - -"  # the move that quality was measured on
    overlay.edges[(observed_continuation, moved)] = _played_edge(
        observed_continuation, moved, "moved", traversal_count=1, quality_sum=1.0,
        quality_count=overlay.nodes[observed_continuation].quality_count,
    )

    rows = _position_rows(_calculator(graph, overlay, roots))

    assert observed_continuation in rows
    assert book_middle not in rows


def test_position_scores_share_one_memoized_traversal():
    # Direct rows for every scoreable position come from ONE shared memoized
    # traversal: at most two _metrics records (natural + perfect) per reachable
    # FEN, never one independent root walk per visible card.
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    deep = _positions(["e2e4", "e7e5", "g1f3"])[3]
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    roots = _roots(_root(root, "Mainline"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    _prepared(overlay, e5, deep, "g1f3")
    overlay.nodes[root] = _quality(root, 0.5)
    overlay.nodes[e5] = _quality(e5, 0.6)
    overlay.nodes[deep] = _quality(deep, 0.7)
    calculator = _calculator(graph, overlay, roots)

    tel = PositionCalcTelemetry()
    rows = calculator.compute_position_scores(telemetry=tel)

    # Several scoreable positions, but the metric key count stays bounded by
    # 2 * domain (one actual + one perfect per reachable FEN).
    assert tel.scoreable_position_count >= 3
    assert tel.metric_key_count == len(calculator._metrics)
    assert tel.metric_key_count <= 2 * tel.domain_count
    assert tel.persisted_row_count == len(rows)


def test_compute_all_scores_shares_calculator_with_named_rows():
    # compute_all_scores returns named rows AND position rows from one calculator;
    # the named row and the position row for the same FEN carry identical metrics.
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root, "Mainline"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[root] = _quality(root, 0.5)
    overlay.nodes[e5] = _quality(e5, 0.5)
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)

    scores, eligible, positions = compute_all_scores(
        "white", graph, overlay, roots, now=now, include_synthetic_root=True
    )
    by_fen = {row.normalized_fen: row for row in positions}

    assert root in eligible
    assert scores[root].opening_score == pytest.approx(by_fen[root].opening_score)
    assert scores[root].coverage == pytest.approx(by_fen[root].coverage)
    assert scores[root].sample_size == by_fen[root].sample_size
    # The synthetic repertoire row anchors at the initial FEN, which is also the
    # scored position row for that FEN (one shared traversal).
    assert SYNTHETIC_INITIAL_FEN == root
    assert by_fen[root].has_evidence is True


def test_compute_all_scores_returns_no_positions_without_evidence():
    root = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(root, "Start"))
    overlay = EvidenceOverlay(1, "white")  # no quality and no observed edges

    scores, eligible, positions = compute_all_scores("white", graph, overlay, roots)

    assert scores == {}
    assert eligible == set()
    assert positions == []


def test_compute_all_scores_emits_off_book_no_data_rows_without_any_quality():
    # An overlay with a connected observed off-book edge but ZERO quality anywhere
    # (e.g. a played game not yet analyzed) must still surface the navigable off-book
    # no-data row. The named-root early-return optimization must not drop it, and it
    # must NOT fabricate a named/synthetic row.
    root = _positions([])[0]
    off_book = "8/8/8/8/8/8/4k3/4K3 b - -"  # not in graph
    graph = _graph([[]])
    roots = _roots(_root(root, "Start"))
    overlay = EvidenceOverlay(1, "white")
    overlay.edges[(root, off_book)] = _played_edge(root, off_book, "observed")

    scores, eligible, positions = compute_all_scores(
        "white", graph, overlay, roots, include_synthetic_root=True
    )

    # No named/synthetic rows without quality...
    assert scores == {}
    assert eligible == set()
    assert SYNTHETIC_INITIAL_FEN not in scores
    # ...but the connected observed off-book node is a navigable no-data row,
    # matching compute_position_scores() called directly.
    by_fen = {row.normalized_fen: row for row in positions}
    assert off_book in by_fen
    assert by_fen[off_book].in_book is False
    assert by_fen[off_book].has_evidence is False
    assert by_fen[off_book].opening_score is None


# ---------------------------------------------------------------------------
# Readiness folds (g-zc3p / g-5bcz): LCB on mastery + opponent-coverage gate.
#
# These exercise the scoring MATH around the calibrated production defaults
# (lcb_z=1.0, coverage_fold="gate", coverage_live_threshold=1), so tests that
# assert pre-fold arithmetic pass the neutral fields explicitly.
# ---------------------------------------------------------------------------


def _shared_calc(graph, overlay, roots, config, *, seeds=None):
    return _SharedCalculator(
        "white", graph, overlay, roots, config, datetime.now(timezone.utc), seeds=seeds
    )


def test_mastery_lcb_shrinks_thin_evidence():
    # LCB mastery = clamped normal approx clamp(mean - z*std, 0, 1). At z=0 it is
    # EXACTLY today's Beta-posterior mean; z>0 shrinks thin evidence below it.
    fen = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(fen))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[fen] = _quality(fen, 3.0, count=3)  # mean = (3+1)/(3+3) = 4/6

    def mastery(z: float) -> float:
        return _shared_calc(graph, overlay, roots, RootCalcConfig(lcb_z=z))._mastery(fen)

    assert mastery(0.0) == pytest.approx(4.0 / 6.0)  # unchanged at z=0
    a, b, total = 4.0, 2.0, 6.0  # a=quality_sum+alpha, b=(count-sum)+beta
    expected = 4.0 / 6.0 - math.sqrt(a * b / (total * total * (total + 1.0)))
    assert mastery(1.0) == pytest.approx(expected)
    assert mastery(1.0) < 4.0 / 6.0


def test_mastery_lcb_shrinks_zero_quality_prior_and_clamps():
    # DECIDED (no quality_count>0 guard): the LCB shrinks the UNEARNED prior too
    # (~0.33 -> ~0.10 at z=1), the backstop for the gate-alone line-606 leak.
    fen = _positions([])[0]
    graph = _graph([[]])
    roots = _roots(_root(fen))
    overlay = EvidenceOverlay(1, "white")  # no quality anywhere: prior only

    def mastery(z: float) -> float:
        return _shared_calc(graph, overlay, roots, RootCalcConfig(lcb_z=z))._mastery(fen)

    assert mastery(0.0) == pytest.approx(1.0 / 3.0)
    # a=1, b=2, total=3 → mean 1/3, std sqrt(2/36) ≈ 0.236 → ~0.10.
    assert mastery(1.0) == pytest.approx(1.0 / 3.0 - math.sqrt(2.0 / 36.0))
    assert mastery(1.0) < 1.0 / 3.0
    # Aggressive z clamps at 0 rather than going negative.
    assert mastery(10.0) == 0.0


def test_config_fingerprint_includes_readiness_fold_fields():
    base = root_calc_config_fingerprint()
    assert RootCalcConfig().lcb_z == 1.0
    assert RootCalcConfig().coverage_fold == "gate"
    assert RootCalcConfig().coverage_live_threshold == 1
    assert base != root_calc_config_fingerprint(RootCalcConfig(lcb_z=0.0))
    assert root_calc_config_fingerprint(_UNIFORM) != root_calc_config_fingerprint(
        replace(_UNIFORM, coverage_fold="gate_x_cov")  # not supported with "pooled"
    )
    assert base != root_calc_config_fingerprint(RootCalcConfig(coverage_live_threshold=2))


def test_config_rejects_unknown_coverage_fold():
    # Fail fast so a bad mode never silently behaves as "gate" in _calc.
    with pytest.raises(ValueError):
        RootCalcConfig(coverage_fold="bogus")
    for mode in ("off", "gate", "gate_x_cov"):
        assert _sm_v2_6_config(coverage_fold=mode).coverage_fold == mode


def _opponent_root_two_replies():
    # Player white; the named root is the OPPONENT node after 1.e4 (black to move),
    # with two book replies: e5 (covered/strong) and c5 (unprepared user leaf).
    opp = _positions(["e2e4"])[1]
    covered = _positions(["e2e4", "e7e5"])[2]
    uncovered = _positions(["e2e4", "c7c5"])[2]
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    roots = _roots(_root(opp))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[covered] = _quality(covered, 4.0, count=4)  # mastery 5/7, live=4
    # `uncovered` has no evidence: prior mastery, subtree not covered.
    return graph, overlay, roots, opp, covered, uncovered


def test_opponent_gate_removes_unprepared_line_freebie():
    # An unprepared opponent reply (user leaf, no evidence) returns the ~0.33
    # mastery prior with child_cov=1.0. Under "off" it collects that freebie; the
    # 0/1 gate ALONE zeroes it (subtree not covered), leaving only the covered reply.
    graph, overlay, roots, opp, _covered, _unc = _opponent_root_two_replies()

    def score(fold: str) -> float:
        return compute_root_score(
            opp,
            "white",
            graph,
            overlay,
            roots,
            _sm_v2_6_config(lcb_z=0.0, coverage_fold=fold, coverage_live_threshold=2),
        ).opening_score

    off = score("off")
    gate = score("gate")
    # off: 0.5*(5/7) + 0.5*(1/3) over a perfect denominator of 1.0.
    assert off == pytest.approx(100.0 * (0.5 * (5.0 / 7.0) + 0.5 * (1.0 / 3.0)))
    # gate: the uncovered reply contributes exactly 0 → only the covered credit.
    assert gate == pytest.approx(100.0 * (0.5 * (5.0 / 7.0)))
    assert gate < off


def test_perfect_pass_assumes_full_coverage():
    # The perfect pass uses branch_cov=1.0, so the coverage shortfall bites the
    # numerator only. Both replies count at full credit in the denominator (=1.0);
    # had perfect ALSO been gated, the uncovered branch would cancel and the score
    # would RISE above "off" instead of dropping.
    graph, overlay, roots, opp, _covered, _unc = _opponent_root_two_replies()
    off = compute_root_score(
        opp,
        "white",
        graph,
        overlay,
        roots,
        _sm_v2_6_config(lcb_z=0.0, coverage_fold="off", coverage_live_threshold=2),
    ).opening_score
    gate = compute_root_score(
        opp,
        "white",
        graph,
        overlay,
        roots,
        _sm_v2_6_config(lcb_z=0.0, coverage_fold="gate", coverage_live_threshold=2),
    ).opening_score
    # Perfect denominator = 1.0 (both replies full credit), so gate == 100*0.5*(5/7).
    assert gate == pytest.approx(100.0 * 0.5 * (5.0 / 7.0))
    # If perfect were gated too the denominator would be 0.5 → gate would be ~71 > off.
    assert gate < off


def test_deep_gap_penalized_once_gate_vs_gate_x_cov_diverge():
    # A coverage gap two opponent-nodes deep: opp1 -> u1 -> opp2 -> {covered, gap}.
    # The gate applies ONCE, at opp2 (where the gap hangs), γ-discounted upward.
    # gate_x_cov re-applies it at opp1 via child_cov(u1) — the double-count.
    opp1 = _positions(["e2e4"])[1]
    u1 = _positions(["e2e4", "e7e5"])[2]
    opp2 = _positions(["e2e4", "e7e5", "g1f3"])[3]
    covered = _positions(["e2e4", "e7e5", "g1f3", "b8c6"])[4]
    _gap = _positions(["e2e4", "e7e5", "g1f3", "d7d6"])[4]
    graph = _graph(
        [["e2e4", "e7e5", "g1f3", "b8c6"], ["e2e4", "e7e5", "g1f3", "d7d6"]]
    )
    roots = _roots(_root(opp1))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, u1, opp2, "g1f3")
    overlay.nodes[u1] = _quality(u1, 4.0, count=4)  # covered, mastery 5/7
    overlay.nodes[covered] = _quality(covered, 4.0, count=4)  # covered reply
    # `gap` has no evidence: opp2's uncovered reply.

    def score(fold: str) -> float:
        return compute_root_score(
            opp1,
            "white",
            graph,
            overlay,
            roots,
            _sm_v2_6_config(lcb_z=0.0, coverage_fold=fold, coverage_live_threshold=2),
        ).opening_score

    off, gate, gate_x_cov = score("off"), score("gate"), score("gate_x_cov")
    assert off > gate > gate_x_cov
    # The gap is penalized ONCE under gate but re-applied under gate_x_cov, so the
    # extra drop from gate→gate_x_cov dwarfs the single off→gate penalty.
    assert (gate - gate_x_cov) > (off - gate)


def test_line_606_gate_alone_leak_returns_node_mastery():
    # The one shape gate-alone leaks: a covered user node with book children but
    # NONE prepared returns node mastery (not 0), child_cov=0.0. gate-alone credits
    # weight*mastery (accepted, small, LCB-shrunk); gate_x_cov zeroes it.
    opp = _positions(["e2e4"])[1]
    user_node = _positions(["e2e4", "e7e5"])[2]  # covered, book child, none prepared
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    roots = _roots(_root(opp))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[user_node] = _quality(user_node, 4.0, count=4)  # covered, mastery 5/7
    # No prepared edge out of user_node → weights empty → the line-606 result shape.

    def score(fold: str) -> float:
        return compute_root_score(
            opp,
            "white",
            graph,
            overlay,
            roots,
            _sm_v2_6_config(lcb_z=0.0, coverage_fold=fold, coverage_live_threshold=2),
        ).opening_score

    off, gate, gate_x_cov = score("off"), score("gate"), score("gate_x_cov")
    assert gate == pytest.approx(off)  # gate-alone leaks the node mastery
    assert gate > 0.0
    assert gate_x_cov == pytest.approx(0.0)  # child_cov=0 zeroes it


def test_weighted_depth_shifts_under_global_lcb_swap():
    # weighted_depth = mastery*(1+γ*depth_sum) is mastery-driven, so the global LCB
    # swap lowers it too (an easy-to-miss consequence, hence explicit coverage).
    root, e4, e5 = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    overlay.nodes[root] = _quality(root, 1.0, count=1)
    overlay.nodes[e5] = _quality(e5, 1.0, count=1)

    depth0 = compute_root_score(
        root, "white", graph, overlay, roots, RootCalcConfig(lcb_z=0.0)
    ).weighted_depth
    depth1 = compute_root_score(
        root, "white", graph, overlay, roots, RootCalcConfig(lcb_z=1.0)
    ).weighted_depth
    assert depth1 < depth0


def test_position_score_hard_zero_for_all_gate_failing_opponent_turn():
    # compute_position_scores persists opening_score=0.0 with has_evidence=True for
    # an opponent-turn position whose reply subtrees ALL fail the coverage gate —
    # a genuine hard zero, DISTINCT from the None / has_evidence=False no-data path.
    root, opp, user_leaf = _positions(["e2e4", "e7e5"])  # opp=after e4 (black to move)
    off_book = "8/8/8/8/8/8/4k3/4K3 b - -"  # not in graph, no evidence below
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    # Thin evidence at the reply: subtree live=1, review=0 fails BOTH gate clauses.
    overlay.nodes[user_leaf] = _played_node(
        fen=user_leaf, quality_sum=0.5, quality_count=1, live_attempts=1
    )
    overlay.edges[(root, off_book)] = _played_edge(root, off_book, "observed")

    calc = _shared_calc(
        graph,
        overlay,
        roots,
        RootCalcConfig(lcb_z=0.0, coverage_fold="gate", coverage_live_threshold=2),
    )
    rows = {row.normalized_fen: row for row in calc.compute_position_scores()}

    # The all-gate-failing opponent-turn position: real hard zero, evidence present.
    assert rows[opp].has_evidence is True
    assert rows[opp].opening_score == pytest.approx(0.0)
    # The no-data path is untouched: None score, has_evidence False.
    assert rows[off_book].has_evidence is False
    assert rows[off_book].opening_score is None


# ---------------------------------------------------------------------------
# Report-fold config surface + fingerprint compatibility (g-report-cfg-fp).
#
# The compatibility axes (coverage_depth_decay plus the report-fold fields) are
# validated and first-class, but MUST NOT perturb the historical config
# fingerprints at their served/identity defaults. These GOLDEN hashes are pinned literals:
# a change here is a cache-invalidating fingerprint change and must be intentional.
# ---------------------------------------------------------------------------

# root_calc_config_fingerprint(RootCalcConfig()) — the sm-v2-8 production default.
GOLDEN = "45865db87f2ddb0222adf3df38dabeba7a569b962bb07d019c12e583ff3c5089"
# The sm-v2-7 and sm-v2-6 defaults, still byte-stable now that they are only comparators.
SM_V2_7_GOLDEN = "b9f5106b82aeea85b4ec82ee6a82bc91426c9b1a13a0d428ba7acc5aeb8ba797"
SM_V2_6_GOLDEN = "301c3130cad49253aa87df8f68f578ab7a320c5bc3401170ff5498d7986c1090"
# The literal historical sm-v2-3 config remains byte-stable for comparisons.
SM_V2_3_GOLDEN = (
    "7ca0d6541f2fcf372b7548e0e4caead118547335d424a9359fd5089706fcd262"
)
# root_calc_config_fingerprint(RootCalcConfig(lcb_z=0.0, coverage_fold="off")) — the
# historical pre-readiness baseline cell.
BASELINE_GOLDEN = "7dd8d067f55f88c26c150c192203bd58de57762aadaf43ab8b6752e3fa6b1bde"


def test_report_fold_axes_have_sm_v2_4_defaults():
    config = RootCalcConfig()
    assert config.report_fold_p == 0.5
    assert config.report_fold_scope == "user"
    assert config.report_self_term == "keep"
    # The contract id stays at v1 because the behavior is config-captured.
    assert REPORT_SCORER_CONTRACT_ID == "report-fold-v1"
    assert REPORT_FOLD_SCOPES == frozenset({"all", "user"})
    assert REPORT_SELF_TERM_MODES == frozenset({"keep", "drop_user"})


def test_config_fingerprint_pins_golden_hashes():
    # The served default intentionally moves, while the historical comparator
    # configs remain byte-stable.
    assert root_calc_config_fingerprint() == GOLDEN
    assert root_calc_config_fingerprint(RootCalcConfig()) == GOLDEN
    assert root_calc_config_fingerprint(_sm_v2_6_config()) == SM_V2_6_GOLDEN
    assert root_calc_config_fingerprint(_sm_v2_3_config()) == SM_V2_3_GOLDEN
    assert (
        root_calc_config_fingerprint(
            _sm_v2_3_config(lcb_z=0.0, coverage_fold="off")
        )
        == BASELINE_GOLDEN
    )


def test_coverage_depth_decay_default_preserves_golden_and_off_default_moves_it():
    assert RootCalcConfig().coverage_depth_decay == 0.79
    assert root_calc_config_fingerprint(RootCalcConfig()) == GOLDEN
    assert root_calc_config_fingerprint(
        RootCalcConfig(coverage_depth_decay=0.78)
    ) != root_calc_config_fingerprint(RootCalcConfig())
    assert root_calc_config_fingerprint(
        RootCalcConfig(coverage_depth_decay=0)
    ) == root_calc_config_fingerprint(
        RootCalcConfig(coverage_depth_decay=0.0)
    )


@pytest.mark.parametrize("bad_decay", [True, False, "0.79", 1j, None, [0.79]])
def test_config_rejects_non_real_coverage_depth_decay(bad_decay):
    with pytest.raises(TypeError):
        RootCalcConfig(coverage_depth_decay=bad_decay)


@pytest.mark.parametrize(
    "bad_decay",
    [float("nan"), float("inf"), float("-inf"), -0.01, 1.0, 2.0, 10**400],
)
def test_config_rejects_non_finite_or_out_of_range_coverage_depth_decay(
    bad_decay,
):
    with pytest.raises(ValueError):
        RootCalcConfig(coverage_depth_decay=bad_decay)


def test_config_fingerprint_omits_inert_report_fold_fields():
    # At p == 0 the fold is off, so report_fold_p and report_fold_scope select
    # nothing: historical identity configs stay on SM_V2_3_GOLDEN. Signed and int
    # zero canonicalize to the same +0.0.
    assert (
        root_calc_config_fingerprint(_sm_v2_3_config(report_fold_scope="user"))
        == SM_V2_3_GOLDEN
    )
    assert (
        root_calc_config_fingerprint(_sm_v2_3_config(report_fold_p=-0.0))
        == SM_V2_3_GOLDEN
    )
    assert (
        root_calc_config_fingerprint(_sm_v2_3_config(report_fold_p=0))
        == SM_V2_3_GOLDEN
    )
    assert (
        root_calc_config_fingerprint(
            _sm_v2_3_config(report_fold_p=0.0, report_fold_scope="user")
        )
        == SM_V2_3_GOLDEN
    )


def test_config_fingerprint_moves_for_active_axes():
    # Active p and drop_user each move the fingerprint off GOLDEN; the two active
    # scopes differ from each other.
    active_all = root_calc_config_fingerprint(
        RootCalcConfig(report_fold_p=0.5, report_fold_scope="all")
    )
    active_user = root_calc_config_fingerprint(
        RootCalcConfig(report_fold_p=0.5, report_fold_scope="user")
    )
    assert active_all != SM_V2_3_GOLDEN
    assert active_user == GOLDEN
    assert active_all != active_user

    drop_user = root_calc_config_fingerprint(
        _sm_v2_3_config(report_self_term="drop_user")
    )
    assert drop_user != SM_V2_3_GOLDEN


def test_config_fingerprint_scope_inert_when_only_drop_user_active():
    # drop_user moves the fingerprint, but with p == 0 the scope is still inert: two
    # drop_user configs differing only in scope share one fingerprint.
    drop_all = root_calc_config_fingerprint(
        _sm_v2_3_config(report_self_term="drop_user", report_fold_scope="all")
    )
    drop_user_scope = root_calc_config_fingerprint(
        _sm_v2_3_config(report_self_term="drop_user", report_fold_scope="user")
    )
    assert drop_all != SM_V2_3_GOLDEN
    assert drop_all == drop_user_scope


def test_config_canonicalizes_report_fold_p_int_to_float():
    # Accepted ints become floats so 0/0.0 and 1/1.0 share identity AND fingerprint.
    assert isinstance(RootCalcConfig(report_fold_p=1).report_fold_p, float)
    assert RootCalcConfig(report_fold_p=1).report_fold_p == 1.0
    assert root_calc_config_fingerprint(
        RootCalcConfig(report_fold_p=1)
    ) == root_calc_config_fingerprint(RootCalcConfig(report_fold_p=1.0))


@pytest.mark.parametrize("bad_p", [True, False])
def test_config_rejects_bool_report_fold_p(bad_p):
    # bool is a real int in Python; reject it before int→float would accept True as 1.
    with pytest.raises(TypeError):
        RootCalcConfig(report_fold_p=bad_p)


@pytest.mark.parametrize("bad_p", ["0.5", 1j, None, [0.5]])
def test_config_rejects_non_real_report_fold_p(bad_p):
    with pytest.raises(TypeError):
        RootCalcConfig(report_fold_p=bad_p)


@pytest.mark.parametrize("bad_p", [float("nan"), float("inf"), float("-inf"), -0.5, -1])
def test_config_rejects_non_finite_or_negative_report_fold_p(bad_p):
    with pytest.raises(ValueError):
        RootCalcConfig(report_fold_p=bad_p)


@pytest.mark.parametrize("bad_p", [10**400, -(10**400)])
def test_config_rejects_out_of_range_int_report_fold_p(bad_p):
    # An int too large to represent as a float overflows float(p); it must surface as
    # the promised ValueError (either sign), not a raw OverflowError.
    with pytest.raises(ValueError):
        RootCalcConfig(report_fold_p=bad_p)


def test_config_rejects_unknown_report_fold_scope_and_self_term():
    with pytest.raises(ValueError):
        RootCalcConfig(report_fold_scope="bogus")
    with pytest.raises(ValueError):
        RootCalcConfig(report_self_term="bogus")
    for scope in REPORT_FOLD_SCOPES:
        assert RootCalcConfig(report_fold_scope=scope).report_fold_scope == scope
    for mode in REPORT_SELF_TERM_MODES:
        assert RootCalcConfig(report_self_term=mode).report_self_term == mode


def test_config_fingerprint_none_returns_default():
    assert root_calc_config_fingerprint(None) == root_calc_config_fingerprint(
        RootCalcConfig()
    )


class _NotAConfig:
    """A config look-alike that is NOT a RootCalcConfig (has the same fields)."""

    report_fold_p = 0.0
    report_fold_scope = "all"
    report_self_term = "keep"


@pytest.mark.parametrize("bad", [0, 0.0, "", False, [], {}, _NotAConfig()])
def test_config_fingerprint_rejects_non_config_with_typeerror(bad):
    # Falsy values used to slip through the old ``config or RootCalcConfig()`` and be
    # silently treated as the default; the explicit None branch now rejects every
    # non-RootCalcConfig (falsy included) with TypeError. (Raw GridCell rejection is
    # covered in test_calibrate_opening_scores.)
    with pytest.raises(TypeError):
        root_calc_config_fingerprint(bad)


# ---------------------------------------------------------------------------
# Report-time coverage fold (Option A, g-report-fold-score).
#
# _direct_metrics multiplies ONLY opening_score by coverage_fraction ** report_fold_p
# when the row is in scope and p is active. The coverage channel of _calc is
# unchanged; confidence, displayed coverage, and weighted_depth stay byte-identical.
# _legacy_direct_metrics preserves the pre-fold body verbatim as the p == 0 oracle.
# ---------------------------------------------------------------------------

FOLD_NOW = datetime(2026, 1, 3, tzinfo=timezone.utc)


def _legacy_direct_metrics(calc, fen):
    """The pre-fold ``_direct_metrics`` body, preserved verbatim as a p==0 oracle.

    At ``report_fold_p == 0`` the production method must return values byte-identical
    to this oracle across all four channels. Kept test-only so a future edit to the
    live scorer cannot silently move the p==0 baseline without a red test.
    """
    key = _normalized(fen)
    score, confidence, coverage, depth = calc._calc(key, False)
    perfect_score, perfect_confidence, _, _ = calc._calc(key, True)
    return (
        100.0 * score / perfect_score if perfect_score > 0 else 0.0,
        (
            100.0 * confidence / perfect_confidence
            if perfect_confidence > 0
            else 0.0
        ),
        100.0 * coverage,
        depth,
    )


def _fold_calc(graph, overlay, roots, config, *, color="white", now=None, seeds=None):
    return _SharedCalculator(
        color, graph, overlay, roots, config, now or FOLD_NOW, seeds=seeds
    )


def _fold_fixture():
    """Player white; one graph giving both turns fractional Coverage.

    ``root`` (white → USER turn) has a single prepared edge to ``opp`` (black →
    OPPONENT turn). ``opp`` has two book replies: ``covered`` (evidence-bearing, so
    locally covered) and an unprepared ``c5`` leaf (no evidence, uncovered). The
    opponent card is exactly 50% covered; the root aggregates ``opp``'s inclusive
    visited local unit and descendant mass, giving
    ``(1 + delta / 2) / (1 + delta)``. Both rows carry positive quality and non-zero
    confidence (fresh live evidence), so the fold has real channels to isolate.
    Returns ``(graph, overlay, roots, root, opp, covered)``.
    """
    root, opp = _positions(["e2e4"])
    covered = _positions(["e2e4", "e7e5"])[2]
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    roots = _roots(_root(root, "Root"), _root(opp, "Opp"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, opp, "e2e4")
    overlay.edges[(opp, covered)] = _played_edge(
        opp, covered, "e7e5", traversal_count=1
    )
    overlay.nodes[root] = _quality(root, 2.0, count=2, at=FOLD_NOW)
    overlay.nodes[covered] = _quality(covered, 4.0, count=4, at=FOLD_NOW)
    return graph, overlay, roots, root, opp, covered


@pytest.mark.parametrize(
    "config",
    [_sm_v2_3_config(), _neutral_config(coverage_live_threshold=1)],
    ids=["sm-v2-3", "historical-baseline"],
)
def test_report_fold_p0_matches_legacy_oracle(config):
    # p == 0 is byte-identical to the pre-fold scorer on ALL four channels, for both
    # the production default and the historical baseline, across user-turn rows,
    # opponent-turn rows, AND the shared position-row funnel.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    calc = _fold_calc(graph, overlay, roots, config)

    assert active_color(root) == "white"  # user turn
    assert active_color(opp) == "black"  # opponent turn
    for fen in (root, opp, covered):
        assert calc._direct_metrics(fen) == _legacy_direct_metrics(calc, fen)

    # Position rows run the same _direct_metrics; every scored row matches the oracle.
    rows = _position_rows(calc)
    scored = [row for row in rows.values() if row.has_evidence]
    assert scored  # the fixture yields at least one scored row
    for fen, row in rows.items():
        if not row.has_evidence:
            continue
        q, c, cov, d = _legacy_direct_metrics(calc, fen)
        assert (row.opening_score, row.confidence, row.coverage, row.weighted_depth) == (
            q,
            c,
            cov,
            d,
        )


def test_report_fold_uses_raw_fraction_not_percent():
    # The multiplier is coverage_fraction ** p (raw 0..1), NOT the displayed percent.
    # The fixture's exact recursive breadth shrinks the score; a percent fold would
    # blow it up by orders of magnitude.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    base = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    quality, _, cov_pct, _ = base._direct_metrics(root)
    frac = cov_pct / 100.0
    decay = RootCalcConfig().coverage_depth_decay
    assert frac == pytest.approx((1.0 + decay / 2.0) / (1.0 + decay))
    assert quality > 0.0

    p = 2.0
    active = _fold_calc(
        graph, overlay, roots, _sm_v2_6_config(report_fold_p=p, report_fold_scope="all")
    )
    folded, _, _, _ = active._direct_metrics(root)
    assert folded == pytest.approx(quality * frac**p)
    assert folded < quality
    # The percent reading would give a wildly larger number; pin that we are NOT it.
    assert folded != pytest.approx(quality * cov_pct**p)


@pytest.mark.parametrize("p", [0.5, 1.0, 2.0])
@pytest.mark.parametrize(
    "scope,fen_key,in_scope",
    [
        ("all", "root", True),
        ("all", "opp", True),
        ("user", "root", True),
        ("user", "opp", False),
    ],
)
def test_report_fold_isolates_opening_score(p, scope, fen_key, in_scope):
    # Only opening_score moves, and only for in-scope rows. Confidence, displayed
    # coverage, and weighted_depth are byte-identical to p == 0 regardless of scope.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    fen = {"root": root, "opp": opp}[fen_key]

    base = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    quality, confidence, cov_pct, depth = base._direct_metrics(fen)
    frac = cov_pct / 100.0
    # Every fixture row is genuinely fractional and positive before we assert motion.
    assert 0.0 < frac < 1.0
    assert quality > 0.0

    active = _fold_calc(
        graph, overlay, roots, _sm_v2_6_config(report_fold_p=p, report_fold_scope=scope)
    )
    folded_q, folded_c, folded_cov, folded_d = active._direct_metrics(fen)

    # Non-score channels never move — same non-zero values as the unfolded row.
    assert (folded_c, folded_cov, folded_d) == (confidence, cov_pct, depth)
    if in_scope:
        assert folded_q == pytest.approx(quality * frac**p)
        assert folded_q < quality
    else:
        # Out of scope: effective multiplier 1.0, opening_score untouched.
        assert folded_q == quality


def test_served_fold_reads_the_session_ramped_operand():
    # Served defaults: only a user-turn row's score is folded, by the square root of the
    # ramped operand rather than of displayed Coverage, and no other channel moves.
    graph, overlay, roots, root, opp, _covered = _fold_fixture()
    unfolded = _fold_calc(graph, overlay, roots, RootCalcConfig(report_fold_p=0.0))
    served = _fold_calc(graph, overlay, roots, RootCalcConfig())
    (operand,) = compute_root_coverage_decay_sweep(
        root, "white", graph, overlay, roots,
        (RootCalcConfig.coverage_depth_decay,),
        visit_k=RootCalcConfig.report_fold_visit_k,
    ).values()

    quality, *others = unfolded._direct_metrics(root)
    folded, *served_others = served._direct_metrics(root)
    assert folded == pytest.approx(quality * math.sqrt(operand))
    assert served_others == others
    # Thinly played, so the ramp is stricter than the Coverage the row shows.
    assert 0.0 < operand < others[1] / 100.0
    assert served._direct_metrics(opp) == unfolded._direct_metrics(opp)


def test_report_fold_out_of_scope_multiplier_is_identity():
    # Semantic multiplier-1.0 check: a user-scope fold leaves the opponent-turn row
    # exactly at its p == 0 value even though that row IS fractionally covered.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    base = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    dormant = base._direct_metrics(opp)
    assert 0.0 < dormant[2] / 100.0 < 1.0  # fractional, so a fold WOULD have moved it

    user_scope = _fold_calc(
        graph,
        overlay,
        roots,
        _sm_v2_6_config(report_fold_p=1.5, report_fold_scope="user"),
    )
    assert user_scope._direct_metrics(opp) == dormant


def test_sm_v2_6_full_coverage_user_turn_fold_is_identity():
    graph, overlay, roots, root, _opp, _covered = _fold_fixture()
    uncovered = _positions(["e2e4", "c7c5"])[2]
    opponent = _positions(["e2e4"])[1]
    overlay.edges[(opponent, uncovered)] = _played_edge(
        opponent, uncovered, "c7c5", traversal_count=1
    )
    overlay.nodes[uncovered] = _quality(
        uncovered, 4.0, count=4, at=FOLD_NOW
    )

    historical = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    current = _fold_calc(graph, overlay, roots, _sm_v2_6_config())
    historical_metrics = historical._direct_metrics(root)
    current_metrics = current._direct_metrics(root)

    assert historical_metrics[2] == pytest.approx(100.0)
    assert current_metrics == pytest.approx(historical_metrics)


def test_zero_coverage_user_turn_hard_zeros_positive_quality():
    # A user-turn row can have structural book children but no prepared edge. Its
    # own mastery still gives the historical p=0 scorer positive quality, while the
    # coverage channel is exactly zero. The active sqrt fold intentionally makes
    # that readiness score a hard 0.0 without changing the other reported channels.
    root, child = _positions(["e2e4"])
    graph = _graph([["e2e4"]])
    roots = _roots(_root(root, "Unprepared Root"))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[root] = _quality(root, 2.0, count=2, at=FOLD_NOW)

    structural_children = graph.get_children(root)
    assert set(structural_children) == {"e2e4"}
    assert structural_children["e2e4"].fen == child
    assert not overlay.edges

    historical = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    current = _fold_calc(graph, overlay, roots, RootCalcConfig())
    historical_quality, confidence, coverage, depth = historical._direct_metrics(root)
    current_quality, current_confidence, current_coverage, current_depth = (
        current._direct_metrics(root)
    )

    assert historical_quality > 0.0
    assert coverage == pytest.approx(0.0)
    assert current_quality == pytest.approx(0.0)
    assert (current_confidence, current_coverage, current_depth) == pytest.approx(
        (confidence, coverage, depth)
    )


def test_visit_coverage_ignores_ghost_score_weight_and_stays_bounded():
    # Score/preparation weights may include a ghost-only branch and accumulate one
    # ULP above 1. Visit coverage has independent uniform route buckets: it excludes
    # that branch and returns the true-leaf identity.
    root = _positions([])[0]
    moves = ("e2e4", "d2d4", "c2c4", "g1f3")
    children_by_move = {move: _positions([move])[1] for move in moves}
    graph = _graph([[move] for move in moves])
    roots = _roots(_root(root, "Fully covered root"))
    overlay = EvidenceOverlay(1, "white")

    # In sorted-child order the weight bases are [1, 3, 12, 6]. The first child is
    # prepared by ghost-target status (zero attempts + rho=1); the others are
    # prepared by 2/11/5 live attempts. _get_weights' renormalization produces the
    # observed one-ULP overshoot. Coverage follows only the traversed routes.
    moves_by_child = {child: move for move, child in children_by_move.items()}
    ordered_children = sorted(children_by_move.values())
    overlay.nodes[ordered_children[0]] = _played_node(
        ordered_children[0], is_ghost_target=True
    )
    for child, attempts in zip(ordered_children[1:], (2, 11, 5), strict=True):
        _prepared(overlay, root, child, moves_by_child[child], attempts=attempts)

    historical = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    weights = historical._get_weights(root)
    assert sum(weights.values()) == 1.0000000000000002
    assert set(historical._get_coverage_weights(root)) == set(ordered_children[1:])
    assert historical._calc(root, False)[2] == 1.0
    unfolded = historical._direct_metrics(root)

    active = _fold_calc(graph, overlay, roots, _sm_v2_6_config())
    assert active._calc(root, False)[2] == 1.0
    assert active._direct_metrics(root) == unfolded


@pytest.mark.parametrize(
    ("near_boundary", "expected_score"),
    [(1.0 + 5e-10, 60.0), (-5e-10, 0.0)],
)
def test_report_fold_clamps_both_tolerated_coverage_boundaries(
    near_boundary, expected_score
):
    # The epsilon policy is symmetric even though positive accumulation drift is the
    # production case. Clamp only the exponent operand: the displayed coverage stays
    # raw to preserve the report fold's non-score-channel identity contract.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    key = _normalized(root)
    active = _fold_calc(graph, overlay, roots, _sm_v2_6_config())
    active._metrics[(key, False)] = (0.6, 0.0, near_boundary, 0.5)
    active._metrics[(key, True)] = (1.0, 0.0, 1.0, 0.5)

    assert active._direct_metrics(root) == (
        expected_score,
        0.0,
        100.0 * near_boundary,
        0.5,
    )


def test_report_fold_invalid_active_coverage_fails_closed():
    # An active, in-scope row materially outside the tolerated [0, 1] float boundary
    # still raises rather than returning a complex/NaN score. The FEN and offending
    # value stay available in-process but are absent from the rendered message.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    key = _normalized(root)

    for bad in (1.0 + 1e-8, 1.5, -1e-8, -0.1, math.nan, math.inf):
        active = _fold_calc(
            graph,
            overlay,
            roots,
            _sm_v2_6_config(report_fold_p=0.5, report_fold_scope="all"),
        )
        # Poison the shared memo so _calc surfaces an out-of-range coverage fraction.
        active._metrics[(key, False)] = (0.6, 0.0, bad, 0.5)
        active._metrics[(key, True)] = (1.0, 0.0, 1.0, 0.5)
        with pytest.raises(OpeningCoverageValidationError) as raised:
            active._direct_metrics(root)
        assert isinstance(raised.value, ValueError)
        assert raised.value.cause == "report_fold_bounds"
        assert raised.value.normalized_fen == key
        if math.isnan(bad):
            assert math.isnan(raised.value.coverage)
        else:
            assert raised.value.coverage == bad
        assert key not in str(raised.value)
        assert repr(bad) not in str(raised.value)

        # p == 0 never evaluates the power or validates coverage: same poison passes.
        dormant = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
        dormant._metrics[(key, False)] = (0.6, 0.0, bad, 0.5)
        dormant._metrics[(key, True)] = (1.0, 0.0, 1.0, 0.5)
        _, _, cov, _ = dormant._direct_metrics(root)
        if math.isnan(bad):
            assert math.isnan(cov)
        else:
            assert cov == pytest.approx(100.0 * bad)

    # An out-of-scope active row also skips validation entirely (never powers).
    opp_key = _normalized(opp)
    out_of_scope = _fold_calc(
        graph,
        overlay,
        roots,
        _sm_v2_6_config(report_fold_p=0.5, report_fold_scope="user"),
    )
    out_of_scope._metrics[(opp_key, False)] = (0.6, 0.0, 1.5, 0.3)
    out_of_scope._metrics[(opp_key, True)] = (1.0, 0.0, 1.0, 0.3)
    _, _, cov, _ = out_of_scope._direct_metrics(opp)
    assert cov == pytest.approx(150.0)


def test_isolate_rows_omits_only_invalid_reported_rows(monkeypatch):
    root, e4 = _positions(["e2e4"])
    d4 = _positions(["d2d4"])[1]
    graph = _graph([["e2e4"], ["d2d4"]])
    roots = _roots(_root(e4, "Healthy"), _root(d4, "Corrupt"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, e4, "e2e4")
    _prepared(overlay, root, d4, "d2d4")
    overlay.nodes[e4] = _quality(e4, 1.0)
    overlay.nodes[d4] = _quality(d4, 1.0)

    original = _SharedCalculator._fold_coverage_fraction

    def poisoned_coverage(self, fen, **kwargs):
        if _normalized(fen) == d4:
            return 1.5
        return original(self, fen, **kwargs)

    monkeypatch.setattr(_SharedCalculator, "_fold_coverage_fraction", poisoned_coverage)
    isolation = RowIsolationTelemetry()
    scores, eligible, positions = compute_all_scores(
        "white",
        graph,
        overlay,
        roots,
        config=RootCalcConfig(report_fold_scope="all"),
        include_synthetic_root=True,
        failure_policy="isolate_rows",
        row_isolation=isolation,
    )
    positions_by_fen = {row.normalized_fen: row for row in positions}

    assert eligible == {e4, d4}
    assert e4 in scores and e4 in positions_by_fen
    assert d4 not in scores and d4 not in positions_by_fen
    assert all(
        summary.opening_key != d4
        for score in scores.values()
        for summary in (
            score.strongest_branch,
            score.weakest_branch,
            score.underexposed_branch,
        )
        if summary is not None
    )
    assert isolation.snapshot().omitted_root_row_count == 1
    assert isolation.snapshot().omitted_position_row_count == 1
    assert isolation.snapshot().report_fold_bounds_count == 2

    # Direct calculator callers get the same isolation semantics even when they do
    # not need aggregate telemetry and omit the optional collector.
    direct = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(report_fold_scope="all"),
        FOLD_NOW,
    )
    direct_scores = direct.compute_roots(
        [roots.get_root(e4), roots.get_root(d4)],
        include_branch_summaries=False,
        failure_policy="isolate_rows",
    )
    direct_positions = {
        row.normalized_fen: row
        for row in direct.compute_position_scores(failure_policy="isolate_rows")
    }
    assert e4 in direct_scores and d4 not in direct_scores
    assert e4 in direct_positions and d4 not in direct_positions


def test_opportunity_failure_negative_memo_is_private_and_fold_independent(monkeypatch):
    root, opponent, leaf = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    roots = _roots(_root(root, "Root"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root, opponent, "e2e4")
    overlay.nodes[root] = _quality(root, 1.0)
    calculator = _SharedCalculator(
        "white",
        graph,
        overlay,
        roots,
        RootCalcConfig(report_fold_p=0.0, report_fold_scope="user"),
        FOLD_NOW,
    )
    original = _SharedCalculator._get_coverage_weights
    corrupt_calls = 0

    def corrupt_opportunity_weights(self, fen):
        nonlocal corrupt_calls
        if _normalized(fen) == opponent:
            corrupt_calls += 1
            return {leaf: 10.0}
        return original(self, fen)

    monkeypatch.setattr(
        _SharedCalculator, "_get_coverage_weights", corrupt_opportunity_weights
    )

    with pytest.raises(OpeningCoverageValidationError) as first:
        calculator._direct_metrics(root)
    with pytest.raises(OpeningCoverageValidationError) as second:
        calculator._direct_metrics(root)

    assert first.value.cause == second.value.cause == "opportunity_invariant"
    assert first.value.normalized_fen == opponent
    assert opponent not in str(first.value)
    assert "2.0" not in str(first.value)
    assert corrupt_calls == 1
    # The reported card root excludes its own inclusive mass; its failed child is
    # negatively memoized and the second report reuses that failure.
    assert root not in calculator._coverage_failures
    assert opponent in calculator._coverage_failures
    assert root not in calculator._coverage_masses
    assert opponent not in calculator._coverage_masses
    assert (root, False) not in calculator._metrics


@pytest.mark.parametrize(
    "child_mass",
    [
        pytest.param((-1.0, 1.0), id="earned-negative"),
        pytest.param((4.0, 1.0), id="earned-above-available"),
        pytest.param((0.0, 10.0), id="available-above-geometric-cap"),
    ],
)
def test_coverage_geometric_invariant_rejects_each_inequality(
    monkeypatch, child_mass
):
    root, child = _positions(["e2e4"])
    calculator = _SharedCalculator(
        "white",
        _graph([["e2e4"]]),
        EvidenceOverlay(1, "white"),
        _roots(_root(root)),
        RootCalcConfig(),
        FOLD_NOW,
    )
    original = _SharedCalculator._coverage_opportunity_mass

    def inject_child_mass(self, fen):
        if _normalized(fen) == child:
            return child_mass
        return original(self, fen)

    monkeypatch.setattr(
        _SharedCalculator,
        "_coverage_opportunity_mass",
        inject_child_mass,
    )
    with pytest.raises(OpeningCoverageValidationError) as raised:
        calculator._coverage_opportunity_mass(root)
    assert raised.value.cause == "opportunity_invariant"


def test_valid_deep_coverage_mass_can_approach_the_geometric_cap(monkeypatch):
    decay = 0.99
    node_count = 501
    fens = [
        f"synthetic-{index} {'w' if index % 2 == 0 else 'b'} - -"
        for index in range(node_count)
    ]
    nodes = {
        fen: OpeningGraphNode(fen, active_color(fen)) for fen in fens
    }
    for index, fen in enumerate(fens[:-1]):
        nodes[fen].children[f"move-{index}"] = fens[index + 1]
    graph = OpeningGraph(nodes, fens[0])
    monkeypatch.setattr(
        "app.opening_rootcalc.is_middlegame_position", lambda _fen: False
    )
    calculator = _SharedCalculator(
        "white",
        graph,
        EvidenceOverlay(1, "white"),
        _roots(_root(fens[0])),
        RootCalcConfig(coverage_depth_decay=decay),
        FOLD_NOW,
    )

    earned, available = calculator._coverage_opportunity_mass(fens[0])
    geometric_cap = 1.0 / (1.0 - decay)
    assert earned == 0.0
    assert 0.99 * geometric_cap < available < geometric_cap


def test_report_fold_named_root_and_position_row_agree():
    # Named-root and position rows share _direct_metrics, so the fold reaches both
    # identically — and it genuinely bites (the folded root scores below its p==0 row).
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    config = RootCalcConfig(report_fold_p=0.75, report_fold_scope="all")

    named = compute_root_score(root, "white", graph, overlay, roots, config, now=FOLD_NOW)
    rows = _position_rows(_fold_calc(graph, overlay, roots, config))
    row = rows[root]
    assert row.opening_score == pytest.approx(named.opening_score)
    assert row.confidence == pytest.approx(named.confidence)
    assert row.coverage == pytest.approx(named.coverage)
    assert row.weighted_depth == pytest.approx(named.weighted_depth)

    unfolded = compute_root_score(
        root, "white", graph, overlay, roots, _sm_v2_3_config(), now=FOLD_NOW
    )
    assert named.opening_score < unfolded.opening_score


# ---------------------------------------------------------------------------
# B1 report_self_term="drop_user" pre-fold quality (g-drop-user-score).
#
# For a reported user-turn row with a nonempty prepared-child weight set and a
# positive child perfect denominator, _direct_metrics scores the row by the
# CHILD-ONLY ratio 100 * sum(w * child_natural) / sum(w * child_perfect) instead
# of the ordinary aggregate node ratio — the node's own mastery self-term is
# dropped. It changes ONLY opening_score; confidence/coverage/weighted_depth and
# _calc's recursion are untouched. Opponent turns, user leaves, empty prepared-
# child sets, and non-positive child denominators all keep the ordinary ratio.
# Orthogonal to, and composed exactly once with, the report_fold_p coverage fold.
#
# _fold_fixture (above) gives root a single prepared child (opp) with a positive
# perfect denominator — the qualifying user-turn shape — while opp is an opponent
# turn and `covered` is a user-turn leaf, so one fixture exercises the arm and two
# of its fallbacks at once.
# ---------------------------------------------------------------------------


def test_drop_user_moves_only_score_vs_keep():
    # keep vs drop_user on identical evidence: confidence, displayed coverage, and
    # weighted_depth are byte-identical on EVERY row; only opening_score may move, and
    # only for the qualifying user-turn row.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    keep = _fold_calc(graph, overlay, roots, RootCalcConfig())  # report_self_term="keep"
    drop = _fold_calc(graph, overlay, roots, RootCalcConfig(report_self_term="drop_user"))

    assert active_color(root) == "white"  # user turn, prepared child → arm applies
    assert active_color(opp) == "black"  # opponent turn → ordinary ratio
    for fen in (root, opp, covered):
        k = keep._direct_metrics(fen)
        d = drop._direct_metrics(fen)
        # Non-score channels never move.
        assert (d[1], d[2], d[3]) == (k[1], k[2], k[3])

    # The user-turn row with prepared children and a positive child denominator is the
    # only score that changes; it drops the mastery self-term so it reads differently.
    assert drop._direct_metrics(root)[0] != keep._direct_metrics(root)[0]
    # Opponent turn and the user leaf keep the ordinary ratio exactly.
    assert drop._direct_metrics(opp)[0] == keep._direct_metrics(opp)[0]
    assert drop._direct_metrics(covered)[0] == keep._direct_metrics(covered)[0]


def test_drop_user_selects_child_only_ratio():
    # The qualifying user-turn score equals the child-only ratio computed independently
    # from _get_weights + memoized _calc — NOT algebraically recovered from the node
    # score, and NOT the ordinary node ratio.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    key = _normalized(root)

    base = _fold_calc(graph, overlay, roots, _sm_v2_3_config())
    weights = base._get_weights(key)
    assert weights  # nonempty prepared-child set
    child_natural = sum(w * base._calc(c, False)[0] for c, w in weights.items())
    child_perfect = sum(w * base._calc(c, True)[0] for c, w in weights.items())
    assert child_perfect > 0.0
    child_only = 100.0 * child_natural / child_perfect

    drop = _fold_calc(
        graph,
        overlay,
        roots,
        _sm_v2_3_config(report_self_term="drop_user"),
    )
    dropped_q = drop._direct_metrics(root)[0]
    assert dropped_q == pytest.approx(child_only)
    # It is genuinely the child-only ratio, not the ordinary aggregate node ratio.
    ordinary_q = base._direct_metrics(root)[0]
    assert dropped_q != pytest.approx(ordinary_q)


def test_drop_user_opponent_turn_keeps_ordinary_ratio():
    # Opponent-turn rows always retain the ordinary ratio, even though opp HAS a
    # nonempty weight set (so the user-turn arm would have fired on the same shape).
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    assert active_color(opp) == "black"
    keep = _fold_calc(graph, overlay, roots, RootCalcConfig())
    drop = _fold_calc(graph, overlay, roots, RootCalcConfig(report_self_term="drop_user"))
    assert drop._get_weights(_normalized(opp))  # not vacuously empty
    assert drop._direct_metrics(opp) == keep._direct_metrics(opp)


def test_drop_user_user_leaf_falls_back_to_ordinary():
    # Fallback shape 1: a user-turn LEAF has an empty weight set, so drop_user falls
    # back to the ordinary node ratio (== keep).
    fen = _positions([])[0]
    assert active_color(fen) == "white"  # user turn
    graph = _graph([[]])  # no children → leaf
    roots = _roots(_root(fen))
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[fen] = _quality(fen, 1.5, count=3, at=FOLD_NOW)

    keep = _fold_calc(graph, overlay, roots, RootCalcConfig())
    drop = _fold_calc(graph, overlay, roots, RootCalcConfig(report_self_term="drop_user"))
    assert not drop._get_weights(_normalized(fen))  # empty because leaf
    assert drop._direct_metrics(fen) == keep._direct_metrics(fen)


def test_drop_user_no_prepared_children_falls_back_to_ordinary():
    # Fallback shape 2: a user-turn row with a STRUCTURAL child but no prepared edge has
    # an empty weight set (distinct from a leaf), so drop_user falls back to ordinary.
    root, opp = _positions(["e2e4"])
    assert active_color(root) == "white"  # user turn
    graph = _graph([["e2e4", "e7e5"]])  # root has a structural child (opp)...
    roots = _roots(_root(root))
    overlay = EvidenceOverlay(1, "white")
    # ...but NO _prepared() call and no ghost target → the edge is not prepared.
    overlay.nodes[root] = _quality(root, 1.0, count=1, at=FOLD_NOW)

    keep = _fold_calc(graph, overlay, roots, RootCalcConfig())
    drop = _fold_calc(graph, overlay, roots, RootCalcConfig(report_self_term="drop_user"))
    key = _normalized(root)
    assert drop._structural_children(key)  # NOT a leaf — it has a structural child
    assert not drop._get_weights(key)  # ...yet the prepared-child weight set is empty
    assert drop._direct_metrics(root) == keep._direct_metrics(root)


def test_drop_user_nonpositive_child_denominator_falls_back():
    # Fallback shape 3: nonempty prepared-child weights but child_perfect_sum == 0. A
    # narrow perfect-child _calc stub (poisoned memo) forces the zero denominator; the
    # row must fall back to the ordinary node ratio rather than dividing by zero.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    drop = _fold_calc(graph, overlay, roots, _sm_v2_6_config(report_self_term="drop_user"))
    key = _normalized(root)

    weights = drop._get_weights(key)
    assert weights  # nonempty prepared-child set (so we reach the denominator guard)
    # Stub _calc via the shared memo: node ratio 100 * 0.42 / 1.4 = 30.0, and every
    # prepared child returns a POSITIVE natural score but a ZERO perfect score, so
    # child_perfect_sum collapses to 0 while child_natural_sum stays positive.
    drop._metrics[(key, False)] = (0.42, 0.0, 1.0, 0.7)
    drop._metrics[(key, True)] = (1.4, 0.0, 1.0, 0.7)
    for child in weights:
        drop._metrics[(child, False)] = (0.9, 0.0, 1.0, 0.0)
        drop._metrics[(child, True)] = (0.0, 0.0, 1.0, 0.0)

    q, _, _, _ = drop._direct_metrics(root)
    assert q == pytest.approx(100.0 * 0.42 / 1.4)  # ordinary node ratio, not 0/0


def test_drop_user_composes_with_fold_exactly_once():
    # Combined axis: p > 0, drop_user, 0 < coverage < 1. The reported score equals the
    # INDEPENDENTLY computed child-only quality * coverage ** p, folded exactly once —
    # not the ordinary ratio, not folded twice, verified without any debug field.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    p = 1.5
    key = _normalized(root)

    base = _fold_calc(graph, overlay, roots, _sm_v2_6_config())
    _, base_conf, cov_pct, base_depth = base._direct_metrics(root)
    frac = cov_pct / 100.0
    assert 0.0 < frac < 1.0  # a real fractional coverage the fold can bite

    # Child-only quality from primitives (drop_user/fold never touch _calc or weights).
    weights = base._get_weights(key)
    child_natural = sum(w * base._calc(c, False)[0] for c, w in weights.items())
    child_perfect = sum(w * base._calc(c, True)[0] for c, w in weights.items())
    assert child_perfect > 0.0
    child_only = 100.0 * child_natural / child_perfect

    active = _fold_calc(
        graph,
        overlay,
        roots,
        _sm_v2_6_config(
            report_fold_p=p, report_fold_scope="all", report_self_term="drop_user"
        ),
    )
    folded_q, folded_conf, folded_cov, folded_depth = active._direct_metrics(root)

    # Folded exactly once over the child-only quality.
    assert folded_q == pytest.approx(child_only * frac**p)
    # Not folded twice (would be child_only * frac ** (2p), strictly smaller here).
    assert folded_q != pytest.approx(child_only * frac ** (2 * p))
    # Not the keep-ratio folded: the self-term arm genuinely moved the numerator.
    ordinary_folded = base._direct_metrics(root)[0] * frac**p
    assert folded_q != pytest.approx(ordinary_folded)
    # The fold + self-term still touch only opening_score.
    assert (folded_conf, folded_cov, folded_depth) == (base_conf, cov_pct, base_depth)


# ---------------------------------------------------------------------------
# Report-stage debug/observability fields (g-report-debug-api).
#
# When debug is on, _direct_metrics back-fills four report-stage fields on the
# shared per-FEN NodeDebug for the REPORTED row only: pre_fold_quality (the base
# actually selected by keep/drop_user/keep_fallback), reported_score
# (pre_fold_quality * report_fold_multiplier, i.e. the returned opening_score),
# report_fold_multiplier (coverage ** p for an active in-scope row, else 1.0), and
# report_self_term_effective. A FEN only ever visited as a descendant stays null.
# The NodeDebug objects are shared and mutable, so a later report is visible
# through an earlier RootScore snapshot. Debug is pure observation: with it off no
# node is created and scores are byte-identical.
# ---------------------------------------------------------------------------


def _debug_calc(graph, overlay, roots, config, *, color="white", now=None, seeds=None):
    return _SharedCalculator(
        color, graph, overlay, roots, config, now or FOLD_NOW, debug=True, seeds=seeds
    )


def _debug_node(calc, fen):
    return calc.debug_nodes[_normalized(fen)]


def test_report_debug_reported_score_identity_on_every_row():
    # On every reported row the four fields are non-null and internally consistent:
    # reported_score is EXACTLY the returned opening_score and EXACTLY
    # pre_fold_quality * report_fold_multiplier. Uses an active fold + drop_user so
    # neither the multiplier nor the self-term arm is a trivial identity.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    p = 1.5
    calc = _debug_calc(
        graph,
        overlay,
        roots,
        RootCalcConfig(
            report_fold_p=p, report_fold_scope="all", report_self_term="drop_user"
        ),
    )
    for fen in (root, opp, covered):
        returned = calc._direct_metrics(fen)
        node = _debug_node(calc, fen)
        assert node.pre_fold_quality is not None
        assert node.reported_score is not None
        assert node.report_fold_multiplier is not None
        assert node.report_self_term_effective is not None
        # reported_score IS the returned opening_score, and == pre_fold * multiplier.
        assert node.reported_score == returned[0]
        assert (
            node.reported_score
            == node.pre_fold_quality * node.report_fold_multiplier
        )


def test_report_debug_self_term_effective_mapping():
    # report_self_term_effective truthfully names which arm scored each reported row,
    # and pre_fold_quality carries that arm's actual numeric base.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    assert active_color(root) == "white"  # user turn, prepared child → drop_user fires
    assert active_color(opp) == "black"  # opponent turn → keep
    assert active_color(covered) == "white"  # user leaf → keep_fallback under drop_user

    # Default keep: every reported row reports "keep".
    keep = _debug_calc(graph, overlay, roots, RootCalcConfig())
    for fen in (root, opp, covered):
        keep._direct_metrics(fen)
        assert _debug_node(keep, fen).report_self_term_effective == "keep"

    # drop_user: qualifying user-turn row → "drop_user"; opponent row → "keep";
    # user-turn fallback (leaf, empty prepared set) → "keep_fallback".
    drop = _debug_calc(
        graph, overlay, roots, RootCalcConfig(report_self_term="drop_user")
    )
    for fen in (root, opp, covered):
        drop._direct_metrics(fen)
    assert _debug_node(drop, root).report_self_term_effective == "drop_user"
    assert _debug_node(drop, opp).report_self_term_effective == "keep"
    assert _debug_node(drop, covered).report_self_term_effective == "keep_fallback"

    # pre_fold_quality carries the arm's ACTUAL base: the child-only ratio for the
    # drop_user row (differs from keep), the ordinary ratio for opponent + fallback.
    assert _debug_node(drop, root).pre_fold_quality != pytest.approx(
        _debug_node(keep, root).pre_fold_quality
    )
    assert _debug_node(drop, opp).pre_fold_quality == pytest.approx(
        _debug_node(keep, opp).pre_fold_quality
    )
    assert _debug_node(drop, covered).pre_fold_quality == pytest.approx(
        _debug_node(keep, covered).pre_fold_quality
    )


def test_report_debug_multiplier_scope_and_dormant():
    # report_fold_multiplier is coverage**p for an active in-scope row and EXACTLY
    # 1.0 for an out-of-scope row or a dormant (p==0) fold; reported_score tracks it.
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    p = 2.0

    # user-scope active fold: root (user turn) is in scope; opp (opponent) is not.
    active = _debug_calc(
        graph,
        overlay,
        roots,
        _sm_v2_6_config(report_fold_p=p, report_fold_scope="user"),
    )
    _, _, root_cov_pct, _ = active._direct_metrics(root)
    active._direct_metrics(opp)
    root_node = _debug_node(active, root)
    opp_node = _debug_node(active, opp)
    frac = root_cov_pct / 100.0
    assert 0.0 < frac < 1.0  # a real fractional coverage the fold can bite
    assert root_node.report_fold_multiplier == pytest.approx(frac**p)
    assert root_node.reported_score == pytest.approx(
        root_node.pre_fold_quality * frac**p
    )
    # opp is OUT of scope → identity multiplier, reported_score == pre_fold_quality.
    assert opp_node.report_fold_multiplier == 1.0
    assert opp_node.reported_score == opp_node.pre_fold_quality

    # Dormant fold (p==0): multiplier is exactly 1.0 for every reported row and
    # reported_score equals the plain pre-fold quality.
    dormant = _debug_calc(graph, overlay, roots, _sm_v2_3_config())
    for fen in (root, opp, covered):
        dormant._direct_metrics(fen)
        node = _debug_node(dormant, fen)
        assert node.report_fold_multiplier == 1.0
        assert node.reported_score == node.pre_fold_quality


def test_report_debug_non_debug_run_records_nothing():
    # Debug is pure observation: with it off, _direct_metrics scores identically but
    # creates no NodeDebug and attempts no back-fill (the shared-object write is
    # guarded by self.debug, so a non-debug run never touches debug_nodes).
    graph, overlay, roots, root, opp, covered = _fold_fixture()
    config = RootCalcConfig(
        report_fold_p=1.5, report_fold_scope="all", report_self_term="drop_user"
    )
    quiet = _fold_calc(graph, overlay, roots, config)  # debug defaults to False
    assert quiet.debug is False
    for fen in (root, opp, covered):
        quiet._direct_metrics(fen)  # must not raise despite no debug node
    assert quiet.debug_nodes == {}

    # Same scores whether or not debug is on.
    loud = _debug_calc(graph, overlay, roots, config)
    for fen in (root, opp, covered):
        assert quiet._direct_metrics(fen) == loud._direct_metrics(fen)


def _shared_object_fixture():
    """Two named roots R and C where C is a scored descendant of R, plus L: an
    opponent-reply leaf with no evidence that ``_calc`` visits but nothing reports.

    ``R`` (white, user) --e2e4--> ``O`` (black, opponent) with two book replies:
    ``O`` --e7e5--> ``C`` (white, user leaf, evidence-bearing, a NAMED root) and
    ``O`` --c7c5--> ``L`` (white, user leaf, NO evidence, NOT a root). Evidence sits
    at ``R`` and ``C``. ``O`` has mastery below (via ``C``) so it is a scored
    intermediary reported through the position funnel; ``L`` has none, so it is only
    ever visited as a descendant and never reported. Named roots: ``R`` and ``C``.
    Returns ``(graph, overlay, roots, R, O, C, L)``.
    """
    root_fen, opponent_fen = _positions(["e2e4"])
    child_fen = _positions(["e2e4", "e7e5"])[2]
    leaf_fen = _positions(["e2e4", "c7c5"])[2]
    graph = _graph([["e2e4", "e7e5"], ["e2e4", "c7c5"]])
    roots = _roots(_root(root_fen, "Root"), _root(child_fen, "Child"))
    overlay = EvidenceOverlay(1, "white")
    _prepared(overlay, root_fen, opponent_fen, "e2e4")
    overlay.nodes[root_fen] = _quality(root_fen, 2.0, count=2, at=FOLD_NOW)
    overlay.nodes[child_fen] = _quality(child_fen, 4.0, count=4, at=FOLD_NOW)
    return graph, overlay, roots, root_fen, opponent_fen, child_fen, leaf_fen


def test_report_debug_shared_object_across_roots_and_never_reported_stays_null():
    # Run-scoped shared-object contract over a multi-root compute_all_scores run:
    # the descendant C, reported as its own row, is non-null in BOTH the root's
    # earlier snapshot and its own — the SAME mutable NodeDebug object, not a copy —
    # while L, visited only as a descendant and never reported, stays fully null.
    (
        graph,
        overlay,
        roots,
        root_fen,
        _opponent_fen,
        child_fen,
        leaf_fen,
    ) = _shared_object_fixture()
    scores, _, _ = compute_all_scores(
        "white", graph, overlay, roots, RootCalcConfig(), now=FOLD_NOW, debug=True
    )
    assert set(scores) == {root_fen, child_fen}

    r_score, c_score = scores[root_fen], scores[child_fen]
    c_in_r = next(n for n in r_score.debug_nodes if n.fen == child_fen)
    c_in_c = next(n for n in c_score.debug_nodes if n.fen == child_fen)
    # One shared mutable object seen through two RootScore snapshots.
    assert c_in_r is c_in_c
    # C was reported, so its report-stage fields are non-null in BOTH views. A later
    # report is visible through the earlier snapshot precisely because it is shared.
    assert c_in_r.reported_score is not None
    assert c_in_r.pre_fold_quality is not None
    assert c_in_r.report_fold_multiplier == 1.0  # dormant fold
    assert c_in_r.report_self_term_effective == "keep"  # default config
    # The reported row's score matches its own snapshot's reported_score.
    assert c_score.opening_score == pytest.approx(c_in_r.reported_score)

    # L is visited during R's walk (opponent O's uncovered reply) but has no evidence
    # below, so neither a named-root row nor the position funnel ever reports it: all
    # four report-stage fields stay null even though its structural fields are filled.
    l_node = next(n for n in r_score.debug_nodes if n.fen == leaf_fen)
    assert l_node.pre_fold_quality is None
    assert l_node.reported_score is None
    assert l_node.report_fold_multiplier is None
    assert l_node.report_self_term_effective is None


# ---------------------------------------------------------------------------
# Synthetic User-14 scenario (g-p4ih.1.2) shared fixture + topology self-check
# ---------------------------------------------------------------------------

import scripts.calibrate_opening_scores_v2 as cal  # noqa: E402


@pytest.fixture
def user14_scenario():
    """The frozen synthetic User-14 scenario shared across beads (g-p4ih.1.2)."""
    return cal._user14_scenario()


def test_user14_topology_self_check(user14_scenario):
    """Pin the two-level topology so a graph/overlay/evidence edit that breaks the
    reproduction fails loudly. Scored under CURRENT_SM_V2_3_CELL (gate on, p=0 -> no
    fold, so pre_fold_quality == opening_score at the root) at SYNTHETIC_AS_OF."""
    graph, black_overlay, _white, roots, root_fen, child_fen = user14_scenario
    config = cal.CURRENT_SM_V2_3_CELL.config

    black_root = compute_root_score(
        root_fen, "black", graph, black_overlay, roots, config,
        now=cal.SYNTHETIC_AS_OF, debug=True,
    )
    caro_child = compute_root_score(
        child_fen, "black", graph, black_overlay, roots, config,
        now=cal.SYNTHETIC_AS_OF, debug=True,
    )
    pre_fold = cal.pre_fold_quality_for(black_root, root_fen)

    # Absolute quality tolerances remain pinned. Coverage is independently derived
    # from the visit-breadth topology instead of re-pinning the scorer's output.
    assert 53.0 <= pre_fold <= 55.0
    assert 33.0 <= caro_child.opening_score <= 35.0
    decay = config.coverage_depth_decay
    deep_earned = 1.0 + decay / 6.0
    deep_available = 1.0 + decay
    mid_earned = 1.0 + decay * deep_earned
    mid_available = 1.0 + decay * deep_available
    child_earned = 1.0 + decay * 0.5 * mid_earned
    child_available = 1.0 + decay * 0.5 * (mid_available + 1.0)
    expected_coverage = child_earned / child_available
    assert black_root.coverage / 100.0 == pytest.approx(expected_coverage)
    assert 0.0 < expected_coverage < 1.0
    # p=0 -> no fold, so pre_fold_quality == opening_score at the root.
    assert pre_fold == pytest.approx(black_root.opening_score)


def test_user14_clock_invariant(user14_scenario):
    """The scenario carries no last-touch timestamps, so its score/coverage are
    clock-invariant: scoring at two different as_of returns identical numbers."""
    graph, black_overlay, _white, roots, root_fen, _child = user14_scenario
    config = cal.CURRENT_SM_V2_3_CELL.config
    at_synth = compute_root_score(
        root_fen, "black", graph, black_overlay, roots, config,
        now=cal.SYNTHETIC_AS_OF, debug=True,
    )
    other = datetime(2030, 6, 1, tzinfo=timezone.utc)
    at_other = compute_root_score(
        root_fen, "black", graph, black_overlay, roots, config, now=other, debug=True,
    )
    assert at_other.opening_score == pytest.approx(at_synth.opening_score)
    assert at_other.coverage == pytest.approx(at_synth.coverage)


def test_checked_in_user14_fixture_matches_sm_v2_8_and_behavior():
    fixture_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "openings"
        / "__fixtures__"
        / "user14_synthetic.json"
    )
    checked_in = json.loads(fixture_path.read_text(encoding="utf-8"))
    regenerated = cal.build_user14_fixture(
        cal.SM_V2_8_DEFAULT_CELL,
        cal.SCORE_MODEL_VERSION,
        as_of=cal.SYNTHETIC_AS_OF,
    )

    for key, expected in regenerated.items():
        if isinstance(expected, float):
            assert checked_in[key] == pytest.approx(expected, abs=1e-12)
        else:
            assert checked_in[key] == expected

    sm_v2_6 = cal.build_user14_fixture(
        cal.SM_V2_6_DEFAULT_CELL, "sm-v2-6", as_of=cal.SYNTHETIC_AS_OF
    )
    assert checked_in["model_version"] == "sm-v2-8"
    assert checked_in["config_fingerprint"] == root_calc_config_fingerprint()
    # Displayed Coverage does not move at the flip.
    assert checked_in["root_coverage_fraction"] == sm_v2_6["root_coverage_fraction"]
    # The accepted exception to parent <= best child (g-user-parent-gap): 1.e4 scores
    # above the Caro, and further above than sm-v2-6 did.
    def gap(fixture):
        return fixture["black_root_score"] - fixture["caro_child_score"]

    assert gap(sm_v2_6) == pytest.approx(12.48, abs=0.01)
    assert gap(checked_in) == pytest.approx(21.63, abs=0.01)


# ---------------------------------------------------------------------------
# Per-node score normalisation (g-branch-ratio-norm).
#
# The score channel's historical normalisation is a RATIO OF SUMS taken once at the
# root, so an opponent reply's influence is proportional to its perfect-score MASS and
# deepening a branch makes it vote louder. branch_norm="ratio" divides each user
# non-leaf by its own perfect value, making every node's score channel a ratio whose
# perfect pass is exactly 1.0 and a reply's influence its weight alone.
#
# "ratio" is served from sm-v2-7 on; "sums" stays as the sm-v2-6 comparator. The fixtures below are the ported probes from
# scripts/sign_test_opening_score.py, so the bands asserted here are the ones that
# script measures rather than literals with no instrument behind them.
# ---------------------------------------------------------------------------

_BRANCH_SHARE_GRID = (None, 1.4 / 2.4, 2.0 / 3.0, 3.0 / 4.0, 4.0 / 5.0)
_INHERITED_SHARE = RootCalcConfig.gamma / (1.0 + RootCalcConfig.gamma)


def _ratio_probe_config(**overrides) -> RootCalcConfig:
    """The sign-test script's axes: served sm-v2-6 with the report fold held OFF."""
    values = dict(
        _SM_V2_6_AXES,
        lcb_z=1.0,
        coverage_fold="gate",
        coverage_live_threshold=1,
        report_fold_p=0.0,
        report_fold_scope="user",
    )
    values.update(overrides)
    return RootCalcConfig(**values)


def _branch_norm_fixture():
    """A graph with user NON-LEAVES at several depths and unequal per-reply mass.

    Two branches off 1.e4 (a deep mature line and a 1...e5 line), and at the 1.e4 e5
    user node TWO prepared children -- the shape a path-only fixture cannot produce
    and the only one that exercises the live_attempts + rho user weight mix.
    """
    graph = sign_test._build_graph(
        sign_test.MATURE_SANS, sign_test.MIX_BASE_SANS, sign_test.MIX_NEW_SANS
    )
    overlay = sign_test._build_overlay(
        [
            (sign_test.MATURE_SANS, sign_test.MATURE_SESSIONS, "mature"),
            (sign_test.MIX_BASE_SANS, sign_test.MATURE_SESSIONS, "base"),
            (sign_test.MIX_NEW_SANS[:9], 4, "new"),
        ]
    )
    base_fens, _ = sign_test._path(sign_test.MIX_BASE_SANS)
    rows = [base_fens[0], base_fens[1], base_fens[2]]
    return graph, overlay, sign_test._roots_for(rows), rows


def _branch_norm_calculator(config: RootCalcConfig) -> _SharedCalculator:
    graph, overlay, roots, rows = _branch_norm_fixture()
    calc = _SharedCalculator(
        "white", graph, overlay, roots, config, sign_test.NOW
    )
    for row in rows:
        calc._calc(_normalized(row), False)
        calc._calc(_normalized(row), True)
    return calc


# --- 1. served values, and the comparators they leave byte-stable ------------


def test_ratio_is_served_and_leaves_the_comparator_fingerprints_alone():
    config = RootCalcConfig()
    assert config.branch_norm == "ratio"
    assert config.branch_share is None
    assert BRANCH_NORM_MODES == frozenset({"sums", "ratio"})
    assert root_calc_config_fingerprint(config) == GOLDEN
    assert root_calc_config_fingerprint(_sm_v2_3_config()) == SM_V2_3_GOLDEN
    assert (
        root_calc_config_fingerprint(
            _sm_v2_3_config(lcb_z=0.0, coverage_fold="off")
        )
        == BASELINE_GOLDEN
    )
    assert root_calc_config_fingerprint(_sm_v2_6_config()) == SM_V2_6_GOLDEN
    # The axis moves the fingerprint on its own.
    assert (
        root_calc_config_fingerprint(_sm_v2_6_config(branch_norm="ratio"))
        != SM_V2_6_GOLDEN
    )


# --- 2. validation ---------------------------------------------------------


def test_config_rejects_unknown_branch_norm():
    with pytest.raises(ValueError):
        RootCalcConfig(branch_norm="per_node")


@pytest.mark.parametrize("bad_share", [-0.1, 1.5, float("nan"), float("inf")])
def test_config_rejects_out_of_domain_branch_share(bad_share):
    with pytest.raises(ValueError):
        RootCalcConfig(branch_norm="ratio", branch_share=bad_share)


@pytest.mark.parametrize("bad_share", [True, False, "0.5", 1j, [0.5]])
def test_config_rejects_non_real_branch_share(bad_share):
    with pytest.raises(TypeError):
        RootCalcConfig(branch_norm="ratio", branch_share=bad_share)


def test_config_rejects_branch_share_under_sums():
    # lambda is INERT under "sums": the sums arm reads gamma and never the share. A
    # silently-dropped value is the worse failure here, because the value would look
    # swept while changing nothing.
    with pytest.raises(ValueError, match="branch_share is inert"):
        _sm_v2_6_config(branch_share=0.5)
    # The omitted spelling is of course fine.
    assert _sm_v2_6_config(branch_share=None).branch_share is None
    # The served frontier axes need "ratio", so "sums" on its own is refused too.
    with pytest.raises(ValueError, match="only supported with branch_norm='ratio'"):
        RootCalcConfig(branch_norm="sums")


# --- 3. lambda identity and its canonical form ------------------------------


def test_branch_lambda_defaults_to_the_gamma_derived_share():
    assert RootCalcConfig().branch_lambda == pytest.approx(_INHERITED_SHARE)
    assert RootCalcConfig(branch_norm="ratio").branch_lambda == pytest.approx(
        _INHERITED_SHARE
    )
    assert RootCalcConfig(branch_norm="ratio", branch_share=0.75).branch_lambda == 0.75


def test_explicit_inherited_share_canonicalizes_to_none_and_shares_a_fingerprint():
    # An explicit lambda equal to gamma/(1+gamma) is behaviourally identical to
    # omitting it, so the two spellings must collapse to ONE fingerprint rather than
    # merely score alike -- the property report_fold_scope already holds at p == 0.
    explicit = RootCalcConfig(branch_norm="ratio", branch_share=_INHERITED_SHARE)
    omitted = RootCalcConfig(branch_norm="ratio")
    assert explicit.branch_share is None
    assert root_calc_config_fingerprint(explicit) == root_calc_config_fingerprint(
        omitted
    )
    # A share that is NOT the inherited one keeps its own fingerprint.
    assert root_calc_config_fingerprint(
        RootCalcConfig(branch_norm="ratio", branch_share=0.75)
    ) != root_calc_config_fingerprint(omitted)


# --- 4. ratio bounds -------------------------------------------------------


@pytest.mark.parametrize("share", _BRANCH_SHARE_GRID)
def test_ratio_perfect_channel_is_exactly_one_and_scores_are_bounded(share):
    calc = _branch_norm_calculator(
        _ratio_probe_config(branch_norm="ratio", branch_share=share)
    )
    natural = [v for (_, perfect), v in calc._metrics.items() if not perfect]
    idealized = [v for (_, perfect), v in calc._metrics.items() if perfect]
    assert natural and idealized
    for score, *_ in idealized:
        # 1.0 by induction: leaf -> 1.0; user -> (1-lam) + lam; opponent -> sum of
        # weights. That identity is what makes the score channel a ratio at every node.
        # The tolerance is for the last step only: the child weights are normalised
        # floats, so their sum is 1.0 in exact arithmetic but need not be bit-exact.
        # (On this fixture every idealized node measures exactly 1.0; the grid of shares
        # below is swept precisely because that is not something to rely on.)
        assert score == pytest.approx(1.0, abs=1e-12)
    for score, *_ in natural:
        assert 0.0 <= score <= 1.0


# --- 5. channel parity + the gamma/depth coupling regression ---------------


def test_confidence_coverage_and_depth_are_identical_between_norms():
    sums = _branch_norm_calculator(_ratio_probe_config())
    ratio = _branch_norm_calculator(_ratio_probe_config(branch_norm="ratio"))
    assert set(sums._metrics) == set(ratio._metrics)
    for key, (_, conf, cov, depth) in sums._metrics.items():
        _, r_conf, r_cov, r_depth = ratio._metrics[key]
        assert r_conf == conf
        assert r_cov == cov
        assert r_depth == depth


def test_weighted_depth_is_invariant_across_the_whole_lambda_sweep():
    # The regression test for the gamma/depth coupling: weighted_depth is a served API
    # field driven by gamma ALONE, so branch_share must never reach it. Sweeping gamma
    # to move depth sensitivity would compare cells that disagree about a reported
    # depth number; that is why the score channel got its own parameter.
    baseline = _branch_norm_calculator(_ratio_probe_config())._metrics
    for share in _BRANCH_SHARE_GRID:
        swept = _branch_norm_calculator(
            _ratio_probe_config(branch_norm="ratio", branch_share=share)
        )._metrics
        for key, (_, _, _, depth) in baseline.items():
            assert swept[key][3] == depth, (key, share)


# --- 6. equal reply importance ---------------------------------------------


def _mass_row_and_branch_mass(depth: int, config: RootCalcConfig) -> tuple[float, float]:
    fresh = sign_test.FRESH_SANS[: 2 * depth]
    graph = sign_test._build_graph(sign_test.MATURE_SANS, fresh)
    mature_fens, _ = sign_test._path(sign_test.MATURE_SANS)
    fresh_fens, _ = sign_test._path(fresh)
    root, head = mature_fens[1], fresh_fens[2]
    roots = sign_test._roots_for([root, head])
    overlay = sign_test._overlay(
        sign_test.MATURE_SANS, fresh, sign_test.FRESH_SESSIONS
    )
    rows = sign_test._prefold_rows(graph, overlay, roots, [root], config)
    mass = sign_test._perfect_mass(graph, overlay, roots, head, config)
    return rows[root], mass


def test_reply_influence_is_its_weight_not_its_perfect_mass():
    """Only the fresh branch's DEPTH varies; play quality is held fixed throughout.

    Under "sums" the root FALLS as the branch deepens, because the branch's perfect
    mass -- and so its effective vote -- grows while its own ratio stays below its
    sibling's. Under "ratio" the mass is flat at 1.0 and the row is monotone.
    """
    sums = _ratio_probe_config()
    ratio = _ratio_probe_config(branch_norm="ratio")
    sums_rows = {d: _mass_row_and_branch_mass(d, sums) for d in range(1, 9)}
    ratio_rows = {d: _mass_row_and_branch_mass(d, ratio) for d in range(1, 9)}

    # The defect, asserted directly rather than xfailed: deepening a branch nobody
    # played worse costs the root real points under "sums".
    assert sums_rows[8][0] < sums_rows[3][0] - 5.0
    assert sums_rows[8][1] > sums_rows[3][1] > 1.0

    # Depth 1 is EXCLUDED from the monotonicity claim: it is the readiness gate
    # zeroing an unvisited branch, not a depth effect.
    for depth in range(3, 9):
        assert ratio_rows[depth][0] >= ratio_rows[depth - 1][0] - 1e-9, depth
    for depth in range(1, 9):
        assert ratio_rows[depth][1] == pytest.approx(1.0, abs=1e-12)


# --- 7. C1 fail-then-strong admission, swept on every axis ------------------


_RATIO_AXES = sign_test.Axes(branch_norm="ratio")
_FLIP_CONTINUATIONS = (0, sign_test.CONTINUATION_SESSIONS)
_FLIP_MAX_DEPTH = 5


def _flip_grid(axes=_RATIO_AXES):
    """``_build_flip_grid``, built once per set of axes. The points are shared between
    tests: read them, never change them."""
    return _build_flip_grid(axes)


@cache
def _build_flip_grid(axes):
    """Every (continuation, fail quality, sibling arm, replies, depth) point, with the
    SHAPE of the sweep pinned to the full cross-product.

    ``_flip_points`` drops any point whose overlay fails coverage validation --
    ``except OpeningCoverageValidationError: continue`` -- silently, and one point at a
    time. Every claim the tests below make is universally quantified over whatever comes
    back, so a sweep that quietly shrank to a handful of easy points would still pass
    them all. The expected set is therefore rebuilt here from the script's own
    constants, not written down as a count: adding a sibling line or a fail quality
    widens it automatically, while a point going missing fails loudly and names itself.
    """
    expected = {
        (continuation, fail_quality, arm, extra + 1, depth)
        for continuation in _FLIP_CONTINUATIONS
        for fail_quality in sign_test.FAIL_QUALITIES
        for extra in range(0, len(sign_test.SIBLING_SANS) + 1)
        # At replies == 1 there are no siblings, so the drilling axis is vacuous and
        # _flip_points labels the single point "none" rather than splitting it in two.
        for arm in (("none",) if extra == 0 else ("drilled 40x", "undrilled"))
        for depth in range(2, _FLIP_MAX_DEPTH + 1)
    }
    points = []
    for continuation in _FLIP_CONTINUATIONS:
        for fail_quality in sign_test.FAIL_QUALITIES:
            for point in sign_test._flip_points(
                fail_quality, continuation, _FLIP_MAX_DEPTH, axes=axes
            ):
                # Carry the two sweep coordinates _flip_points does not record, so the
                # identity below is the whole grid point and a failure names it.
                points.append(
                    dict(point, continuation=continuation, fail_quality=fail_quality)
                )
    got = {
        (p["continuation"], p["fail_quality"], p["arm"], p["replies"], p["depth"])
        for p in points
    }
    assert got == expected, sorted(expected - got)
    # No duplicates either: the identity is unique per point, so equal sets plus equal
    # lengths means the sweep is exactly the cross-product.
    assert len(points) == len(expected)
    return points


def test_flip_ancestor_rows_improve_and_are_bounded_under_ratio():
    points = list(_flip_grid())
    assert points
    worst = 0.0
    for point in points:
        for idx in (0, 1):  # the two ANCESTOR rows, never the flipping head row
            sums_delta, ratio_delta = point["sums"][idx], point["sel"][idx]
            assert ratio_delta >= sums_delta - 1e-9, point
            assert ratio_delta >= min(0.0, sums_delta) / 2.0 - 1e-9, point
            worst = min(worst, ratio_delta)
    # A BOUND, not a sign contract: the worst measured ancestor delta is -1.417, and
    # it is reachable only with undrilled siblings -- with drilled siblings every
    # ancestor delta is positive at all three fail qualities.
    assert worst >= -2.0
    assert worst < 0.0, "the undrilled-sibling axis must actually be exercised"


def test_flip_head_row_equality_is_exactly_the_perfect_mass_one_case():
    """The flipping row is not a uniform story, and ratio >= sums is the real claim.

    Where the admitted subtree's perfect mass is 1 -- nothing below the head is a user
    non-leaf -- sums' denominator is already (1 + gamma) and the two normalisations
    coincide ALGEBRAICALLY. The case is selected from the reported perfect mass, never
    from a depth literal: with the continuation unprepared, mass is 1 at EVERY depth.
    """
    points = list(_flip_grid())
    equal = [p for p in points if p["sel"][2] == pytest.approx(p["sums"][2], abs=1e-9)]
    unequal = [p for p in points if p not in equal]
    assert equal and unequal
    for point in points:
        assert point["sel"][2] >= point["sums"][2] - 1e-9, point
    for point in equal:
        assert point["mass"] == pytest.approx(1.0, abs=1e-9), point
    for point in unequal:
        assert point["mass"] > 1.0, point


# --- 8. the property the normalisation buys --------------------------------


def test_raising_quality_never_lowers_a_row_with_children_and_mix_held_fixed():
    """With the ADMITTED-CHILD SET *and the weight mix* held fixed, every node's ratio
    is a multilinear form in the node masteries with non-negative coefficients, so
    raising any mastery can never lower any row. Today's scorer has no such property,
    because its denominator moves too.

    Both clauses are load-bearing: the violation surface does not vanish, it collapses
    to the two structural moves this fixture deliberately does NOT make -- a weight
    shift and a child admission.
    """
    graph, base_overlay, roots, rows = _branch_norm_fixture()
    config = _ratio_probe_config(branch_norm="ratio")
    before = sign_test._prefold_rows(graph, base_overlay, roots, rows, config)
    improvable = sorted(
        fen
        for fen, node in base_overlay.nodes.items()
        if node.quality_count > 0
    )
    assert improvable
    for fen in improvable:
        overlay = copy.deepcopy(base_overlay)
        node = overlay.nodes[fen]
        # Raise QUALITY only. Attempt counts drive both the weight mix and the
        # admitted-child set, so touching them would change the shape, not the play.
        node.quality_sum = float(node.quality_count)
        after = sign_test._prefold_rows(graph, overlay, roots, rows, config)
        for row in rows:
            assert after[row] >= before[row] - 1e-9, (fen, row)


# --- 9. drop_user under ratio ----------------------------------------------


def test_drop_user_under_ratio_is_the_weighted_mean_of_child_ratios():
    # The drop_user arm needs no code change: child_perfect_sum degenerates to the
    # weight sum (~1), so the child ratio becomes 100 * sum(w * child_ratio).
    config = _ratio_probe_config(branch_norm="ratio", report_self_term="drop_user")
    graph, overlay, roots, rows = _branch_norm_fixture()
    calc = _SharedCalculator("white", graph, overlay, roots, config, sign_test.NOW)
    mix_node = _normalized(rows[2])
    weights = calc._get_weights(mix_node)
    assert len(weights) >= 2, "the mix node must have two prepared children"
    node_score, *_ = calc._calc(mix_node, False)
    node_perfect, *_ = calc._calc(mix_node, True)
    quality, effective = calc._prefold_quality(mix_node, node_score, node_perfect)
    assert effective == "drop_user"
    expected = 100.0 * sum(
        weight * calc._calc(child, False)[0] for child, weight in weights.items()
    )
    assert quality == pytest.approx(expected)
    assert sum(
        weight * calc._calc(child, True)[0] for child, weight in weights.items()
    ) == pytest.approx(1.0)


# --- 10. the frontier-expansion drag, pinned as a KNOWN LIMIT ---------------
#
# This is the drag under frontier_credit="charge". What each alternative
# trades for it is pinned at the end of this file (g-frontier-limits).


def test_frontier_expansion_drag_is_a_known_cumulative_limit_not_one_step():
    """A well-drilled user node admits a second child whose subtree is UNPREPARED.

    Under "ratio" that admission charges the node -- the leaf-credit yardstick
    lengthens while the perfect pass stays pinned at 1.0 -- and the charge is NOT a
    one-step event: the live_attempts + rho mix keeps growing the new move's weight as
    the user drills it correctly, so the row declines at EVERY step. A test pinning
    only the admission step would let that drift through.

    This is a KNOWN LIMIT, not a contract. g-ratio-frontier-drag kept it: the served
    "unprepared_charged" at 0.0 has the same drag, an accepted exception that is pinned at
    the end of this file with the served ramp on. The band below is what
    `sign_test_opening_score.py phase` measures, not a guess.
    """
    shape = sign_test.MIX_SHAPES["new move only"]
    ratio = sign_test._mix_series(
        shape, _ratio_probe_config(branch_norm="ratio"), 16
    )
    sums = sign_test._mix_series(shape, _ratio_probe_config(), 16)
    assert ratio is not None and sums is not None
    base_fens, _ = sign_test._path(sign_test.MIX_BASE_SANS)
    mix_node = base_fens[2]
    ratio_row, sums_row = ratio[mix_node], sums[mix_node]

    # Every one of the fifteen post-admission drills LOWERS the row.
    steps = [ratio_row[n] - ratio_row[n - 1] for n in range(2, 17)]
    assert all(step < 0 for step in steps)
    cumulative = ratio_row[16] - ratio_row[1]
    assert -6.0 <= cumulative <= -2.5, cumulative
    # Same magnitude as the mass defect this bead fixes, and worse than "sums".
    assert cumulative < sums_row[16] - sums_row[1]

    # The readiness gate cannot bound it. coverage_fold="off" is the CEILING of any
    # C3 design -- a real ramp LOWERS branch_cov for thin branches and moves the wrong
    # way -- and it still leaves most of the decline in place.
    ungated = sign_test._mix_series(
        shape, _ratio_probe_config(branch_norm="ratio", coverage_fold="off"), 16
    )
    assert ungated is not None
    ungated_cumulative = ungated[mix_node][16] - ungated[mix_node][1]
    assert ungated_cumulative < 0.0
    assert ungated_cumulative < cumulative / 2.0

    # The negative control: a new move whose BOOK ENDS is an opponent leaf credited at
    # 1.0, so it measures the opposite. A fixture that accidentally stops the book
    # reads as reassurance instead of a drag.
    ends = sign_test._mix_series(
        sign_test.MIX_SHAPES["new move, book ends"],
        _ratio_probe_config(branch_norm="ratio"),
        16,
    )
    assert ends is not None
    assert ends[mix_node][16] - ends[mix_node][1] > 0.0


# --- 10b. the instruments that can see a leaf-credit candidate ---------------


def _mix_calculator(
    shape, drills: int, config: RootCalcConfig | None = None
) -> tuple[_SharedCalculator, str, str]:
    """A calculator over one mix shape, with its mix node and the newly drilled child."""
    fens, _ = sign_test._path(sign_test.MIX_NEW_SANS)
    mix_node, new_child = _normalized(fens[2]), _normalized(fens[3])
    calc = _SharedCalculator(
        "white",
        sign_test._mix_graph(shape),
        sign_test._mix_overlay(shape, drills),
        sign_test._roots_for([fens[2]]),
        config or _ratio_probe_config(branch_norm="ratio"),
        sign_test.NOW,
    )
    return calc, mix_node, new_child


def _met_replies(calc: _SharedCalculator, opponent_node: str) -> list[bool]:
    return sorted(
        calc._subtree_passes_readiness_gate(reply)
        for reply in calc._get_weights(opponent_node)
    )


def _fail_first_admission_step(shape) -> float:
    series = sign_test._mix_series(shape, _ratio_probe_config(branch_norm="ratio"), 1)
    assert series is not None
    row = series[sign_test._path(sign_test.MIX_BASE_SANS)[0][2]]
    return row[1] - row[0]


def test_fail_first_shape_starts_with_evidence_and_no_prepared_child(monkeypatch):
    shape = sign_test.MIX_SHAPES["fail-first"]
    calc, mix_node, new_child = _mix_calculator(shape, 0)
    node = calc._overlay_nodes[mix_node]
    assert (node.live_attempts, node.live_passes) == (1, 0)
    assert node.quality_count == 1
    # The book continues, so this is an UNPREPARED user node and not a leaf.
    assert calc._score_children(mix_node)
    assert calc._get_weights(mix_node) == {}

    # One correcting attempt admits the child, and under "ratio" that LOWERS the row.
    calc, mix_node, new_child = _mix_calculator(shape, 1)
    assert set(calc._get_weights(mix_node)) == {new_child}
    assert _fail_first_admission_step(shape) < 0.0

    # The controls. A book that ends at the new move credits it in full, and a
    # blunder-sized fail buries the charge under the node's own recovery.
    assert _fail_first_admission_step(replace(shape, book_plies=3)) > 0.0
    monkeypatch.setattr(sign_test, "MIX_FAIL_QUALITY", 0.2)
    assert _fail_first_admission_step(shape) > 0.0

    # Without the flag the established sibling is already prepared.
    calc, mix_node, _ = _mix_calculator(sign_test.MIX_SHAPES["new move only"], 0)
    assert len(calc._get_weights(mix_node)) == 1


def test_mix_shapes_meet_the_replies_they_claim_to():
    shapes = sign_test.MIX_SHAPES
    calc, mix_node, new_child = _mix_calculator(shapes["multi-reply"], 4)
    assert len(calc._get_weights(mix_node)) == 2
    assert _met_replies(calc, new_child) == [False, False, True]

    # Drill 8 still stops at the new move; drill 9 is the first to meet a reply, and
    # the eight before it are not rewritten.
    stop = shapes["stop-then-meet"]
    calc, _, new_child = _mix_calculator(stop, 8)
    assert _met_replies(calc, new_child) == [False, False, False]
    calc, mix_node, new_child = _mix_calculator(stop, 9)
    assert _met_replies(calc, new_child) == [False, False, True]
    assert calc._overlay_edges[(mix_node, new_child)].live_attempts == 9
    assert [
        calc._overlay_nodes[reply].live_attempts
        for reply in calc._get_weights(new_child)
        if reply in calc._overlay_nodes
    ] == [1]

    # The negative control: a book that ends at the new move has no reply to meet, and
    # the scorer credits it in full.
    calc, _, new_child = _mix_calculator(shapes["new move, book ends"], 4)
    assert not calc._score_children(new_child)
    assert calc._calc(new_child, False)[0] == 1.0


def _breadth_topology(mature_sibling: bool) -> tuple[int, list[bool]]:
    """How many children the mix node has prepared once every reply is drilled, and
    whether the book continues past each drilled answer."""
    row = sign_test._path(sign_test.MIX_BASE_SANS)[0][2]
    calc = _SharedCalculator(
        "white",
        sign_test._breadth_graph(),
        sign_test._breadth_overlay(mature_sibling, (1,) * len(sign_test.BREADTH_LINES)),
        sign_test._roots_for([row]),
        _ratio_probe_config(branch_norm="ratio"),
        sign_test.NOW,
    )
    answers = [
        _normalized(sign_test._path(list(line))[0][sign_test.MEETS_REPLY_PLIES])
        for line in sign_test.BREADTH_LINES
    ]
    return (
        len(calc._get_weights(_normalized(row))),
        [bool(calc._score_children(answer)) for answer in answers],
    )


def test_breadth_shapes_differ_in_prepared_children_and_books_outlast_the_drills(
    monkeypatch,
):
    """An answer that ends its book is an opponent LEAF credited at 1.0, so covering a
    new reply would look better than it is."""
    shapes = sign_test.BREADTH_SHAPES
    continues = [True] * len(sign_test.BREADTH_LINES)
    assert {name: _breadth_topology(mature) for name, mature in shapes.items()} == {
        "lone child": (1, continues),
        "mature sibling": (2, continues),
    }

    # The negative control: cut each book at the user's answer, and the margin inflates.
    config = _ratio_probe_config(branch_norm="ratio")
    honest = sign_test._breadth_points(config)
    monkeypatch.setattr(
        sign_test,
        "BREADTH_LINES",
        tuple(line[: sign_test.MEETS_REPLY_PLIES] for line in sign_test.BREADTH_LINES),
    )
    assert not any(_breadth_topology(True)[1])
    for point, cut in zip(honest, sign_test._breadth_points(config), strict=True):
        assert cut["broad"] - cut["narrow"] > point["broad"] - point["narrow"]


def test_breadth_spends_equal_effort_and_ratio_pays_for_the_broader_spend():
    """The two spends must differ ONLY in where the drills went, or the margin measures
    extra evidence instead of breadth."""
    replies = len(sign_test.BREADTH_LINES)
    row = sign_test._path(sign_test.MIX_BASE_SANS)[0][2]
    for mature_sibling in sign_test.BREADTH_SHAPES.values():
        for effort in sign_test.BREADTH_EFFORTS:
            narrow, broad = (
                sign_test._breadth_overlay(mature_sibling, drills).nodes[row]
                for drills in (
                    (effort,) + (0,) * (replies - 1),
                    (effort // replies,) * replies,
                )
            )
            assert narrow.live_attempts == broad.live_attempts
            assert len(narrow.session_ids) == len(broad.session_ids)

    points = sign_test._breadth_points(_ratio_probe_config(branch_norm="ratio"))
    assert {(p["shape"], p["effort"]) for p in points} == {
        (shape, effort)
        for shape in sign_test.BREADTH_SHAPES
        for effort in sign_test.BREADTH_EFFORTS
    }
    assert all(p["broad"] > p["narrow"] for p in points), points


# --- 11. what lambda reads as -----------------------------------------------


def test_lambda_is_the_continuation_share_of_a_user_non_leaf():
    """A child's delta reaches an ancestor multiplied by p_n * w_e * w_j * bc_j * lam.

    The bare lambda holds only for the direct parent of a SINGLE-child user node, which
    is what this three-ply fixture is. The gate is held off so bc_j == 1 and the
    reading is exactly p_n * lam.
    """
    fens = _positions(["e2e4", "e7e5", "g1f3"])
    graph = _graph([["e2e4", "e7e5", "g1f3"]])
    user, opponent, deep_user = fens[0], fens[1], fens[2]
    share = 0.75
    config = _ratio_probe_config(
        branch_norm="ratio", branch_share=share, coverage_fold="off", lcb_z=0.0
    )
    roots = _roots(_root(user))

    def row(deep_quality: float) -> tuple[float, float]:
        overlay = EvidenceOverlay(1, "white")
        overlay.nodes[user] = _quality(user, 0.8, 4, at=sign_test.NOW)
        overlay.nodes[deep_user] = _quality(deep_user, deep_quality, 4, at=sign_test.NOW)
        _prepared(overlay, user, opponent, "e2e4", attempts=4)
        _prepared(overlay, opponent, deep_user, "e7e5", attempts=4)
        calc = _SharedCalculator(
            "white", graph, overlay, roots, config, sign_test.NOW
        )
        return (
            calc._calc(_normalized(user), False)[0],
            calc._calc(_normalized(deep_user), False)[0],
        )

    low_root, low_child = row(0.4 * 4)
    high_root, high_child = row(0.9 * 4)
    p_user = low_root / ((1.0 - share) + share * low_child)
    assert high_root - low_root == pytest.approx(
        p_user * share * (high_child - low_child)
    )


# ---------------------------------------------------------------------------
# Report-fold visit ramp (g-report-fold-ramp).
#
# report_fold_visit_k swaps the fold's binary visit bit for 1 - exp(-n / k) over the n
# distinct sessions that reached a position, read along the user's best-covered route.
# The displayed Coverage channel stays binary on or off. sm-v2-7 serves k=3; the other k
# values here are arbitrary.
# ---------------------------------------------------------------------------


def test_visit_ramp_is_served_and_moves_the_fingerprint():
    assert RootCalcConfig().report_fold_visit_k == 3.0
    assert root_calc_config_fingerprint(RootCalcConfig()) == GOLDEN
    on = {
        root_calc_config_fingerprint(RootCalcConfig(report_fold_visit_k=k))
        for k in (2.0, 5.0, None)
    }
    assert len(on | {GOLDEN}) == 4
    assert root_calc_config_fingerprint(
        RootCalcConfig(report_fold_visit_k=2)
    ) == root_calc_config_fingerprint(RootCalcConfig(report_fold_visit_k=2.0))
    # With the fold off nothing reads the ramp, so it must not split the fingerprint.
    assert root_calc_config_fingerprint(
        _sm_v2_3_config(report_fold_visit_k=2.0)
    ) == SM_V2_3_GOLDEN


@pytest.mark.parametrize("bad_k", [0, -1.0, float("nan"), float("inf"), 10**400])
def test_config_rejects_out_of_domain_visit_k(bad_k):
    with pytest.raises(ValueError):
        RootCalcConfig(report_fold_visit_k=bad_k)


@pytest.mark.parametrize("bad_k", [True, "2", 1j])
def test_config_rejects_non_real_visit_k(bad_k):
    with pytest.raises(TypeError):
        RootCalcConfig(report_fold_visit_k=bad_k)


@pytest.mark.parametrize("branch_norm", ["sums", "ratio"])
def test_visit_ramp_moves_only_the_user_turn_score(branch_norm):
    axes = sign_test.Axes(branch_norm=branch_norm)
    graph = sign_test._build_graph(
        sign_test.MATURE_SANS, sign_test.FRESH_SANS, *sign_test.SIBLING_SANS
    )
    fens, _ = sign_test._path(sign_test.FRESH_SANS)
    roots = sign_test._roots_for(fens[:3])
    overlay = sign_test._build_overlay(
        [(sign_test.FRESH_SANS, 6, "base"), (sign_test.FOLD_DRILL_SANS, 1, "drill")]
    )

    def rows(visit_k):
        calc = _SharedCalculator(
            "white", graph, overlay, roots,
            sign_test._fold_config(visit_k, axes), sign_test.NOW,
        )
        return {fen: calc._direct_metrics(fen) for fen in fens[:3]}

    binary, ramped = rows(None), rows(3.0)
    for fen in fens[:3]:
        # Confidence, displayed Coverage and weighted depth are byte-identical.
        assert ramped[fen][1:] == binary[fen][1:]
        if active_color(fen) == "white":
            assert ramped[fen][0] < binary[fen][0]
        else:
            assert ramped[fen][0] == binary[fen][0]


@pytest.mark.parametrize("branch_norm", ["sums", "ratio"])
def test_repeat_drills_give_diminishing_never_negative_fold_credit(branch_norm):
    runs = sign_test._fold_runs(6, sign_test.Axes(branch_norm=branch_norm))
    points, binary = runs[3.0], runs[None]
    for row, ply in sign_test.FOLD_ROWS.items():
        multipliers = [point[row][2] for point in points]
        if ply == 1:
            assert multipliers == [1.0] * len(points)
            continue
        steps = [after - before for before, after in zip(multipliers, multipliers[1:])]
        assert all(step > 0.0 for step in steps)
        assert all(later < earlier for earlier, later in zip(steps, steps[1:]))
        # The cliff this axis exists for: the first drill's step shrinks.
        assert steps[0] < binary[1][row][2] - binary[0][row][2]


@pytest.mark.parametrize("visit_k", [1.0, 3.0, 8.0])
@pytest.mark.parametrize("drill", list(sign_test.FOLD_DRILLS))
def test_the_ramped_fold_never_costs_a_drill_anything(drill, visit_k):
    """Including a NEW USER MOVE beside a mature one, at both user-turn rows: an equal
    share of the denominator for a move with one session's credit cost up to 25%. Any
    drop left in the score is the pre-fold quality's own, never the fold's."""
    sans = sign_test.FOLD_DRILLS[drill]
    points = sign_test._fold_runs(6, sign_test.Axes(branch_norm="ratio"), sans)[visit_k]
    for row in sign_test.FOLD_ROWS:
        for before, after in zip(points, points[1:]):
            score, quality, fold, _ = before[row]
            later_score, later_quality, later_fold, _ = after[row]
            assert later_fold >= fold - 1e-12
            assert later_score - score >= fold * (later_quality - quality) - 1e-9


@pytest.mark.parametrize("visit_k", [1.0, 3.0, 8.0])
def test_leaving_the_book_adds_no_fold_credit_to_a_chosen_book_move(visit_k):
    points = sign_test._fold_runs(
        6, sign_test.Axes(branch_norm="ratio"), sign_test.FOLD_DRILLS["off-book 2.g4"]
    )[visit_k]
    row = "1.e4 e5 (user)"
    assert [point[row][2] for point in points] == pytest.approx(
        [points[0][row][2]] * len(points)
    )


def test_a_dead_end_book_move_cannot_stand_in_for_a_deep_route():
    """The shipped book does not continue 2.a3, so a few drills leave nothing below it to
    cover. Unpadded, it replaced a 40-session line and doubled the row in ten drills."""
    row = "1.e4 e5 (user)"
    runs = sign_test._fold_runs(
        10,
        sign_test.Axes(branch_norm="ratio"),
        sign_test.FOLD_DRILLS["dead end 2.a3"],
        rows={row: 2},
        shipped_book=True,
    )

    def gains(visit_k):
        scores = [point[row][0] for point in runs[visit_k]]
        steps = [after - before for before, after in zip(scores, scores[1:])]
        return max(steps), scores[-1] / scores[0]

    binary_step, binary_total = gains(None)
    for visit_k in (1.0, 3.0, 8.0):
        step, total = gains(visit_k)
        assert step < binary_step / 2
        assert total < binary_total


def test_off_book_reply_does_not_shrink_a_well_covered_branch():
    """An off-book reply inside the covered half of a row. Averaging its one-ply bucket
    into that deep branch would shrink the branch's mass, and so lower the row."""
    covered = ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6"]
    unmet = ["e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6"]
    graph = sign_test._build_graph(covered, unmet)
    root = sign_test._path(covered)[0][0]

    def fold(off_book_sessions: int) -> float:
        overlay = sign_test._build_overlay(
            [
                (covered, 40, "base"),
                (["e4", "e5", "Nf3", "g5"], off_book_sessions, "off"),
            ]
        )
        return _SharedCalculator(
            "white", graph, overlay, sign_test._roots_for([root]),
            RootCalcConfig(report_fold_visit_k=3.0), sign_test.NOW,
        )._fold_coverage_fraction(root)

    values = [fold(count) for count in (0, 1, 2, 5, 20)]
    assert values == sorted(values)
    assert values[0] < values[1]


def test_no_session_ever_lowers_the_ramped_fold_on_random_books():
    """The guarantee itself: new routes, off-book moves, transpositions and repeats."""

    def wander(rng, board, sans, plies):
        for _ in range(plies):
            if board.is_game_over():
                break
            move = rng.choice(sorted(board.legal_moves, key=lambda m: m.uci()))
            sans.append(board.san(move))
            board.push(move)
        return sans

    def replay(sans):
        board = chess.Board()
        for san in sans:
            board.push_san(san)
        return board

    checked = 0
    for seed in range(12):
        rng = random.Random(seed)
        lines = [wander(rng, chess.Board(), [], 8)]
        for _ in range(9):
            source = rng.choice(lines)
            stem = source[: rng.randrange(len(source))]
            lines.append(wander(rng, replay(stem), list(stem), rng.randint(1, 8)))
        graph = sign_test._build_graph(*lines)
        rows = sorted({fen for sans in lines for fen in sign_test._path(sans)[0]})
        config = RootCalcConfig(report_fold_visit_k=rng.choice([0.5, 1.0, 3.0, 8.0]))
        played: list[tuple[list[str], int, str]] = []
        before: dict[str, float] = {}
        for session in range(8):
            sans = list(rng.choice(lines))
            if rng.random() < 0.35:
                sans = sans[: rng.randrange(len(sans))]
                sans = wander(rng, replay(sans), sans, 2)
            played.append((sans, rng.choice([1, 1, 12]), f"s{session}"))
            calc = _SharedCalculator(
                "white", graph, sign_test._build_overlay(played),
                sign_test._roots_for(rows), config, sign_test.NOW,
            )
            for fen in rows:
                try:
                    value = calc._fold_coverage_fraction(fen)
                except OpeningCoverageValidationError:
                    continue  # random moves made a cyclic book
                assert 0.0 <= value <= 1.0
                assert value >= before.get(fen, 0.0) - 1e-12, (seed, session, fen)
                before[fen] = value
                checked += 1
    assert checked > 1000


def test_visit_ramp_counts_sessions_not_traversals_on_either_side():
    """One user row over one opponent position over one user leaf: ``root -> opp ->
    leaf``. Repeats inside a session, and one session meeting a position through two
    edges, both count once."""
    root, opp, leaf = _positions(["e2e4", "e7e5"])
    graph = _graph([["e2e4", "e7e5"]])
    k = 2.0
    decay = RootCalcConfig.coverage_depth_decay

    def fraction(first: set[str], second: set[str], traversals: int) -> float:
        overlay = EvidenceOverlay(1, "white")
        overlay.nodes[root] = _quality(root, 1.0)
        overlay.edges[(root, opp)] = _played_edge(
            root, opp, "e2e4", traversal_count=traversals, session_ids=first
        )
        overlay.edges[(opp, leaf)] = _played_edge(
            opp, leaf, "e7e5", traversal_count=traversals, session_ids=second
        )
        calc = _shared_calc(
            graph, overlay, _roots(_root(root)), RootCalcConfig(report_fold_visit_k=k)
        )
        assert calc._coverage_fraction(root) == pytest.approx(1.0)
        return calc._fold_coverage_fraction(root)

    def expected(opp_sessions: int, leaf_sessions: int) -> float:
        def ramp(n: int) -> float:
            return 1.0 - math.exp(-n / k)

        return (ramp(opp_sessions) + decay * ramp(leaf_sessions)) / (1.0 + decay)

    assert fraction({"a"}, {"a"}, 1) == pytest.approx(expected(1, 1))
    assert fraction({"a"}, {"a"}, 9) == pytest.approx(expected(1, 1))
    # The opponent-turn position unions its incoming and outgoing edges.
    assert fraction({"a", "b"}, {"b", "c"}, 9) == pytest.approx(expected(3, 2))


def test_calibration_sweep_and_production_share_one_visit_credit():
    fens, _ = sign_test._path(sign_test.FRESH_SANS)
    graph = sign_test._build_graph(sign_test.FRESH_SANS, *sign_test.SIBLING_SANS)
    roots = sign_test._roots_for([fens[0]])
    overlay = sign_test._build_overlay(
        [(sign_test.FRESH_SANS, 5, "base"), (sign_test.FOLD_DRILL_SANS, 1, "drill")]
    )
    decay = RootCalcConfig.coverage_depth_decay
    calc = _SharedCalculator(
        "white", graph, overlay, roots,
        RootCalcConfig(report_fold_visit_k=3.0), sign_test.NOW,
    )
    for visit_k, production in (
        (None, calc._coverage_fraction(fens[0])),
        (3.0, calc._fold_coverage_fraction(fens[0])),
    ):
        swept = compute_root_coverage_decay_sweep(
            fens[0], "white", graph, overlay, roots, (decay,), visit_k=visit_k
        )
        assert swept[decay] == pytest.approx(production)


def test_visit_ramp_refuses_traversed_edges_without_session_ids():
    # Edges rebuilt from OpeningPositionEdge rows look exactly like this. Reading them
    # as unvisited would silently lower every user-turn row.
    graph, overlay, roots, root, _opp, _covered = _fold_fixture()
    for edge in overlay.edges.values():
        edge.session_ids.clear()
    _fold_calc(graph, overlay, roots, _sm_v2_6_config())._direct_metrics(root)
    calc = _fold_calc(graph, overlay, roots, RootCalcConfig())
    with pytest.raises(ValueError, match="session_ids"):
        calc._direct_metrics(root)


def test_visit_ramp_drop_on_public_anchors_fades_with_practice():
    """The user-turn drop the ramp costs, on a public anchor and the User-14 fixture.
    ``sign_test_opening_score.py anchors`` prints every anchor."""
    rows = sign_test._anchor_drops((1.0, 5.0), names=("white_line", "user14"))
    line = {count: lost for name, count, _, lost in rows if name == "white_line"}
    (user14,) = [lost for name, _, _, lost in rows if name == "user14"]

    # A line played once is one visit everywhere, so the loss is the ramp itself.
    for k, lost in line[1].items():
        assert lost == pytest.approx(1.0 - math.sqrt(1.0 - math.exp(-1.0 / k)))
    for k in (1.0, 5.0):
        assert line[1][k] > line[3][k] > line[10][k] > 0.0
    # Well-practised positions keep nearly all of their score.
    assert 0.0 <= user14[1.0] <= user14[5.0] < 0.01


# ---------------------------------------------------------------------------
# Frontier credit and readiness ramp (g-frontier-axes).
#
# frontier_credit chooses how a user position scores a continuation it has not met yet,
# and readiness_ramp replaces the 0/1 readiness gate with a ramp over distinct sessions.
# Both need branch_norm="ratio". sm-v2-7 serves "unprepared_charged" at 0.0 and the ramp
# at k=1. These tests prove that each branch computes the value it claims. The measured
# limits of the candidates belong to g-frontier-limits.
# ---------------------------------------------------------------------------

_NEUTRAL = {"frontier_credit": "neutral"}
_RAMP = {"readiness_ramp": "sessions", "readiness_ramp_k": 1.96}
_UNPREPARED_CREDITS = (0.0, 0.5, 0.9)
_SERVED_FRONTIER = {
    name: getattr(RootCalcConfig, name)
    for name in (
        "frontier_credit", "frontier_unprepared_credit",
        "readiness_ramp", "readiness_ramp_k",
    )
}


def _unprepared(credit) -> dict:
    return {
        "frontier_credit": "unprepared_charged",
        "frontier_unprepared_credit": credit,
    }


_FRONTIER_ARMS = {
    "neutral": _NEUTRAL,
    "ramp": _RAMP,
    "neutral+ramp": _NEUTRAL | _RAMP,
    **{f"unprepared {c}": _unprepared(c) for c in _UNPREPARED_CREDITS},
}


def _frontier_config(**overrides) -> RootCalcConfig:
    return _ratio_probe_config(branch_norm="ratio", **overrides)


# --- 1. served values ------------------------------------------------------


def test_frontier_axes_are_served_and_each_moves_the_fingerprint():
    config = RootCalcConfig()
    assert (config.frontier_credit, config.frontier_unprepared_credit) == (
        "unprepared_charged", 0.0
    )
    assert (config.readiness_ramp, config.readiness_ramp_k) == ("sessions", 1.0)
    assert FRONTIER_CREDIT_MODES == {"charge", "neutral", "unprepared_charged"}
    assert READINESS_RAMP_MODES == {"step", "sessions"}
    assert root_calc_config_fingerprint(config) == GOLDEN
    assert root_calc_config_fingerprint(_sm_v2_3_config()) == SM_V2_3_GOLDEN
    assert (
        root_calc_config_fingerprint(_sm_v2_3_config(lcb_z=0.0, coverage_fold="off"))
        == BASELINE_GOLDEN
    )
    # Every field moves it, the two companions on their own as well.
    arms = [{}, *_FRONTIER_ARMS.values(), _RAMP | {"readiness_ramp_k": 3.0}]
    prints = {
        root_calc_config_fingerprint(_sm_v2_6_config(branch_norm="ratio", **arm))
        for arm in arms
    }
    assert len(prints | {GOLDEN}) == len(arms) + 1


# --- 2. validation ---------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"frontier_credit": "free"}, "must be one of"),
        ({"readiness_ramp": "attempts"}, "must be one of"),
        ({"branch_norm": "sums", **_NEUTRAL}, "only supported with branch_norm='ratio'"),
        (
            {"branch_norm": "sums", **_unprepared(0.5)},
            "only supported with branch_norm='ratio'",
        ),
        ({"branch_norm": "sums", **_RAMP}, "only supported with branch_norm='ratio'"),
        ({"coverage_fold": "off", **_NEUTRAL}, "inert"),
        ({"coverage_fold": "off", **_RAMP}, "inert"),
        (_unprepared(None), "needs frontier_unprepared_credit"),
        ({"frontier_unprepared_credit": 0.5}, "only read under"),
        (_NEUTRAL | {"frontier_unprepared_credit": 0.5}, "only read under"),
        (_unprepared(-0.1), "0 <= credit < 1"),
        (_unprepared(1.5), "0 <= credit < 1"),
        (_unprepared(1.0), "use frontier_credit='charge'"),
        (_unprepared(1), "use frontier_credit='charge'"),
        ({"readiness_ramp": "sessions"}, "needs readiness_ramp_k"),
        ({"readiness_ramp_k": 2.0}, "only read under"),
        (_RAMP | {"readiness_ramp_k": 0.0}, "must be > 0"),
        (_RAMP | {"readiness_ramp_k": -1}, "must be > 0"),
    ],
)
def test_config_rejects_bad_frontier_axes(overrides, message):
    with pytest.raises(ValueError, match=message):
        _sm_v2_6_config(**{"branch_norm": "ratio", **overrides})


@pytest.mark.parametrize("arm", [_unprepared(0.5), _RAMP])
@pytest.mark.parametrize(
    ("bad", "error"),
    [
        (True, TypeError),
        (False, TypeError),
        ("0.5", TypeError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (10**400, ValueError),
    ],
)
def test_config_rejects_non_finite_or_non_real_frontier_numbers(arm, bad, error):
    numeric = next(name for name, value in arm.items() if isinstance(value, float))
    with pytest.raises(error, match=numeric):
        _frontier_config(**(arm | {numeric: bad}))


def test_frontier_number_spellings_share_one_fingerprint():
    for one, other in (
        (_unprepared(0.0), _unprepared(-0.0)),
        (_unprepared(0.0), _unprepared(0)),
        (_RAMP | {"readiness_ramp_k": 2.0}, _RAMP | {"readiness_ramp_k": 2}),
    ):
        assert root_calc_config_fingerprint(
            _frontier_config(**one)
        ) == root_calc_config_fingerprint(_frontier_config(**other))


# --- 3/4. what the axes must not touch --------------------------------------


def _seven_reply_calculator(
    config: RootCalcConfig,
) -> tuple[_SharedCalculator, str, str]:
    """One move with seven equally weighted, fully met replies.

    Seven equal weights do not add up to 1.0 in a plain loop, but they do in sum(),
    which compensates.
    """
    lines = [
        ["e4", reply, "d4"] for reply in ("e5", "c5", "e6", "c6", "d6", "d5", "Nf6")
    ]
    fens, _ = sign_test._path(lines[0])
    calc = _SharedCalculator(
        "white",
        sign_test._build_graph(*lines),
        sign_test._build_overlay([(line, 3, line[1]) for line in lines]),
        sign_test._roots_for([fens[0]]),
        config,
        sign_test.NOW,
    )
    return calc, _normalized(fens[0]), _normalized(fens[1])


def _frontier_metrics(config: RootCalcConfig) -> list[dict]:
    """Both passes of every node, on fixtures that reach each frontier branch."""
    shapes = sign_test.MIX_SHAPES
    metrics = [_branch_norm_calculator(config)._metrics]
    for name, drills in (("multi-reply", 4), ("fail-first", 0), ("fail-first", 1)):
        calc, mix_node, _ = _mix_calculator(shapes[name], drills, config)
        calc._calc(mix_node, False)
        calc._calc(mix_node, True)
        metrics.append(calc._metrics)
    calc, root, _ = _seven_reply_calculator(config)
    calc._calc(root, False)
    calc._calc(root, True)
    metrics.append(calc._metrics)
    return metrics


def _assert_prepared_but_nothing_met(calc: _SharedCalculator, mix_node: str) -> None:
    assert calc._get_weights(mix_node)
    assert calc._credited_denominator(mix_node, False) == 0.0


@pytest.mark.parametrize("coverage_fold", ["gate", "gate_x_cov"])
@pytest.mark.parametrize("arm", _FRONTIER_ARMS.values(), ids=_FRONTIER_ARMS)
def test_frontier_axes_move_only_the_natural_score(arm, coverage_fold):
    # The one shape whose mix node has a prepared move and zero credited mass.
    config = _frontier_config(coverage_fold=coverage_fold, **arm)
    calc, mix_node, _ = _mix_calculator(sign_test.MIX_SHAPES["fail-first"], 1, config)
    _assert_prepared_but_nothing_met(calc, mix_node)

    charge = _frontier_metrics(_frontier_config(coverage_fold=coverage_fold))
    selected = _frontier_metrics(config)
    moved = False
    for before, after in zip(charge, selected, strict=True):
        assert before.keys() == after.keys()
        for key, value in after.items():
            assert value[1:] == before[key][1:], key
            moved |= value[0] != before[key][0]
    assert moved, "the arm must change some score, or parity proves nothing"


@pytest.mark.parametrize("share", _BRANCH_SHARE_GRID)
@pytest.mark.parametrize("coverage_fold", ["gate", "gate_x_cov"])
@pytest.mark.parametrize("arm", _FRONTIER_ARMS.values(), ids=_FRONTIER_ARMS)
def test_frontier_perfect_pass_is_bit_identical_to_charge(arm, coverage_fold, share):
    base = {"coverage_fold": coverage_fold, "branch_share": share}
    charge = _frontier_metrics(_frontier_config(**base))
    selected = _frontier_metrics(_frontier_config(**base, **arm))
    for before, after in zip(charge, selected, strict=True):
        for (fen, perfect), value in after.items():
            if perfect:
                assert value == before[fen, perfect]
                assert value[0] == pytest.approx(1.0, abs=1e-12)
            else:
                assert 0.0 <= value[0] <= 1.0


# --- 5. the neutral formula ------------------------------------------------


@pytest.mark.parametrize("coverage_fold", ["gate", "gate_x_cov"])
def test_neutral_divides_by_the_credited_mass_once(coverage_fold):
    config = _frontier_config(coverage_fold=coverage_fold, **_NEUTRAL)
    calc, mix_node, new_child = _mix_calculator(
        sign_test.MIX_SHAPES["multi-reply"], 4, config
    )
    score = calc._calc(mix_node, False)[0]
    weights = calc._get_weights(mix_node)
    # One of the new move's three replies is met; the established move's only one is.
    credited = {child: 1.0 for child in weights} | {new_child: 1.0 / 3.0}
    assert len(credited) == 2
    if coverage_fold == "gate_x_cov":
        for child in weights:
            (coverage,) = [
                calc._coverage_fraction(reply)
                for reply in calc._get_weights(child)
                if calc._subtree_passes_readiness_gate(reply)
            ]
            credited[child] *= coverage
        assert credited[new_child] < 1.0 / 3.0
    mass = sum(weights[child] * credited[child] for child in weights)
    lam, mastery = config.branch_lambda, calc._mastery(mix_node)

    def node_score(continuation: float) -> float:
        return mastery * ((1.0 - lam) + lam * continuation / mass)

    child_scores = {child: calc._calc(child, False)[0] for child in weights}
    once = sum(weights[c] * child_scores[c] for c in weights)
    twice = sum(weights[c] * credited[c] * child_scores[c] for c in weights)
    assert score == pytest.approx(node_score(once), abs=1e-12)
    assert abs(score - node_score(twice)) > 1e-3


def test_neutral_keeps_full_mastery_until_a_reply_is_met():
    calc, mix_node, _ = _mix_calculator(
        sign_test.MIX_SHAPES["fail-first"], 1, _frontier_config(**_NEUTRAL)
    )
    _assert_prepared_but_nothing_met(calc, mix_node)
    assert calc._calc(mix_node, False)[0] == calc._mastery(mix_node)


def test_neutral_credits_a_move_that_ends_the_book_in_full():
    calc, mix_node, new_child = _mix_calculator(
        sign_test.MIX_SHAPES["new move, book ends"], 4, _frontier_config(**_NEUTRAL)
    )
    assert not calc._score_children(new_child)
    assert len(calc._get_weights(mix_node)) == 2
    # The established move's only reply is met, so nothing here is uncredited.
    assert calc._credited_denominator(mix_node, False) == pytest.approx(1.0)


def test_neutral_denominator_rounds_like_the_scorer():
    # A fully met move must divide by the total _calc builds, rounding included.
    calc, root, move = _seven_reply_calculator(_frontier_config(**_NEUTRAL))
    assert calc._get_weights(root) == {move: 1.0}
    assert _met_replies(calc, move) == [True] * 7
    total = calc._calc(move, True)[0]
    assert total != 1.0
    assert calc._credited_denominator(root, False) == total


# --- 6. drop_user under neutral ----------------------------------------------


def test_drop_user_under_neutral_uses_the_same_credited_mass():
    config = _frontier_config(report_self_term="drop_user", **_NEUTRAL)

    def quality(shape: str, drills: int):
        calc, mix_node, new_child = _mix_calculator(
            sign_test.MIX_SHAPES[shape], drills, config
        )
        natural = calc._calc(mix_node, False)[0]
        perfect = calc._calc(mix_node, True)[0]
        return calc, mix_node, new_child, calc._prefold_quality(
            mix_node, natural, perfect
        )

    calc, mix_node, new_child, (value, effective) = quality("multi-reply", 4)
    weights = calc._get_weights(mix_node)
    mass = 1.0 - weights[new_child] * 2.0 / 3.0
    natural = sum(w * calc._calc(child, False)[0] for child, w in weights.items())
    assert effective == "drop_user"
    assert value == pytest.approx(100.0 * natural / mass)

    # Nothing met is 0/0, not a child ratio of zero or 100.
    calc, mix_node, _, (value, effective) = quality("fail-first", 1)
    _assert_prepared_but_nothing_met(calc, mix_node)
    assert effective == "keep_fallback"
    assert value == 100.0 * calc._mastery(mix_node)


# --- 7. the other two hooks ---------------------------------------------------


def test_readiness_ramp_counts_sessions_and_scales_the_reply():
    k = _RAMP["readiness_ramp_k"]
    shape = sign_test.MIX_SHAPES["new line (4 user plies)"]
    calc, _, new_child = _mix_calculator(shape, 1, _frontier_config(**_RAMP))
    (reply,) = calc._get_weights(new_child)
    # One drill plays three user moves below the reply, all in one session.
    assert calc._subtree_coverage_totals(reply) == (3, 0)
    assert calc._subtree_session_count(reply) == 1
    credit = calc._subtree_readiness_credit(reply)
    assert credit == pytest.approx(1.0 - math.exp(-1.0 / k))
    assert calc._calc(new_child, False)[0] == pytest.approx(
        credit * calc._calc(reply, False)[0]
    )


def test_readiness_ramp_gives_nothing_while_the_gate_is_closed():
    # One attempt in one session: the ramp alone would credit it.
    for threshold, credit in ((1, 1.0 - math.exp(-1.0 / 1.96)), (2, 0.0)):
        calc, _, new_child = _mix_calculator(
            sign_test.MIX_SHAPES["multi-reply"],
            1,
            _frontier_config(coverage_live_threshold=threshold, **_RAMP),
        )
        (reply,) = [
            reply
            for reply in calc._get_weights(new_child)
            if calc._subtree_session_count(reply)
        ]
        assert calc._subtree_coverage_totals(reply) == (1, 0)
        assert calc._subtree_session_count(reply) == 1
        assert calc._subtree_readiness_credit(reply) == pytest.approx(credit)


def test_readiness_ramp_refuses_played_nodes_without_session_ids():
    # The gate counts attempts and the ramp sessions, so such a node would open the gate
    # and then score zero. One bad node is enough, and the step gate never reads them.
    graph, overlay, roots, _ = _branch_norm_fixture()

    def build(arm: dict) -> _SharedCalculator:
        return _SharedCalculator(
            "white", graph, overlay, roots, _frontier_config(**arm), sign_test.NOW
        )

    node = next(node for node in overlay.nodes.values() if node.live_attempts)
    node.session_ids = set()
    build({})
    with pytest.raises(ValueError, match="session_ids"):
        build(_RAMP)

    # A review names no session, so a review-only position is fine.
    node.live_attempts = node.live_passes = node.quality_count = 0
    node.quality_sum, node.review_attempts = 0.0, 1
    build(_RAMP)


def test_readiness_ramp_leaves_the_debug_gate_a_bool():
    graph, overlay, roots, rows = _branch_norm_fixture()
    calc = _SharedCalculator(
        "white", graph, overlay, roots, _frontier_config(**_RAMP), sign_test.NOW,
        debug=True,
    )
    calc._calc(_normalized(rows[0]), False)
    assert {type(node.covered_locally) for node in calc.debug_nodes.values()} == {bool}


def _failed_move_calculator(
    book: list[str], failed_san: str | None, config: RootCalcConfig
) -> tuple[_SharedCalculator, str]:
    """One marginal fail at 1.e4 e5; ``failed_san=None`` records no edge for it."""
    fens, ucis = sign_test._path(["e4", "e5", failed_san or "Nf3"])
    row, child = fens[2], fens[3]
    overlay = EvidenceOverlay(1, "white")
    overlay.nodes[row] = NodeEvidence(
        row, live_attempts=1, live_fails=1, quality_sum=0.7, quality_count=1,
        session_ids={"fail"}, last_live_at=sign_test.NOW,
    )
    if failed_san is not None:
        overlay.edges[row, child] = EdgeEvidence(
            row, child, ucis[2], traversal_count=1, live_attempts=1, live_fails=1,
            session_ids={"fail"},
        )
    calc = _SharedCalculator(
        "white", sign_test._build_graph(book), overlay, sign_test._roots_for([row]),
        config, sign_test.NOW,
    )
    return calc, _normalized(row)


@pytest.mark.parametrize("credit", _UNPREPARED_CREDITS)
@pytest.mark.parametrize("failed_san", ["Nf3", "a3"], ids=["book move", "off-book move"])
def test_unprepared_charge_applies_where_the_book_continues(failed_san, credit):
    config = _frontier_config(**_unprepared(credit))
    calc, row = _failed_move_calculator(["e4", "e5", "Nf3", "Nc6"], failed_san, config)
    assert calc._get_weights(row) == {}
    lam = config.branch_lambda
    assert calc._calc(row, False)[0] == pytest.approx(
        calc._mastery(row) * ((1.0 - lam) + lam * credit)
    )


@pytest.mark.parametrize("credit", _UNPREPARED_CREDITS)
@pytest.mark.parametrize("failed_san", ["a3", None], ids=["off-book move", "no move"])
def test_unprepared_charge_spares_a_position_where_the_book_ended(failed_san, credit):
    book = ["e4", "e5"]
    calc, row = _failed_move_calculator(
        book, failed_san, _frontier_config(**_unprepared(credit))
    )
    # The failed off-book move makes this a non-leaf, so the leaf arm does not protect it.
    assert bool(calc._score_children(row)) == (failed_san is not None)
    assert calc._get_weights(row) == {}
    assert calc._reference_children(row) == ()
    charge, _ = _failed_move_calculator(book, failed_san, _frontier_config())
    for perfect in (False, True):
        assert calc._calc(row, perfect) == charge._calc(row, perfect)


# --- 8/9. the instrument ------------------------------------------------------


def test_sign_test_cli_rejects_inert_frontier_axes_and_keeps_its_reference_clean(capsys):
    before = sign_test.AXES
    with pytest.raises(SystemExit) as error:
        sign_test.main(["admit", "--frontier-credit", "neutral"])
    assert error.value.code == 2
    assert "branch_norm='ratio'" in capsys.readouterr().err
    assert sign_test.AXES is before

    axes = sign_test.Axes(branch_norm="ratio", **(_unprepared(0.5) | _RAMP))
    assert axes.reference == sign_test.Axes()
    config = sign_test._config(axes=axes)
    for name, value in (_unprepared(0.5) | _RAMP).items():
        assert getattr(config, name) == value


def test_flip_points_carry_the_before_value_of_each_row():
    def head_before(axes) -> float:
        point = sign_test._flip_points(0.5, 0, 2, axes=axes)[0]
        return point["before"]["sel"][2]

    charge = head_before(_RATIO_AXES)
    charged_up_front = head_before(replace(_RATIO_AXES, **_unprepared(0.0)))
    assert charge == pytest.approx(15.849, abs=1e-3)
    assert charged_up_front == pytest.approx((1.0 - _INHERITED_SHARE) * charge)


def test_lone_stop_then_meet_shape_has_one_prepared_move():
    shape = sign_test.MIX_SHAPES["stop-then-meet, lone"]
    calc, mix_node, _ = _mix_calculator(shape, 0)
    assert mix_node not in calc._overlay_nodes
    for drills, met in ((8, [False, False, False]), (9, [False, False, True])):
        calc, mix_node, new_child = _mix_calculator(shape, drills)
        assert set(calc._get_weights(mix_node)) == {new_child}
        assert _met_replies(calc, new_child) == met


# ---------------------------------------------------------------------------
# Measured limits of the frontier axes (g-frontier-limits).
#
# Most of these are what a candidate COSTS, not behaviour anyone wants: they exist so
# that neither candidate can be switched on without its trade showing in a failing test.
# Under "neutral" credited mass stops being a charge and becomes a mixing weight, and the
# breadth inversion, the reopened root flip and the sudden drops all follow from that.
#
# scripts/sign_test_opening_score.py prints these numbers under the same axes, and each
# test names the mode. The exceptions are the two admissions compared with an UN-ADMITTED
# drill (-1.022 and -0.281): no mode builds that overlay, so the test measures them itself.
# ---------------------------------------------------------------------------

_INITIAL, _AFTER_E4, _MIX_NODE = range(3)


def _band(measured: float):
    """Within a quarter of what the instrument printed, and on the same side of zero."""
    return pytest.approx(measured, rel=0.25)


def _mix_rows(shape: str, arm: dict) -> list[list[float]]:
    """The ``mix`` / ``phase`` series: one row of scores over drills 0..16 per MIX_ROWS."""
    series = sign_test._mix_series(
        sign_test.MIX_SHAPES[shape], _frontier_config(**arm), sign_test.MAX_MIX_DRILLS
    )
    assert series is not None
    return list(series.values())


def _steps(row: list[float]) -> dict[int, float]:
    """The change made by each drill, keyed by drill number; drill 1 is the admission."""
    return {drill: b - a for drill, (a, b) in enumerate(pairwise(row), start=1)}


def _lowering_drills(row: list[float]) -> list[int]:
    """The drills AFTER the admission that lowered the row."""
    return [drill for drill, step in _steps(row).items() if drill > 1 and step < -1e-9]


# --- 1. neutral: what it buys ------------------------------------------------


def test_neutral_admits_a_move_for_free_only_while_nothing_below_it_is_met():
    """The admission is compared with the SAME drill left un-admitted, not with zero: the
    drill also raises the mix node's own mastery."""

    def admission(shape_name: str, arm: dict) -> tuple[float, float]:
        shape = sign_test.MIX_SHAPES[shape_name]
        fens, _ = sign_test._path(sign_test.MIX_NEW_SANS)
        admitted = sign_test._mix_overlay(shape, 1)
        unadmitted = sign_test._mix_overlay(shape, 1)
        edge = unadmitted.edges[fens[2], fens[3]]
        edge.live_attempts = edge.live_passes = 0
        before, without, after = (
            sign_test._prefold_rows(
                sign_test._mix_graph(shape), overlay, sign_test._roots_for([fens[2]]),
                [fens[2]], _frontier_config(**arm),
            )[fens[2]]
            for overlay in (sign_test._mix_overlay(shape, 0), unadmitted, admitted)
        )
        return after - without, after - before

    charged, step = admission("new move only", _NEUTRAL)
    assert charged == pytest.approx(0.0, abs=1e-9)
    assert step == _band(0.143)
    # The control: un-admitting the move does change the row.
    assert admission("new move only", {})[0] == _band(-1.022)
    # Not free once the drill meets one of the new move's replies.
    assert admission("multi-reply", _NEUTRAL)[0] == _band(-0.281)


def test_neutral_ends_the_long_slide_on_multi_reply_and_stop_then_meet():
    """``phase``, mix node. The shapes a binary "met anything" rule gets wrong. A deeper
    new line still slides; see the known limits below."""
    row = _mix_rows("multi-reply", _NEUTRAL)[_MIX_NODE]
    assert _steps(row)[1] == _band(-0.137)
    assert _lowering_drills(row) == []
    assert row[16] - row[1] == _band(1.807)

    # Drill 9 is the first to meet a reply, and takes the whole charge at once.
    row = _mix_rows("stop-then-meet", _NEUTRAL)[_MIX_NODE]
    assert _lowering_drills(row) == [9]
    assert _steps(row)[9] == _band(-1.233)
    assert row[16] - row[1] == _band(1.065)

    # Under "charge" both fall nearly all the way down.
    for shape, cumulative in (("multi-reply", -2.699), ("stop-then-meet", -2.827)):
        row = _mix_rows(shape, {})[_MIX_NODE]
        assert row[16] - row[1] == _band(cumulative)
        assert len(_lowering_drills(row)) >= 14


def test_neutral_keeps_the_book_end_credit_of_one_move_beside_another():
    """A move that ends the book has no replies to add up. Crediting it that empty sum, 0,
    would leave its score in the numerator and out of the divisor."""
    ends = ["e4", "e5", "Bc4"]
    met = ["e4", "e5", "Nf3", "Nc6", "Bb5"]
    unmet = ["e4", "e5", "Nf3", "Nf6"]
    fens, _ = sign_test._path(ends)
    row, book_end = _normalized(fens[2]), _normalized(fens[3])
    config = _frontier_config(**_NEUTRAL)
    calc = _SharedCalculator(
        "white",
        sign_test._build_graph(ends, met, unmet),
        sign_test._build_overlay([(ends, 4, "ends"), (met, 4, "met")]),
        sign_test._roots_for([row]),
        config,
        sign_test.NOW,
    )
    weights = calc._get_weights(row)
    (other,) = set(weights) - {book_end}
    assert not calc._score_children(book_end)
    assert _met_replies(calc, other) == [False, True]

    mass = weights[book_end] + weights[other] / 2.0
    assert calc._credited_denominator(row, False) == pytest.approx(mass)
    lam = config.branch_lambda
    continuation = weights[book_end] + weights[other] * calc._calc(other, False)[0]
    assert calc._calc(row, False)[0] == pytest.approx(
        calc._mastery(row) * ((1.0 - lam) + lam * continuation / mass)
    )


# --- 2. neutral: KNOWN LIMITS ------------------------------------------------


def test_neutral_inverts_breadth_is_a_known_limit():
    """``breadth``, mature sibling, 24 drills: equal effort on one reply or on all three.

    A newly met reply adds its own low score to an average instead of adding credit, so
    repeating a known reply wins. The ramp cannot repair that, because it scales the same
    credit that became the weight. The lone-child shape shows nothing about the ramp:
    with one prepared move and equally drilled replies its credit cancels.
    """

    def margin(arm: dict) -> float:
        (point,) = [
            point
            for point in sign_test._breadth_points(_frontier_config(**arm))
            if (point["shape"], point["effort"]) == ("mature sibling", 24)
        ]
        return point["broad"] - point["narrow"]

    assert margin({}) == _band(2.841)
    assert margin(_NEUTRAL) == _band(-1.855)
    assert margin(_NEUTRAL | _RAMP) == _band(-1.838)


def test_neutral_with_the_ramp_reopens_a_root_flip_is_a_known_limit():
    """``flip``: one correcting attempt after a failed one.

    The attempt raises a below-average branch's ramp credit and so its share, and the
    starting row falls. "charge" already has a flip of this size, which neutral alone
    closes, so the ramp gives that gain back. It is not the same flip: "charge" lowers the
    start only after a marginal fail, neutral + ramp after a hard one too.

    This says nothing about other drills: neutral alone still breaks the sign contract in
    ``sweep``, pinned below.
    """

    def falls(points: list[dict]) -> dict[float, int]:
        return {
            quality: sum(
                point["sel"][_INITIAL] < -1e-9
                for point in points
                if point["fail_quality"] == quality
            )
            for quality in sign_test.FAIL_QUALITIES
        }

    charge = _flip_grid()
    assert min(point["sel"][_INITIAL] for point in charge) == _band(-0.516)
    assert falls(charge) == {0.2: 0, 0.5: 25, 0.7: 35}

    neutral = _flip_grid(replace(_RATIO_AXES, **_NEUTRAL))
    assert min(delta for point in neutral for delta in point["sel"]) > 0.0

    ramped = _flip_grid(replace(_RATIO_AXES, **_NEUTRAL, **_RAMP))
    assert min(point["sel"][_INITIAL] for point in ramped) == _band(-0.553)
    assert falls(ramped) == {0.2: 25, 0.5: 25, 0.7: 25}
    for point in ramped:
        assert min(point["sel"][1:]) > 0.0, point
        # Well-drilled siblings hide it.
        if point["arm"] == "drilled 40x":
            assert point["sel"][_INITIAL] > 0.0, point


def test_neutral_drops_a_lone_move_when_it_first_meets_a_reply_is_a_known_limit():
    """``phase``, "stop-then-meet, lone": one prepared move, the usual case in real games.

    Until a reply is met the position scores its full mastery, so drill 9 takes the whole
    charge at once. The ramp cannot soften it: with one met reply its credit cancels.
    """
    shape = "stop-then-meet, lone"
    charge, neutral, ramped = (
        _mix_rows(shape, arm) for arm in ({}, _NEUTRAL, _NEUTRAL | _RAMP)
    )
    assert _steps(charge[_MIX_NODE])[9] == _band(2.430)
    for rows in (neutral, ramped):
        assert _steps(rows[_MIX_NODE])[9] == _band(-19.283)

    # The same thing one level up: the first game to reach 1...e5 lowers the start.
    assert _steps(charge[_INITIAL])[1] == _band(2.632)
    assert _steps(neutral[_INITIAL])[1] == _band(-7.945)
    assert _steps(ramped[_INITIAL])[1] == _band(-4.477)


def test_neutral_still_drags_when_the_new_line_runs_deep_is_a_known_limit():
    """``phase``, "new line (4 user plies)", mix node. Every drill meets a reply here, so
    the admission is not free, and it costs more than under "charge"."""
    for arm, admission, lowering in (
        ({}, -0.624, [2]),
        (_NEUTRAL, -0.829, [2, 3]),
        (_NEUTRAL | _RAMP, -0.256, [2, 3, 4, 5]),
    ):
        row = _mix_rows("new line (4 user plies)", arm)[_MIX_NODE]
        assert _steps(row)[1] == _band(admission)
        assert _lowering_drills(row) == lowering


# --- 3. the two candidates side by side --------------------------------------


@pytest.mark.parametrize(
    ("arm", "drag", "drops", "worst"),
    [
        ({}, -4.065, 0, (0.0, 0.0)),
        (_unprepared(0.0), -4.065, 0, (0.0, 0.0)),
        (_SERVED_FRONTIER, -4.065, 0, (0.0, 0.0)),
        (_NEUTRAL, 1.599, 7, (-9.641, -11.564)),
        (_NEUTRAL | _RAMP, 1.599, 14, (-5.445, -6.540)),
    ],
    ids=["charge", "unprepared 0.0", "served", "neutral", "neutral+ramp"],
)
def test_no_candidate_clears_both_the_drag_and_the_sign_contract(
    arm, drag, drops, worst
):
    """KNOWN LIMIT: "a strong drill never lowers a row" holds under no candidate.

    neutral removes the drag of a SECOND move and adds sudden drops when a new reply is
    first met. unprepared_charged avoids the drops and keeps the whole drag. Read both
    halves together: ``sweep`` never gives a position two prepared moves, so a clean
    sweep alone does not make a candidate clean.
    """
    # ``phase``, "new move only", mix node.
    row = _mix_rows("new move only", arm)[_MIX_NODE]
    assert row[16] - row[1] == _band(drag)
    assert len(_lowering_drills(row)) == (15 if drag < 0.0 else 0)

    # ``sweep``.
    for mature, lowest in zip(sign_test.SWEEP_SIBLINGS.values(), worst, strict=True):
        steps = sign_test._sweep_steps(_frontier_config(**arm), mature)
        assert len(steps) == 8 * 16 * 3
        lowering = [step for step in steps if step["step"] < -1e-9]
        assert len(lowering) == drops
        assert min([0.0, *(step["step"] for step in lowering)]) == _band(lowest)
        if drops:
            # Every depth from 2 up fails on the very first drill of the new reply.
            first = {step["depth"] for step in lowering if step["drill"] == 1}
            assert first == set(range(2, 9))


def test_no_strong_drill_lowers_a_reported_score_under_the_served_defaults(monkeypatch):
    """The g-drill-score-swings contract on ``sweep`` and ``flip``, on the score players
    see rather than the pre-fold one. sm-v2-6 fails both.

    Neither grid reaches the two accepted exceptions: a further move where one is prepared
    (the drag above), and a new reply where the book has none (test_opening_cache.py,
    test_playing_on_past_the_book_still_lowers_rows).
    """

    def reported_rows(graph, overlay, roots, ancestors, config):
        config = replace(
            config,
            report_fold_p=RootCalcConfig.report_fold_p,
            report_fold_visit_k=(
                None
                if config.branch_norm == "sums"
                else RootCalcConfig.report_fold_visit_k
            ),
        )
        calc = _SharedCalculator("white", graph, overlay, roots, config, sign_test.NOW)
        return {key: calc._direct_metrics(key)[0] for key in ancestors}

    monkeypatch.setattr(sign_test, "_prefold_rows", reported_rows)

    def falls(axes) -> tuple[int, int]:
        config = sign_test._config(axes=axes)
        sweep = [
            row["step"]
            for mature in sign_test.SWEEP_SIBLINGS.values()
            for row in sign_test._sweep_steps(config, mature)
        ]
        flip = [
            change
            for quality in (0.2, 0.5, 0.7)
            for continuation in (0, sign_test.CONTINUATION_SESSIONS)
            for point in sign_test._flip_points(quality, continuation, 5, axes)
            for change in point["sel"]
        ]
        assert (len(sweep), len(flip)) == (768, 648)
        return sum(x < -1e-9 for x in sweep), sum(x < -1e-9 for x in flip)

    assert falls(sign_test.Axes(branch_norm="ratio", **_SERVED_FRONTIER)) == (0, 0)
    assert falls(sign_test.Axes()) == (17, 524)


# (fail quality, branch-head score before the flip, smallest and largest change).
_FLIP_SWEEP = {
    "charge": (
        {},
        [(0.2, 9.506, 2.633, 7.151), (0.5, 15.849, -0.514, 5.194),
         (0.7, 20.392, -2.835, 3.700)],
    ),
    "unprepared 0.9": (
        _unprepared(0.9),
        [(0.2, 9.084, 3.056, 7.574), (0.5, 15.145, 0.191, 5.898),
         (0.7, 19.486, -1.928, 4.606)],
    ),
    "unprepared 0.5": (
        _unprepared(0.5),
        [(0.2, 7.394, 4.746, 9.264), (0.5, 12.327, 3.008, 8.716),
         (0.7, 15.861, 1.697, 8.232)],
    ),
    "unprepared 0.0": (
        _unprepared(0.0),
        [(0.2, 5.281, 6.858, 11.376), (0.5, 8.805, 6.530, 12.238),
         (0.7, 11.329, 6.229, 12.763)],
    ),
    "neutral": (
        _NEUTRAL,
        [(0.2, 9.506, 7.354, 12.344), (0.5, 15.849, 5.450, 11.755),
         (0.7, 20.392, 3.994, 11.212)],
    ),
    "neutral+ramp": (
        _NEUTRAL | _RAMP,
        [(0.2, 9.506, 7.354, 12.344), (0.5, 15.849, 5.450, 11.755),
         (0.7, 20.392, 3.994, 11.212)],
    ),
}


def test_every_candidate_makes_the_largest_one_attempt_swing_bigger():
    """``flip``, branch head. KNOWN LIMIT: swing size is half of g-drill-score-swings.
    Every frontier-credit candidate makes it worse, even where it fixes the sign.

    unprepared_charged fixes the sign, at low enough credit, by lowering the start;
    neutral fixes it by keeping the start and landing higher. Compare arms at one fail
    quality only.
    """
    measured: dict[float, dict[str, tuple[float, float, float]]] = {}
    for name, (arm, expected) in _FLIP_SWEEP.items():
        points = _flip_grid(replace(_RATIO_AXES, **arm))
        for fail_quality, start, smallest, largest in expected:
            at_quality = [p for p in points if p["fail_quality"] == fail_quality]
            starts = [point["before"]["sel"][2] for point in at_quality]
            deltas = [point["sel"][2] for point in at_quality]
            assert starts == pytest.approx([start] * len(starts), rel=0.02)
            assert min(deltas) == _band(smallest)
            assert max(deltas) == _band(largest)
            measured.setdefault(fail_quality, {})[name] = (
                starts[0], min(deltas), max(deltas)
            )

    # The bands overlap between neighbouring arms, so assert the trade itself.
    assert set(measured) == set(sign_test.FAIL_QUALITIES)
    credits = ["charge", "unprepared 0.9", "unprepared 0.5", "unprepared 0.0"]
    for arms in measured.values():
        # The less credit, the lower the start and the larger both ends of the swing.
        for (start, smallest, largest), (lower, higher, bigger) in pairwise(
            arms[name] for name in credits
        ):
            assert lower < start and higher > smallest and bigger > largest
        # neutral: the same start, and larger at both ends.
        start, smallest, largest = arms["charge"]
        for name in ("neutral", "neutral+ramp"):
            same, higher, bigger = arms[name]
            assert same == pytest.approx(start, abs=1e-9)
            assert higher > smallest and bigger > largest


# --- 4. unprepared_charged ---------------------------------------------------


def test_unprepared_charge_leaves_a_finished_book_line_at_full_score():
    """Only a position whose book CONTINUES is charged. Charging a leaf too would cap a
    perfectly played line below 100."""
    line = ["e4", "e5"]
    fens, _ = sign_test._path(line)
    drills = 10**4

    def rows(book: list[str], arm: dict):
        overlay = EvidenceOverlay(1, "white")
        sign_test._lay(overlay, line, drills, "perfect", quality=1.0)
        overlay.nodes[fens[2]] = NodeEvidence(
            fens[2], live_attempts=drills, live_passes=drills,
            quality_sum=float(drills), quality_count=drills,
            session_ids={"perfect-0"}, last_live_at=sign_test.NOW,
        )
        calc = _SharedCalculator(
            "white", sign_test._build_graph(book), overlay,
            sign_test._roots_for([fens[0]]), _frontier_config(**arm), sign_test.NOW,
        )
        return calc._calc(_normalized(fens[0]), False), calc._calc(
            _normalized(fens[2]), False
        )

    charge = rows(line, {})
    assert charge[0][0] == pytest.approx(1.0, abs=1e-3)
    for credit in _UNPREPARED_CREDITS:
        assert rows(line, _unprepared(credit)) == charge
        # The control: one more book move, and the same evidence is charged.
        assert rows([*line, "Nf3"], _unprepared(credit))[1][0] < charge[1][0]


# --- 5. the readiness ramp ---------------------------------------------------


@pytest.mark.parametrize("arm", [{}, *_FRONTIER_ARMS.values()], ids=["charge", *_FRONTIER_ARMS])
def test_a_review_only_reply_earns_nothing(arm):
    """Reviews open no gate on their own and carry no sessions, so they buy no score."""
    shape = sign_test.MIX_SHAPES["new move only"]
    fens, _ = sign_test._path(sign_test.MIX_NEW_SANS)
    mix_node, reply = _normalized(fens[2]), _normalized(fens[4])

    def build(reviews: int) -> _SharedCalculator:
        overlay = sign_test._mix_overlay(shape, 4)
        if reviews:
            overlay.nodes[fens[4]] = NodeEvidence(
                fens[4], review_attempts=reviews, last_review_at=sign_test.NOW
            )
        return _SharedCalculator(
            "white", sign_test._mix_graph(shape), overlay,
            sign_test._roots_for([fens[2]]), _frontier_config(**arm), sign_test.NOW,
        )

    reviewed = build(50)
    assert reviewed._subtree_coverage_totals(reply) == (0, 50)
    assert reviewed._subtree_readiness_credit(reply) == 0.0
    assert reviewed._calc(mix_node, False)[0] == build(0)._calc(mix_node, False)[0]


def test_displayed_coverage_is_byte_identical_under_every_frontier_axis():
    """On the REPORTED row with the report fold on, which reads Coverage."""
    shape = sign_test.MIX_SHAPES["multi-reply"]
    fens, _ = sign_test._path(sign_test.MIX_NEW_SANS)

    def report(arm: dict):
        return compute_root_score(
            fens[2], "white", sign_test._mix_graph(shape),
            sign_test._mix_overlay(shape, 4), sign_test._roots_for([fens[2]]),
            _frontier_config(report_fold_p=0.5, **arm), now=sign_test.NOW,
        )

    charge = report({})
    assert 0.0 < charge.coverage < 100.0
    for name, arm in _FRONTIER_ARMS.items():
        selected = report(arm)
        assert selected.coverage.hex() == charge.coverage.hex(), name
        # Nothing here is unprepared, so only the other arms can move the score.
        moved = selected.opening_score != charge.opening_score
        assert moved == ("unprepared" not in name), name


# ---------------------------------------------------------------------------
# Replies the book does not list (g-past-book-drag).
#
# "pooled" scores the evidence behind all of them together. sm-v2-8 serves it, and
# test_opening_cache.py checks it on real session rows. "uniform" is what sm-v2-7 served.
# ---------------------------------------------------------------------------

_POOLED = sign_test.pooled_config(10)
_UNCAPPED = sign_test.pooled_config(1000)
_UNIFORM = sign_test.uniform_config()
_BOOK_END, _AFTER_NXE5 = sign_test.PAST_BOOK_ROWS


def _past_book_calc(*games, config=_POOLED) -> tuple[_SharedCalculator, str]:
    """A calculator over ``(moves past the book, sessions, quality)`` and the FEN of the
    opponent position where the shipped book ends."""
    overlay = EvidenceOverlay(1, "white")
    for i, (sans, sessions, quality) in enumerate(games):
        sign_test._lay(
            overlay, [*sign_test.BOOK_END_SANS, *sans], sessions, f"g{i}", quality
        )
    fens, _ = sign_test._path(sign_test.BOOK_END_SANS)
    calc = _SharedCalculator(
        "white", get_opening_graph(), overlay, sign_test._roots_for([fens[-1]]),
        config, sign_test.NOW, seeds=[fens[0]],
    )
    return calc, _normalized(fens[-1])


def test_pooling_past_the_book_is_served_and_moves_the_fingerprint():
    assert RootCalcConfig() == _POOLED
    assert PAST_BOOK_REPLY_MODES == {"uniform", "pooled"}
    assert root_calc_config_fingerprint(_POOLED) == GOLDEN
    assert root_calc_config_fingerprint(_UNIFORM) == SM_V2_7_GOLDEN
    assert root_calc_config_fingerprint(_UNCAPPED) not in {GOLDEN, SM_V2_7_GOLDEN}
    assert sign_test.pooled_config(10.0) == _POOLED


@pytest.mark.parametrize(
    "build",
    [
        lambda: RootCalcConfig(past_book_replies="weighted"),
        lambda: _sm_v2_6_config(past_book_replies="pooled", past_book_finished_cap=10),
        lambda: replace(_POOLED, coverage_fold="gate_x_cov"),
        lambda: replace(
            _POOLED,
            frontier_credit="neutral",
            frontier_unprepared_credit=None,
        ),
        lambda: RootCalcConfig(past_book_finished_cap=None),
        lambda: RootCalcConfig(past_book_replies="uniform"),
        lambda: sign_test.pooled_config(-1),
        lambda: sign_test.pooled_config(math.inf),
    ],
    ids=[
        "unknown", "sums", "gate_x_cov", "neutral", "no-cap", "inert-cap", "negative",
        "infinite",
    ],
)
def test_past_book_replies_rejects_what_it_cannot_score(build):
    with pytest.raises(ValueError, match="past_book_"):
        build()


def test_pooled_scores_every_observation_past_the_book_together():
    """By hand: 6 games met 5...d5, 2 met 5...Nc5 (one move each, quality 0.5), 4 ended
    at 5.Bd3. No reply has a continuation, so the last factor is 1."""
    calc, book_end = _past_book_calc(
        (["d5", "O-O"], 6, 1.0), (["Nc5", "O-O"], 2, 0.5), ([], 4, 1.0)
    )
    good, bad = 6 + 2 * 0.5 + 4 + 1, 2 * 0.5 + 2
    total = good + bad
    bound = good / total - math.sqrt(good * bad / (total**2 * (total + 1)))
    assert calc._calc(book_end)[0] == pytest.approx(bound * (1 - math.exp(-12)))


def test_pooled_equals_uniform_for_one_reply_and_where_the_book_lists_replies():
    one_reply = (["d5", "O-O", "Be7", "Re1"], 5, 0.9)
    pooled, book_end = _past_book_calc(one_reply)
    uniform, _ = _past_book_calc(one_reply, config=_UNIFORM)
    assert pooled._calc(book_end)[0] == pytest.approx(uniform._calc(book_end)[0])

    # A second reply moves this position and the rows above it, in the score only.
    games = (one_reply, (["Nc5", "O-O"], 1, 1.0))
    pooled, _ = _past_book_calc(*games)
    uniform, _ = _past_book_calc(*games, config=_UNIFORM)
    start = _normalized(sign_test._path(["e4"])[0][-1])
    for fen in (book_end, start):
        assert pooled._calc(fen)[0] > uniform._calc(fen)[0]
        assert pooled._calc(fen)[1:] == uniform._calc(fen)[1:]
        assert pooled._calc(fen, True) == uniform._calc(fen, True)


@pytest.mark.parametrize("earlier", [1, 10, 40])
def test_pooled_new_reply_past_the_book_never_lowers_a_row(earlier):
    """The case uniform gets wrong: 92.2 to 54.8 at 40 earlier games."""
    series = sign_test.past_book_series("new reply", earlier, 4, _POOLED)
    for row in sign_test.PAST_BOOK_ROWS:
        assert all(b[row] > a[row] for a, b in pairwise(series)), row


@pytest.mark.parametrize(("config", "cost"), [(_POOLED, 9.4), (_UNCAPPED, 3.0)])
def test_pooled_playing_further_costs_the_finished_line_once(config, cost):
    """KNOWN LIMIT: a finished line keeps full credit until someone plays past it. A lower
    cap on finished games makes that first game cost more."""
    series = sign_test.past_book_series("same line, further", 40, 4, config)
    first, *later = [b[_BOOK_END] - a[_BOOK_END] for a, b in pairwise(series)]
    assert first == pytest.approx(-cost, abs=0.1)  # uniform: -33.7
    assert all(step > 0 for step in later)


def test_pooled_thinly_practised_continuations_still_cost_a_little():
    """KNOWN LIMIT: pooling covers the moves right after the book, not what follows."""
    series = sign_test.past_book_series("new reply, both further", 40, 4, _POOLED)
    falls = [a[_BOOK_END] - b[_BOOK_END] for a, b in pairwise(series)]
    assert 0.3 < max(falls) < 1.0  # uniform: 39.0


@pytest.mark.parametrize("earlier", [2, 10, 40])
def test_pooled_mistakes_past_the_book_still_lower_rows(earlier):
    series = sign_test.past_book_series("new reply, played badly", earlier, 4, _POOLED)
    for row in sign_test.PAST_BOOK_ROWS:
        assert all(b[row] < a[row] for a, b in pairwise(series)), row


def test_pooled_first_mistake_after_a_single_game_raises_the_book_end():
    """KNOWN LIMIT: with one earlier game the readiness ramp opens faster than the bad
    game lowers the mastery."""
    series = sign_test.past_book_series("new reply, played badly", 1, 2, _POOLED)
    start, first, second = (point[_BOOK_END] for point in series)
    assert start < first < start + 5
    assert second < first


@pytest.mark.parametrize("earlier", [10, 40])
def test_pooled_ignores_another_move_played_badly_by_another_move_order(earlier):
    """5...Be7 reaches a position where 20 games by another move order played 6.h4 badly.
    Perfect games that play 6.O-O there score as if those games did not exist."""
    series = sign_test.past_book_series("bad by another order", earlier, 10, _POOLED)
    assert all(b[_BOOK_END] > a[_BOOK_END] for a, b in pairwise(series))
    clean, book_end = _past_book_calc(
        (["d5", "O-O"], earlier, 1.0), (["Be7", "O-O"], 10, 1.0)
    )
    assert series[10][_BOOK_END] == pytest.approx(100 * clean._calc(book_end)[0])


def test_pooled_counts_the_same_move_by_its_share_of_the_games():
    """KNOWN LIMIT: if the other move order's bad games played the same move, perfect
    games count at that move's average. Rare: the same move nearly always gets the same
    grade."""
    for earlier, floor in ((10, 69.0), (40, 90.0)):  # all its observations: 38.6, 66.3
        start, first, *_, last = (
            point[_BOOK_END]
            for point in sign_test.past_book_series(
                "same move, bad by order", earlier, 10, _POOLED
            )
        )
        assert floor < first < start
        assert last < first - 5


@pytest.mark.parametrize("last_move_fails", [False, True])
def test_pooled_ignores_games_that_ended_on_a_bad_move(last_move_fails):
    """20 drills failed on 5.Ng5 say nothing good about what comes after it.

    KNOWN LIMIT: a drill with a limit below 50 cp can fail on a move that passes here.
    Its games still count as clean finishes, as in the ``False`` case."""
    sans = [*sign_test.BOOK_END_SANS[:-1], "Ng5"]
    fens, _ = sign_test._path(sans)
    scores = {}
    for config in (_POOLED, _UNIFORM):
        overlay = EvidenceOverlay(1, "white")
        if last_move_fails:
            sign_test._lay_failed_last(overlay, sans, 20, "drill")
        else:
            sign_test._lay(overlay, sans, 20, "drill")
        sign_test._lay(overlay, [*sans, "Nxg5", "d4"], 1, "game", 0.2)
        if last_move_fails:  # the same move, so the same verdict in the later game
            edge = overlay.edges[fens[-2], fens[-1]]
            edge.live_passes, edge.live_fails = 0, edge.live_attempts
        calc = _SharedCalculator(
            "white", get_opening_graph(), overlay, sign_test._roots_for([fens[-1]]),
            config, sign_test.NOW, seeds=[fens[0]],
        )
        scores[config] = calc._calc(_normalized(fens[-1]))[0]
    assert scores[_UNIFORM] == pytest.approx(0.06, abs=0.001)
    if last_move_fails:
        assert scores[_POOLED] == pytest.approx(scores[_UNIFORM])
    else:
        assert scores[_POOLED] > 0.6  # g-drill-fail-finish


@pytest.mark.parametrize(("quality", "counts"), [(0.2, False), (1.0, True)])
def test_pooled_judges_an_ungraded_last_move_by_its_quality(quality, counts):
    """A move graded only by shared analysis has a quality but no pass or fail."""
    sans = [*sign_test.BOOK_END_SANS[:-1], "Ng5"]
    fens, _ = sign_test._path(sans)
    overlay = EvidenceOverlay(1, "white")
    sign_test._lay(overlay, sans[:-1], 20, "drill")
    sign_test._lay(overlay, sans, 20, "drill", quality)
    last = overlay.edges[fens[-2], fens[-1]]
    last.live_attempts = last.live_passes = 0
    calc = _SharedCalculator(
        "white", get_opening_graph(), overlay, sign_test._roots_for([fens[-1]]),
        _POOLED, sign_test.NOW, seeds=[fens[0]],
    )
    clean = 20 if counts else 0
    assert calc._clean_finishes(_normalized(fens[-1])) == (clean, clean)


def test_pooled_caps_what_finished_games_can_hide():
    """40 games that ended at 5.Bd3, then ten bad ones past it."""
    capped, uncapped = (
        sign_test.past_book_series("finished, then badly", 40, 10, config)[1:]
        for config in (_POOLED, _UNCAPPED)
    )
    assert capped[0][_BOOK_END] == pytest.approx(69.7, abs=0.1)  # uncapped: 90.0
    assert capped[-1][_BOOK_END] == pytest.approx(46.4, abs=0.1)
    assert uncapped[-1][_BOOK_END] == pytest.approx(75.8, abs=0.1)
    assert all(b[_BOOK_END] < a[_BOOK_END] for a, b in pairwise(capped))


def test_pooled_keeps_finished_games_when_a_reply_was_never_answered():
    """The opponent's last move is not evidence against the user's finished line."""
    calc, book_end = _past_book_calc(([], 10, 1.0), (["Nc5"], 1, 1.0))
    assert calc._calc(book_end)[0] > 0.7
    # With nothing but unanswered replies there is no evidence to credit.
    calc, book_end = _past_book_calc((["Nc5"], 1, 1.0))
    assert calc._calc(book_end)[0] == 0.0


def test_pooled_refuses_traversed_edges_without_sessions():
    calc, book_end = _past_book_calc((["d5", "O-O"], 2, 1.0))
    for edge in calc._overlay_edges.values():
        edge.session_ids = set()
    with pytest.raises(ValueError, match="needs session_ids"):
        calc._calc(book_end)


def test_pooled_refuses_quality_that_is_missing_from_the_moves():
    """Edges rebuilt from stored rows carry none; reading them as unplayed would be wrong."""
    calc, book_end = _past_book_calc((["d5", "O-O"], 2, 1.0))
    for edge in calc._overlay_edges.values():
        edge.quality_sum, edge.quality_count = 0.0, 0
    with pytest.raises(ValueError, match="quality observation"):
        calc._calc(book_end)
