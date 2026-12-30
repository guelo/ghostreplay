"""Behavior of the all-level blunder tables. No engine, weights or real cache."""

import math
import sqlite3
from types import SimpleNamespace

import pytest

from scripts import probe_maia3 as probe
from scripts import probe_maia3_levels as levels

CURVE = levels.curve_setting()
POOL = SimpleNamespace(map=lambda f, jobs, chunksize: map(f, jobs))


def position(*moves, human, mover=0):
    return probe.Position("natural", moves, 600, human, None, mover)


def cache_file(tmp_path, moves=(), evals=()):
    path = tmp_path / "cache.sqlite3"
    cache = probe.ProbeCache(path)
    cache.add_moves(levels.MODEL, [(p.key, s, e, k, m, 1.0) for p, s, e, k, m in moves])
    cache.add_evals([("Stockfish 19", probe.SF_DEPTH, p.key, m, cp, "") for p, m, cp in evals])
    cache.db.commit()
    cache.close()
    return path


def results(path):
    cache = levels.StoredCache(path)
    try:
        return probe.Results(cache, levels.MODEL, "Stockfish 19")
    finally:
        cache.close()


def test_errors_use_the_movers_scores_one_vote_per_playable_board(tmp_path):
    # Black to move after 1.f3: g7g5 is fine for Black, e7e5 is scored as losing here.
    good = position("f2f3", human="g7g5", mover=1)
    lost = position("e2e4", human="e7e5", mover=2)
    draws = ["e7e5", "g7g5", "g7g5", "g7g5", "g7g5"]
    path = cache_file(
        tmp_path,
        moves=[(good, CURVE, 600, k, m) for k, m in enumerate(draws)]
        + [(lost, CURVE, 600, k, "e7e5") for k in range(5)],
        evals=[(good, "", -100), (good, "e7e5", -300), (good, "g7g5", -299),
               (lost, "", -101), (lost, "e7e5", -900)],
    )
    sample = levels.sample_of(
        results(path), [good, lost], {"human": None, "now": (CURVE, 600, 5)}, POOL)
    assert sample.columns["playable"] == [1.0, 0.0]
    assert sample.columns[("human", "decisive")] == [0.0, 0.0]
    assert sample.columns[("now", "decisive")] == [0.2, 0.0]


def test_mate_in_one_is_found_on_the_board(tmp_path):
    # 1.f3 e5 2.g4 allows Qh4#, whatever the stored score says.
    p = position("f2f3", "e7e5", human="g2g4")
    path = cache_file(tmp_path, evals=[(p, "", 0), (p, "g2g4", 0)])
    sample = levels.sample_of(results(path), [p], {"human": None}, POOL)
    assert sample.columns[("human", "mate1")] == [1.0]
    assert sample.columns[("human", "decisive")] == [0.0]


def test_a_lichess_game_that_went_on_after_a_third_repetition_is_counted():
    there_and_back = ("g1f3", "g8f6", "f3g1", "f6g8")
    moves = (*there_and_back * 2, "f2f3", "e7e5")  # the start position occurred three times
    playable, found = levels.move_errors((moves, 0, {"g2g4": -1000, "e2e4": 0}))
    assert playable
    assert (found["g2g4"]["mate1"], found["e2e4"]["mate1"]) == (1, 0)


@pytest.mark.parametrize("stored", ["", "e7e5"])
def test_a_missing_score_stops_the_run(tmp_path, stored):
    p = position("e2e4", human="e7e5")
    path = cache_file(tmp_path, evals=[(p, stored, 0)])
    with pytest.raises(LookupError, match="no stored score"):
        levels.sample_of(results(path), [p], {"human": None}, POOL)


def test_the_cache_is_read_only(tmp_path):
    cache = levels.StoredCache(cache_file(tmp_path))
    with pytest.raises(sqlite3.OperationalError):
        cache.db.execute("DELETE FROM evals")
    cache.close()


def test_rates_are_per_playable_board_and_paired():
    # 40 players; the bot errs on exactly the boards where the human does, and on no unplayable one.
    playable = [1.0] * 30 + [0.0] * 10
    bad = [1.0] * 6 + [0.0] * 34
    columns = {"playable": playable}
    columns.update({(arm, m): list(bad) for arm in ("human", "now") for m in levels.METRICS})
    sample = probe.BandSample(columns, list(range(40)))
    report = levels.rates({600: sample}, [("now", "human")], "seed", families=7)
    human = report["arms"]["human"]["decisive"]
    assert report["playable"] == 30
    assert human["value"] == pytest.approx(0.2)
    assert human["interval"][0] < 0.2 < human["interval"][1]
    assert report["differences"]["now - human"]["decisive"]["adjusted"] == (0.0, 0.0)


def test_equivalent_level_reads_the_top_move_curve():
    columns = {("T0", elo): [float(2600 - elo)] * 4 for elo in probe.GRID}
    columns[("now", 1800)] = [1150.0] * 4
    columns[("now", 600)] = [5000.0] * 4
    found = levels.equivalents({600: probe.BandSample(columns, [0, 1, 2, 3])})["now"]
    assert found[1800]["value"] == pytest.approx(1450)
    assert found[1800]["interval"] == pytest.approx((1450, 1450))
    assert found[600]["value"] == -math.inf
