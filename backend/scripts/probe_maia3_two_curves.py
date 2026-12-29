"""The evener candidate curve and today's curve against Lichess blitz players of each rating.

Stage 3 of g-bot-level-spacing. Run from backend with python -m scripts.probe_maia3_two_curves.

R1-R4 (approved 2026-11-22) are applied to the candidate by probe_maia3's own code, unchanged.
R1 compares it only with T=1, so a pass does not mean "as human-like as now". Next to the
rule, and never part of it, this script reports:

* today's curve on the same positions: each band's offset from its label under both curves,
  and whether the candidate is farther from its labels;
* level 800, the level warmed most, which none of the rule's seven bands checks;
* blunders of humans and both curves on the same boards, counted as in probe_maia3_levels.

The rule keeps its 1,000 positions per band. The comparison uses 4,000 others in each band
where the curves differ: on November's data 1,000 found an 80 Elo difference in only about a
third of simulated pools. At 600 and 2600 the curves are the same bot, so the rule's
positions do. Distances are compared squared: humans' noise is shared by both curves and
cancels, while an interval for the mean absolute distance missed the truth half the time.

Both fixtures are new and come from one Lichess month that no earlier fixture used. Build the
rule's fixture first, then the comparison's from the same local dump prefix:

    zstd -dc MONTH.pgn.zst | python scripts/probe_maia3.py --build-pool - \\
        --bands 600,1100,1300,1500,2000,2300,2600 --pools natural,opening \\
        --seed 20261229 --source-url <URL> --cache DIR/cache.sqlite3 --fixture DIR/validation.json \\
        --exclude-fixture scripts/fixtures/maia3_probe_positions.json \\
        --exclude-fixture scripts/fixtures/maia3_probe_fit_extra.json \\
        --exclude-fixture scripts/fixtures/maia3_probe_validation.json
    zstd -dc MONTH.pgn.zst | python scripts/probe_maia3.py --build-pool - \\
        --bands 800,1100,1300,1500,2000,2300 --pools natural --per-band 4000 \\
        --seed 20261230 --fixture DIR/comparison.json \\
        (the same URL, cache and exclusions) --exclude-fixture DIR/validation.json

Then, with an engine python and MAIA3_WEIGHTS_DIR set, play (resumable) and report:

    python -m scripts.probe_maia3_two_curves play --pilot --validation-fixture DIR/validation.json \\
        --comparison-fixture DIR/comparison.json --cache DIR/cache.sqlite3    # projected wall clock
    ... play ...                                                        # the same, without --pilot
    ... report --json DIR/report.json
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import sys
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from app.maia3_client import format_temperature_curve, temperature_at
from scripts import probe_maia3 as probe
from scripts import probe_maia3_games as games
from scripts import probe_maia3_levels as levels

RULE_BANDS = (600, 1100, 1300, 1500, 2000, 2300, 2600)
LEVEL = 800
BANDS = tuple(sorted((*RULE_BANDS, LEVEL)))
COMPARISON_BANDS = tuple(band for band in BANDS if band not in (600, 2600))
COMPARISON_PER_BAND = 4000
CURVES = {name: probe.Setting(curve=curve) for name, curve in games.SPACING_CURVES.items()}
SEED = 20261229

Natural = dict[int, list[probe.Position]]


def load_pools(
    args: argparse.Namespace,
) -> tuple[Natural, Natural, list[probe.Position], list[probe.Pool]]:
    """The rule's bands, the comparison's bands, the opening positions and every fixture read.

    Refuses a used or mismatched pool.
    """
    natural, opening, (validation, *fit) = probe.validation_pools(args)
    spent = probe.load_pool(probe.VALIDATION_PATH)
    comparison = probe.load_pool(args.comparison_fixture)
    for pool, bands, size in ((validation, RULE_BANDS, probe.NATURAL_PER_BAND),
                              (comparison, COMPARISON_BANDS, COMPARISON_PER_BAND)):
        if pool.bands != bands:
            raise probe.FixtureError(f"{pool.path} has bands {pool.bands}, not {bands}")
        for band, rows in pool.natural().items():
            if len(rows) != size:
                raise probe.FixtureError(f"{pool.path} has {len(rows)} positions in band {band}, not {size}")
    if not opening:
        raise probe.FixtureError(f"{validation.path} has no opening positions, which R3 needs")
    earlier = [*fit, spent]
    for pool, held_out in ((validation, earlier), (comparison, [*earlier, validation])):
        recorded = {entry["sha256"] for entry in pool.header.get("excluded_fixtures", [])}
        for other in held_out:
            if other.sha256 not in recorded:
                raise probe.FixtureError(f"{pool.path} was not built with {other.path} (as it is on disk) excluded")
    # --build-pool records its default URL when none is given, so a forgotten --source-url shows here.
    if comparison.header.get("source_url") != validation.header.get("source_url"):
        raise probe.FixtureError("the two new fixtures come from different Lichess months")
    if validation.header.get("source_url") in {pool.header.get("source_url") for pool in earlier}:
        raise probe.FixtureError("the new fixtures name a Lichess month that an earlier fixture used")
    pools = [validation, comparison, *earlier]
    probe.assert_disjoint([(str(pool.path), pool.positions) for pool in pools])
    # The comparison's own positions replace the rule's in every band it has.
    compared = natural | comparison.natural()
    return natural, {band: compared[band] for band in BANDS}, opening, pools


def setting_at(name: str, band: int) -> str:
    """Whose moves show this curve at a band's Elo.

    Where both curves have the same temperature (600 and 2600) they are the same bot, so they
    share the candidate's moves: two samples of one bot would only add noise to the difference.
    """
    temperatures = {temperature_at(setting.curve, band) for setting in CURVES.values()}
    return CURVES["candidate" if len(temperatures) == 1 else name].name


def plan_tasks(natural: Natural, compared: Natural, opening: Sequence[probe.Position]) -> list[probe.EngineTask]:
    """The rule's own plan for the candidate, plus both curves on the comparison's positions."""
    tasks = probe.plan_validation_tasks(natural, opening, CURVES["candidate"])
    tasks += [
        probe.EngineTask(p, setting_at(name, band), band, sample)
        for name in CURVES for band, rows in compared.items()
        for p in rows for sample in range(probe.K_H2)
    ]
    return probe._unique(tasks)


def compare_offsets(results: probe.Results, natural: Natural) -> dict:
    """Elo offsets of both curves from the label, and whether the candidate is farther.

    The offsets are the rule's: ln(bot loss / human loss) over the human slope. The slope comes
    from the rule's seven bands only, so level 800 changes none of their numbers.
    """
    samples = {
        band: probe.BandSample(
            {"human": [results.loss(p, p.human) for p in rows],
             **{name: [probe.mean(results.losses(p, setting_at(name, band), band, probe.K_H2)) for p in rows]
                for name in CURVES}},
            [p.mover for p in rows],
        )
        for band, rows in natural.items()
    }

    def estimate(means: dict[int, dict]) -> dict | None:
        if min(value for row in means.values() for value in row.values()) <= 0:
            return None  # ln of a mean loss of 0 is undefined
        h = {band: means[band]["human"] for band in BANDS}
        beta = probe.band_offsets(RULE_BANDS, h, {})["beta"]
        e = {name: {band: probe.elo_offset(means[band][name], h[band], beta) for band in BANDS}
             for name in CURVES}
        return {"beta": beta, "e": e}

    means = {band: sample.means() for band, sample in samples.items()}
    point = estimate(means)
    if point is None:
        raise ValueError("a band's mean loss is 0 for the humans or for a curve; the offsets are undefined")
    boots = {}
    for by_mover in (True, False):
        rng = random.Random(f"{SEED}:offsets:{by_mover}")
        draws = probe.resample_means(samples, probe.BOOTSTRAP_RESAMPLES, rng, by_mover)
        boots[by_mover] = [usable for draw in draws if (usable := estimate(draw)) is not None]
        if len(boots[by_mover]) < 2:
            raise ValueError("no bootstrap resample has a positive mean loss in every band")

    def of(pick: Callable[[dict], float]) -> dict:
        return probe.spread(pick(point), [pick(r) for r in boots[True]], [pick(r) for r in boots[False]])

    def distance(bands: Sequence[int]) -> dict:
        def square(r: dict, name: str) -> float:
            return probe.mean([r["e"][name][band] ** 2 for band in bands])

        change = of(lambda r: square(r, "candidate") - square(r, "now"))
        return {
            "rms": {name: math.sqrt(square(point, name)) for name in CURVES},
            "mean_abs": {name: probe.mean_abs_offset(point["e"][name], bands) for name in CURVES},
            "square_change": change, "reading": reading(change),
        }

    return {
        "beta": of(lambda r: r["beta"]),
        "bands": {
            band: {
                "n": len(rows), "movers": probe.mover_summary(rows), "mean_loss": means[band],
                **{f"e_{name}": of(lambda r, name=name, band=band: r["e"][name][band]) for name in CURVES},
                "e_change": of(lambda r, band=band: r["e"]["candidate"][band] - r["e"]["now"][band]),
            }
            for band, rows in natural.items()
        },
        "distance": distance(RULE_BANDS), "distance_with_800": distance(BANDS),
        "resamples": probe.BOOTSTRAP_RESAMPLES,
        "resamples_unusable": probe.BOOTSTRAP_RESAMPLES - len(boots[True]),
    }


def compare_blunders(results: probe.Results, natural: Natural, pool) -> dict:
    """Blunder rates per playable board. Adjusted intervals cover all eight bands together."""
    contrasts = [("candidate", "human"), ("now", "human"), ("candidate", "now")]
    out = {}
    for band, rows in natural.items():
        arms = {"human": None, **{name: (setting_at(name, band), band, probe.K_H2) for name in CURVES}}
        sample = levels.sample_of(results, rows, arms, pool)
        out[band] = levels.rates({band: sample}, contrasts, f"{SEED}:blunders:{band}", len(natural))
    return out


def reading(change: dict) -> str:
    """The change in mean squared distance in words. An interval that holds 0 is not evidence of no change."""
    low, high = change["interval"]
    if low > 0:
        return "the candidate is clearly farther from its labels than today's curve"
    if high < 0:
        return "the candidate is clearly closer to its labels than today's curve"
    return "no clear difference: this neither shows the candidate is as close as today's curve nor that it is not"


def lines(comparison: dict) -> Iterator[str]:
    offsets, text = comparison["offsets"], probe._spread_text
    yield "\n# Next to the rule: the candidate against today's curve, on the comparison's own positions"
    yield "Elo offset from the label (positive = stronger than humans of that rating), 95% interval by movers"
    yield f"{'band':>5} {'boards':>6}  {'today':<20}{'candidate':<20}change"
    for band, row in offsets["bands"].items():
        mark = "  (not in the rule)" if band == LEVEL else ""
        yield (f"{band:>5} {row['n']:>6}  {text(row['e_now']):<20}{text(row['e_candidate']):<20}"
               f"{text(row['e_change'])}{mark}")
    for title, key in (("the rule's seven bands", "distance"), ("all eight, with 800", "distance_with_800")):
        row = offsets[key]
        yield (f"\ntypical (root-mean-square) distance from the label, {title}: "
               f"today {row['rms']['now']:.0f}, candidate {row['rms']['candidate']:.0f}; "
               f"mean absolute {row['mean_abs']['now']:.0f} and {row['mean_abs']['candidate']:.0f}")
        yield f"change in the mean squared distance {text(row['square_change'])} Elo squared: {row['reading']}"
    if offsets["resamples_unusable"]:
        yield f"NOTE: {offsets['resamples_unusable']} of {offsets['resamples']} resamples had no offsets"
    for metric in levels.METRICS:
        yield f"\n{metric}: % of moves from playable boards; differences are adjusted for eight bands"
        yield f"{'band':>5} {'boards':>6}  {'human':<20}{'today':<20}{'candidate':<20}{'candidate - human':<26}candidate - today"
        for band, r in comparison["blunders"].items():
            cells = "".join(f"{levels.pct(r['arms'][arm][metric]):<20}" for arm in ("human", "now", "candidate"))
            against = [levels.pct(r["differences"][f"candidate - {other}"][metric], "adjusted", "+")
                       for other in ("human", "now")]
            yield f"{band:>5} {r['playable']:>6}  {cells}{against[0]:<26}{against[1]}"


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=("play", "report"))
    parser.add_argument("--pilot", action="store_true", help="play: a few positions of every kind, and the projected time")
    parser.add_argument("--validation-fixture", type=Path, required=True, help="the new fixture with the rule's seven bands")
    parser.add_argument("--comparison-fixture", type=Path, required=True,
                        help="the new fixture for the comparison with today's curve")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--json", type=Path, help="report: write the numbers here")
    parser.add_argument("--engines", type=int, default=4)
    parser.add_argument("--sf-workers", type=int, default=4)
    parser.add_argument("--stockfish", help="Stockfish binary (default: STOCKFISH_PATH, then PATH)")
    args = parser.parse_args(argv)
    if args.stage == "report" and args.pilot:
        parser.error("--pilot goes with play")
    if args.stage == "report" and not args.cache.exists():
        parser.error(f"no cache at {args.cache}; play first")
    # Everything else as in probe_maia3 --validate: model, threads, the fit fixtures.
    settings = probe.parse_args(["--validate"])
    vars(settings).update(vars(args))
    return settings


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("app.maia3_client").setLevel(logging.WARNING)
    natural, compared, opening, pools = load_pools(args)  # before any engine starts
    if args.stage == "play":
        probe.run_plan(args, plan_tasks(natural, compared, opening), "stage 3")
        return 0
    cache = probe.ProbeCache(args.cache)
    try:
        results, engine = probe._results(args, cache)
    finally:
        cache.close()
    run = {"model": args.model, "engine": engine, "fixtures": {str(p.path): p.sha256 for p in pools}}
    rule = {**probe.build_validation(results, natural, opening, CURVES["candidate"]), **run}
    with ProcessPoolExecutor(args.sf_workers) as pool:
        blunders = compare_blunders(results, compared, pool)
    comparison = {"offsets": compare_offsets(results, compared), "blunders": blunders}
    probe.print_validation(rule)
    print("\n".join(lines(comparison)))
    print("\nThe rule compares the candidate with T=1, not with today's curve. The user decides on adoption.")
    if args.json:
        report = {
            "run": {**run, "curves": {name: format_temperature_curve(s.curve) for name, s in CURVES.items()},
                    "playable_cp": games.PLAYABLE, "lost_cp": games.LOST, "seed": SEED,
                    "cache_sha256": probe.fixture_digest(args.cache)},
            "rule": rule, "comparison": comparison,
        }
        args.json.write_text(json.dumps(probe._jsonable(report), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
