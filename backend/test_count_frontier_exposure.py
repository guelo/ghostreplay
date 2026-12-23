"""Frontier exposure counts over small synthetic overlays (g-frontier-exposure)."""

from collections import Counter
from datetime import datetime, timezone

import chess

import scripts.calibrate_opening_scores_v2 as cal
import scripts.count_frontier_exposure as exposure_script
from app.fen import normalize_fen
from app.opening_evidence import EdgeEvidence, EvidenceOverlay, NodeEvidence
from scripts.count_frontier_exposure import Exposure
from test_calibrate_opening_scores import _bsi_artifact, _graph, _root, _roots

AS_OF = datetime(2026, 9, 19, tzinfo=timezone.utc)

START = normalize_fen(chess.Board().fen())
BOOK = [
    ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"],
    ["e2e4", "c7c5", "g1f3"],
    ["e2e4", "c7c6", "d2d4"],
    ["d2d4", "d7d5", "c2c4"],
    ["g1f3"],
]


def _play(overlay: EvidenceOverlay, moves: list[str], attempts: int) -> None:
    """White practised this line ``attempts`` times, always correctly."""
    board = chess.Board()
    for uci in moves:
        before, white = normalize_fen(board.fen()), board.turn == chess.WHITE
        board.push_uci(uci)
        after = normalize_fen(board.fen())
        edge = overlay.edges.setdefault((before, after), EdgeEvidence(before, after, uci))
        edge.traversal_count += attempts
        sessions = {f"{'-'.join(moves)}#{i}" for i in range(attempts)}
        edge.session_ids |= sessions
        if white:
            edge.live_attempts += attempts
            edge.live_passes += attempts
            node = overlay.nodes.setdefault(before, NodeEvidence(before))
            node.live_attempts += attempts
            node.live_passes += attempts
            node.quality_count += attempts
            node.quality_sum += attempts
            node.session_ids |= sessions


def _fail(overlay: EvidenceOverlay, *moves: str) -> None:
    """White reached this position once and got it wrong, so no move there is prepared."""
    board = chess.Board()
    for uci in moves:
        board.push_uci(uci)
    fen = normalize_fen(board.fen())
    overlay.nodes[fen] = NodeEvidence(
        fen, live_attempts=1, live_fails=1, quality_count=1, session_ids={"failed"}
    )


def _count(overlay: EvidenceOverlay) -> Exposure:
    return exposure_script.count_overlay(
        "white", _graph(BOOK), overlay, _roots(_root(START, "Start")), as_of=AS_OF
    )


def _row(output: str, label: str) -> list[str]:
    [line] = [line for line in output.splitlines() if line.strip().startswith(label)]
    return line.split(label)[1].split()


def test_counts_prepared_children_credit_classes_and_weight_share():
    # Start has three prepared moves, weighted attempts + 1:
    #   e4 (5/10)  two of three replies met -> partial
    #   d4 (3/10)  its only reply never met -> 0
    #   Nf3 (2/10) book ends there          -> 1, no replies
    # 1.e4 e5 has one prepared move, whose only reply was never met -> 0.
    # 1.e4 c5 was failed, so it is scored with nothing prepared.
    overlay = EvidenceOverlay(1, "white")
    _play(overlay, ["e2e4", "e7e5", "g1f3"], 4)
    _play(overlay, ["d2d4"], 2)
    _play(overlay, ["g1f3"], 1)
    _fail(overlay, "e2e4", "c7c5")
    result = _count(overlay)

    assert result.prepared_counts == {3: 1, 1: 1, 0: 1}
    assert result.edge_credit == {
        exposure_script.PARTIAL: 1,
        exposure_script.ZERO: 2,
        exposure_script.FULL_NO_REPLIES: 1,
    }
    # 1+: (0.8 + 1.0) over the two positions with a prepared move. 2+: 0.8 over Start alone.
    output = exposure_script.render([result])
    assert _row(output, "1+ prepared children") == ["90.0%", "(n=2)"]
    assert _row(output, "2+ prepared children") == ["80.0%", "(n=1)"]


def test_every_reply_met_is_full_credit():
    overlay = EvidenceOverlay(1, "white")
    _play(overlay, ["e2e4"], 1)
    for reply in ("e7e5", "c7c5", "c7c6"):
        _fail(overlay, "e2e4", reply)
    result = _count(overlay)

    assert result.edge_credit == {exposure_script.FULL: 1}
    assert result.uncredited_weight == 0.0


def test_equal_pair_mean_ignores_pair_size_and_pairs_without_the_shape():
    large = Exposure(Counter({2: 9}), uncredited_weight=0.9, uncredited_weight_multi=0.9)
    small = Exposure(Counter({2: 1}), uncredited_weight=0.5, uncredited_weight_multi=0.5)
    without = Exposure(Counter({0: 5}))
    output = exposure_script.render([large, small, without])

    assert "over 3 user/color pairs" in output
    assert _row(output, "2+ prepared children") == ["14.0%", "(n=10)"]
    assert output.count("30.0%  (2 of 3 pairs)") == 2


def test_no_prepared_moves_renders_without_a_share():
    assert "n/a" in exposure_script.render([Exposure(Counter({0: 1}))])


def _wire(monkeypatch, tmp_path):
    graph, roots, artifact, provenance, _, _ = _bsi_artifact(tmp_path)
    monkeypatch.setattr(exposure_script, "get_opening_graph", lambda: graph)
    monkeypatch.setattr(exposure_script, "get_opening_roots", lambda: roots)
    monkeypatch.setattr(cal, "COHORT_PROVENANCE_PATH", provenance)
    # The test temp dir may sit inside a checkout, which the path rule refuses.
    monkeypatch.setattr(cal, "_refuse_repo_interior_path", lambda path, *, option: path)
    return artifact


def test_cli_prints_only_pooled_aggregates_and_writes_nothing(monkeypatch, tmp_path, capsys):
    artifact = _wire(monkeypatch, tmp_path)
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}

    assert exposure_script.main(["--artifact", str(artifact)]) == 0

    out = capsys.readouterr().out
    # The one white pair prepared 1.e4; the three black pairs have no book move to prepare.
    # Dropping a pair or scoring one as the wrong color changes these counts.
    assert "over 4 user/color pairs" in out
    assert "(n=4)" in out.splitlines()[2]
    assert out.splitlines()[3].split() == ["0", "3", "75.0%"]
    assert out.splitlines()[4].split() == ["1", "1", "25.0%"]
    assert [line[:2] for line in out.splitlines() if line[:1].isdigit()] == ["1.", "2.", "3."]
    for private in ("pair-", "subject-", "fp-", str(tmp_path), "score="):
        assert private not in out
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before


def test_cli_refuses_a_mismatched_artifact_without_echoing_it(monkeypatch, tmp_path, capsys):
    artifact = _wire(monkeypatch, tmp_path)
    artifact.write_bytes(artifact.read_bytes().replace(b'"fp-2"', b'"fp-9"'))

    assert exposure_script.main(["--artifact", str(artifact)]) == 4

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ArtifactIntegrityError" in captured.err
    assert str(artifact) not in captured.err


def test_cli_refuses_a_path_inside_the_repository(capsys):
    inside = cal.COHORT_PROVENANCE_PATH

    assert exposure_script.main(["--artifact", str(inside)]) == 2
    assert str(inside) not in capsys.readouterr().err


def test_cli_refusal_covers_worktrees_that_could_not_be_listed(monkeypatch, capsys):
    def unavailable():
        raise cal.CaptureGovernanceError("git unavailable")

    monkeypatch.setattr(cal, "_forbidden_root_identities", unavailable)

    assert exposure_script.main(["--artifact", "/private/store/cohort.json"]) == 2
    assert "could not be checked" in capsys.readouterr().err
