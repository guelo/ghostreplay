"""Behavior of the stage 3 comparison. No engine, weights, Stockfish or real cache."""

import json
import math
import random
from types import SimpleNamespace

import chess
import pytest

from scripts import probe_maia3 as probe
from scripts import probe_maia3_two_curves as two

BETA = -0.0006
NOW, CANDIDATE = (two.CURVES[name].name for name in ("now", "candidate"))


class FakeResults:
    """A bot at Elo e plays like a human rated e + offset[setting][e]."""

    def __init__(self, **offsets):
        self.offsets = {CANDIDATE: offsets["candidate"], NOW: offsets["now"]}

    @staticmethod
    def base(position):
        return 20 + 80 * random.Random(position.key).random()

    def loss(self, position, move):
        return self.base(position) * math.exp(BETA * position.band)

    def losses(self, position, setting, elo, k):
        rated = elo + self.offsets[setting].get(elo, 0)
        noise = random.Random(f"{position.key}:{setting}")
        return [self.base(position) * math.exp(BETA * rated) * noise.lognormvariate(0, .02) for _ in range(k)]


def synthetic(per_band=60):
    return {band: [probe.Position("natural", (f"n{band}", str(i)), band, "human", mover=i // 2)
                   for i in range(per_band)] for band in two.BANDS}


@pytest.fixture
def small_statistics(monkeypatch):
    monkeypatch.setattr(probe, "BOOTSTRAP_RESAMPLES", 200)
    monkeypatch.setattr(probe, "LADDER_RESAMPLES", 200)
    monkeypatch.setattr(probe, "H1_PER_BAND", 1)
    monkeypatch.setattr(probe, "LADDER_PER_BAND", 2)
    monkeypatch.setattr(probe, "K_H1", 5)
    monkeypatch.setattr(two.levels, "RESAMPLES", 200)


def test_offsets_and_their_change_are_paired_and_signed(small_statistics):
    results = FakeResults(now={1300: 50, 2000: -100, 800: 40}, candidate={1300: 190, 2000: 0, 800: -60})
    found = two.compare_offsets(results, synthetic())
    bands = found["bands"]
    assert bands[1300]["e_now"]["value"] == pytest.approx(50, abs=15)
    assert bands[1300]["e_change"]["value"] == pytest.approx(140, abs=20)
    assert bands[2000]["e_change"]["value"] == pytest.approx(100, abs=20)  # stronger
    low, high = bands[1300]["e_change"]["interval"]
    # Paired: the positions' own difficulty, which varies fivefold, cancels.
    assert low < bands[1300]["e_change"]["value"] < high and high - low < 40
    # 1300 goes from 50 to 190 away and 2000 from 100 to 0, over seven bands.
    distance = found["distance"]
    assert distance["square_change"]["value"] == pytest.approx((190**2 - 50**2 - 100**2) / 7, rel=.2)
    assert distance["rms"]["candidate"] == pytest.approx(math.sqrt(190**2 / 7), rel=.1)
    assert distance["mean_abs"]["now"] == pytest.approx(150 / 7, rel=.2)
    assert "clearly farther" in distance["reading"]


def test_a_shift_from_too_weak_to_too_strong_is_not_a_change_in_distance(small_statistics):
    found = two.compare_offsets(FakeResults(now={1300: -80, 2000: -80}, candidate={1300: 80, 2000: 80}), synthetic())
    low, high = found["distance"]["square_change"]["interval"]
    assert low < 0 < high and "no clear difference" in found["distance"]["reading"]
    assert found["bands"][1300]["e_change"]["interval"][0] > 100  # though both bands clearly moved
    nearer = two.compare_offsets(FakeResults(now={1300: 150}, candidate={1300: 20}), synthetic())
    assert "clearly closer" in nearer["distance"]["reading"]


def test_level_800_is_reported_but_does_not_move_the_rules_seven_bands(small_statistics):
    natural = synthetic()
    offsets = dict(now={1300: 50}, candidate={1300: 100})
    calm = two.compare_offsets(FakeResults(**offsets), natural)
    wild = two.compare_offsets(FakeResults(now=offsets["now"], candidate={1300: 100, 800: -900}), natural)
    assert wild["beta"]["value"] == calm["beta"]["value"]
    assert wild["distance"] == calm["distance"]
    assert wild["distance_with_800"]["square_change"]["value"] > calm["distance_with_800"]["square_change"]["value"] + 9e4


def test_the_human_slope_ignores_level_800(small_statistics, monkeypatch):
    natural = synthetic()
    results = FakeResults(now={}, candidate={})
    slope = two.compare_offsets(results, natural)["beta"]["value"]
    usual = FakeResults.loss
    monkeypatch.setattr(FakeResults, "loss", lambda self, p, move: usual(self, p, move) * (3 if p.band == 800 else 1))
    found = two.compare_offsets(results, natural)
    assert found["beta"]["value"] == slope
    assert found["bands"][800]["e_now"]["value"] > 1000  # 800-rated humans who lose three times as much


def test_curves_share_moves_only_where_they_are_the_same_bot():
    assert [band for band in two.BANDS if two.setting_at("now", band) == CANDIDATE] == [600, 2600]
    assert all(two.setting_at("candidate", band) == CANDIDATE for band in two.BANDS)
    assert two.setting_at("now", 800) == NOW


@pytest.mark.parametrize("interval,words", [
    ((3, 40), "clearly farther"), ((-40, -3), "clearly closer"), ((-10, 40), "no clear difference")])
def test_an_interval_that_holds_zero_is_not_read_as_equal(interval, words):
    assert words in two.reading({"value": 1, "interval": interval})


def legal_positions(count, seed):
    """Distinct boards after six random plies, each with a legal human move."""
    rng = random.Random(seed)
    out = {}
    while len(out) < count:
        board = chess.Board()
        moves = []
        for _ in range(7):
            moves.append(rng.choice(sorted(m.uci() for m in board.legal_moves)))
            board.push_uci(moves[-1])
        if not board.is_game_over():
            out[" ".join(moves[:6])] = (tuple(moves[:6]), moves[6])
    return list(out.values())


EARLIER_URL, NEW_URL = "month-2025-10", "month-2026-11"


@pytest.fixture
def pools(tmp_path, monkeypatch):
    """Two fit fixtures, a spent validation fixture and the two new ones, all disjoint."""
    supply = iter(legal_positions(300, seed=5))
    monkeypatch.setattr(probe, "NATURAL_PER_BAND", 3)
    monkeypatch.setattr(two, "COMPARISON_PER_BAND", 5)

    def write(name, bands, url, excluded, opening=0, per_band=3):
        path = tmp_path / name
        rows = [probe.Position("natural", moves, band, human, mover=i)
                for band in bands for i, (moves, human) in enumerate(next(supply) for _ in range(per_band))]
        rows += [probe.Position("opening", next(supply)[0], label=str(i)) for i in range(opening)]
        header = {"schema": 2, "source_url": url, "natural_filters": {"bands": list(bands)},
                  "excluded_fixtures": [{"file": p.name, "sha256": probe.fixture_digest(p)} for p in excluded]}
        probe.write_fixture(path, header, rows)
        return path

    fit = write("fit.json", (1500,), EARLIER_URL, [])
    extra = write("extra.json", (1300,), EARLIER_URL, [])
    spent = write("spent.json", (1500,), "month-2026-10", [fit, extra])
    earlier = [fit, extra, spent]
    new = write("new.json", two.RULE_BANDS, NEW_URL, earlier, opening=2)
    comparison = write("comparison.json", two.COMPARISON_BANDS, NEW_URL, [*earlier, new], per_band=5)
    for name, path in (("FIXTURE_PATH", fit), ("FIT_EXTRA_PATH", extra), ("VALIDATION_PATH", spent)):
        monkeypatch.setattr(probe, name, path)
    return SimpleNamespace(write=write, earlier=earlier, spent=spent, new=new, comparison=comparison,
                           cache=tmp_path / "cache.sqlite3")


def arguments(stage, pools, **changes):
    paths = {"validation": pools.new, "comparison": pools.comparison, **changes}
    return [stage, "--validation-fixture", str(paths["validation"]), "--comparison-fixture", str(paths["comparison"]),
            "--cache", str(pools.cache)]


def load(pools, **changes):
    return two.load_pools(two.parse_args(arguments("play", pools, **changes)))


def test_the_rule_and_the_comparison_get_their_own_positions(pools):
    natural, compared, opening, used = load(pools)
    assert tuple(natural) == two.RULE_BANDS and {len(rows) for rows in natural.values()} == {3}
    assert tuple(compared) == two.BANDS
    assert {band: len(rows) for band, rows in compared.items()} == {
        600: 3, 800: 5, 1100: 5, 1300: 5, 1500: 5, 2000: 5, 2300: 5, 2600: 3}
    assert compared[600] == natural[600] and not set(compared[1300]) & set(natural[1300])
    assert len(opening) == 2 and len(used) == 5


@pytest.mark.parametrize("which,change,message", [
    ("validation", dict(excluded=2), "was not built with .*spent.json"),
    ("validation", dict(opening=0), "no opening positions"),
    ("validation", dict(bands=(600, 1100, 1500, 2000, 2600)), "has bands"),
    ("validation", dict(per_band=5), "has 5 positions in band 600, not 3"),
    ("comparison", dict(per_band=3), "has 3 positions in band 800, not 5"),
    ("comparison", dict(excluded=3), "was not built with .*new.json"),
    ("comparison", dict(bands=(800,)), "has bands"),
    ("comparison", dict(url="month-2026-12"), "different Lichess months"),
])
def test_a_mismatched_new_pool_is_refused(pools, which, change, message):
    base = (dict(bands=two.RULE_BANDS, excluded=3, opening=2, url=NEW_URL, per_band=3) if which == "validation"
            else dict(bands=two.COMPARISON_BANDS, excluded=4, opening=0, url=NEW_URL, per_band=5))
    made = {**base, **change}
    path = pools.write("bad.json", made["bands"], made["url"], [*pools.earlier, pools.new][: made["excluded"]],
                       made["opening"], made["per_band"])
    with pytest.raises(probe.FixtureError, match=message):
        load(pools, **{which: path})


def test_the_spent_pool_and_an_earlier_month_are_refused(pools):
    with pytest.raises(probe.FixtureError):
        load(pools, validation=pools.spent)
    # --build-pool's default URL is the fit month, so a forgotten --source-url looks like this.
    old = pools.write("old.json", two.RULE_BANDS, EARLIER_URL, pools.earlier, opening=2)
    comparison = pools.write("old-comparison.json", two.COMPARISON_BANDS, EARLIER_URL, [*pools.earlier, old],
                             per_band=5)
    with pytest.raises(probe.FixtureError, match="an earlier fixture used"):
        load(pools, validation=old, comparison=comparison)


def fake_run(monkeypatch):
    """Play and score a plan as run_plan would, with random legal moves and scores."""
    planned = []

    def run_plan(args, tasks, what):
        planned.extend(tasks)
        cache = probe.ProbeCache(args.cache)
        rng = random.Random(3)
        legal = {t.pos.key: sorted(m.uci() for m in t.pos.board().legal_moves) for t in tasks}
        cache.add_moves(args.model, [(*t.key, rng.choice(legal[t.pos.key]), 1.0) for t in tasks])
        rows = []
        for p in probe.natural_positions(tasks):
            rows.append(("Stockfish 19", probe.SF_DEPTH, p.key, "", 50, legal[p.key][0]))
            # Every move is scored here, so a missing score can only mean a missing engine move.
            rows += [("Stockfish 19", probe.SF_DEPTH, p.key, m, 100 if m == legal[p.key][0] else -rng.randint(0, 600), None)
                     for m in legal[p.key]]
        cache.add_evals(rows)
        cache.close()

    monkeypatch.setattr(probe, "run_plan", run_plan)
    return planned


def test_the_plan_plays_exactly_what_the_report_needs(pools, small_statistics, monkeypatch, tmp_path, capsys):
    planned = fake_run(monkeypatch)
    assert two.main(arguments("play", pools)) == 0
    assert len({t.key for t in planned}) == len(planned)
    drawn = {(t.setting, t.elo, t.pos.band) for t in planned if t.pos.band in (800, 1300) and t.elo == t.pos.band}
    assert {(CANDIDATE, 800, 800), (NOW, 800, 800), (CANDIDATE, 1300, 1300), (NOW, 1300, 1300)} <= drawn
    # The rule's own plan is all there, and the comparison only adds the two curves elsewhere.
    natural, compared, opening, _pools = load(pools)
    rule = {t.key for t in probe.plan_validation_tasks(natural, opening, two.CURVES["candidate"])}
    assert rule <= {t.key for t in planned}
    added = [t for t in planned if t.key not in rule]
    assert len(added) == 6 * 5 * 2 * probe.K_H2
    assert {t.setting for t in added} == {NOW, CANDIDATE}
    assert {t.elo for t in planned if t.pos.band == 800} == {800}

    out = tmp_path / "report.json"
    assert two.main([*arguments("report", pools), "--sf-workers", "1", "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "## Flatness rule (approved 2026-11-22)" in text and "Next to the rule" in text
    report = json.loads(out.read_text())
    rule, offsets = report["rule"], report["comparison"]["offsets"]
    assert rule["curve"] == report["run"]["curves"]["candidate"]
    # The rule reads its own seven bands and sizes, whatever the comparison holds.
    assert {int(band): row["n"] for band, row in rule["bands"].items()} == dict.fromkeys(two.RULE_BANDS, 3)
    assert {band: row["n"] for band, row in offsets["bands"].items()} == {
        str(band): len(rows) for band, rows in compared.items()}
    assert offsets["bands"]["600"]["mean_loss"]["human"] == pytest.approx(rule["bands"]["600"]["h"])
    assert offsets["bands"]["600"]["mean_loss"]["candidate"] == pytest.approx(rule["bands"]["600"]["m_curve"])
    assert offsets["bands"]["2600"]["e_change"]["interval"] == [0, 0]
    assert sorted(map(int, report["comparison"]["blunders"])) == list(two.BANDS)
    assert len(report["run"]["fixtures"]) == 5
    # Each curve's blunders come from its own moves, except where the two are one bot.
    arms = {band: row["arms"] for band, row in report["comparison"]["blunders"].items()}
    assert arms["600"]["now"] == arms["600"]["candidate"]
    assert any(arms[band]["now"] != arms[band]["candidate"] for band in ("800", "1100", "1300", "1500"))


def test_the_report_refuses_a_missing_cache(pools):
    with pytest.raises(SystemExit):
        two.main(arguments("report", pools))
    assert not pools.cache.exists()
