"""Blunders at every bot level, from moves and scores the temperature probe already stored.

    python -m scripts.probe_maia3_levels --cache <cache.sqlite3> --json <out.json>

Starts no engine and opens the cache read-only. Lichess blitz positions only.
Errors are counted as in probe_maia3_games: from a playable board (-100 cp or
better for the mover) to a lost one (-300 cp or worse). The scores here are
depth 18 and that pilot's are depth 14, so the two must not be pooled.
See stage A of g-maia3-difficulty.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import chess

from app.maia3_client import DEFAULT_TEMPERATURE_CURVES, ELO_BINS
from scripts import probe_maia3 as probe
from scripts import probe_maia3_games as games

MODEL = "maia3-23m"
RESAMPLES = 4000
SEED = 20261227
SAMPLES = 5
METRICS = ("decisive", "mate1")
MIN_EQUIVALENT_POSITIONS = 300


class StoredCache:
    """The two reads probe.Results needs, on a database that is never written."""

    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)

    def close(self) -> None:
        self.db.close()

    moves = probe.ProbeCache.moves
    evals = probe.ProbeCache.evals


def curve_setting() -> str:
    return probe.Setting(curve=DEFAULT_TEMPERATURE_CURVES[MODEL]).name


def score(results: probe.Results, position: probe.Position, move: str = "") -> int:
    """The mover's score before the move (no move given) or after it. A gap in the cache is an error."""
    try:
        return results.evals[(position.key, move)][0]
    except KeyError:
        raise LookupError(f"{move or 'the root'} of {position.key!r} has no stored score") from None


def move_errors(job: tuple[tuple[str, ...], int, dict[str, int]]) -> tuple[bool, dict[str, dict]]:
    """Whether a board is playable, and for each move on it whether it is each kind of error."""
    moves, before, after = job
    if before < games.PLAYABLE:
        return False, {}
    board = chess.Board()
    for move in moves:  # not games.replay: a Lichess game may go on after a third repetition
        board.push_uci(move)
    out = {}
    for move, value in after.items():
        board.push_uci(move)
        out[move] = games.errors(before, value, games.mate_in_one(board))
        board.pop()
    return True, out


def sample_of(
    results: probe.Results, rows: Sequence[probe.Position], arms: dict[str, tuple[str, int, int] | None], pool
) -> probe.BandSample:
    """Per-position error shares of each arm. An arm is (setting, elo, samples); None is the human move."""
    drawn = [
        {arm: [p.human] if spec is None else [results.move(p, spec[0], spec[1], s) for s in range(spec[2])]
         for arm, spec in arms.items()}
        for p in rows
    ]
    jobs = [
        (p.moves, score(results, p), {m: score(results, p, m) for ms in d.values() for m in ms})
        for p, d in zip(rows, drawn, strict=True)
    ]
    columns: dict = {"playable": []}
    columns.update({(arm, metric): [] for arm in arms for metric in METRICS})
    for d, (playable, found) in zip(drawn, pool.map(move_errors, jobs, chunksize=50), strict=True):
        columns["playable"].append(float(playable))
        for arm, moves in d.items():
            for metric in METRICS:
                share = sum(found[m][metric] for m in moves) / len(moves) if playable else 0.0
                columns[(arm, metric)].append(share)
    return probe.BandSample(columns, [p.mover for p in rows])


def with_interval(point: float, values: Sequence[float], families: int = 1) -> dict:
    out = {"value": point, "interval": probe.interval(values)}
    if families > 1:
        tail = 0.025 / families
        out["adjusted"] = (probe.percentile(values, tail), probe.percentile(values, 1 - tail))
    return out


def rates(samples: dict[int, probe.BandSample], contrasts: Sequence[tuple[str, str]], seed: str,
          families: int = 1) -> dict:
    """Error rates per playable board over all the bands given, and paired differences between arms."""
    keys = [key for key in next(iter(samples.values())).columns if key != "playable"]

    def ratios(sums: Sequence[dict]) -> dict:
        playable = math.fsum(s["playable"] for s in sums)
        return {key: math.fsum(s[key] for s in sums) / playable for key in keys}

    point = ratios([{k: math.fsum(v) for k, v in s.columns.items()} for s in samples.values()])
    draws = [
        ratios([sums for _n, sums in draw.values()])
        for draw in probe.resample_sums(samples, RESAMPLES, random.Random(seed))
    ]
    out: dict = {
        "positions": sum(s.size for s in samples.values()),
        "playable": int(sum(sum(s.columns["playable"]) for s in samples.values())),
        "movers": sum(len(s.clusters(True)) for s in samples.values()),
        "arms": {}, "differences": {},
    }
    for arm, metric in keys:
        out["arms"].setdefault(arm, {})[metric] = with_interval(
            point[(arm, metric)], [d[(arm, metric)] for d in draws])
    for a, b in contrasts:
        out["differences"][f"{a} - {b}"] = {
            metric: with_interval(point[(a, metric)] - point[(b, metric)],
                                  [d[(a, metric)] - d[(b, metric)] for d in draws], families)
            for metric in METRICS
        }
    return out


def equivalent_sample(results: probe.Results, rows: Sequence[probe.Position], setting: str) -> probe.BandSample:
    columns: dict = {("T0", elo): [results.t0_loss(p, elo) for p in rows] for elo in probe.GRID}
    columns.update({
        (setting, elo): [probe.mean(results.losses(p, setting, elo, SAMPLES)) for p in rows] for elo in ELO_BINS
    })
    # T=1 at the probe's own bands, to check against the 2026-11-18 report.
    columns.update({("T1", band): [probe.mean(results.t1_losses(p, band, probe.K_H1)) for p in rows]
                    for band in probe.BANDS})
    return probe.BandSample(columns, [p.mover for p in rows])


def equivalents(samples: dict[int, probe.BandSample]) -> dict:
    """The Elo at which top-move play loses as much per move as each bot does now."""
    targets = [key for key in next(iter(samples.values())).columns if key[0] != "T0"]

    def crossings(sums: Sequence[dict], n: float) -> dict:
        means = {key: math.fsum(s[key] for s in sums) / n for key in sums[0]}
        fitted = probe.pav_nonincreasing([means[("T0", elo)] for elo in probe.GRID])
        return {key: probe.crossing_elo(probe.GRID, fitted, means[key]) for key in targets}

    size = sum(s.size for s in samples.values())
    point = crossings([{k: math.fsum(v) for k, v in s.columns.items()} for s in samples.values()], size)
    draws = [
        crossings([sums for _n, sums in draw.values()], math.fsum(n for n, _sums in draw.values()))
        for draw in probe.resample_sums(samples, RESAMPLES, random.Random(f"{SEED}:equivalents"))
    ]
    out: dict = {"positions": size, "now": {}, "T1": {}}
    for key in targets:
        ordered = sorted(d[key] for d in draws)
        # Nearest rank, not interpolation: a crossing can be infinite ("below 600").
        low, high = ordered[round(0.025 * (len(ordered) - 1))], ordered[round(0.975 * (len(ordered) - 1))]
        out["T1" if key[0] == "T1" else "now"][key[1]] = {"value": point[key], "interval": (low, high)}
    return out


def build(results: probe.Results, fit: dict[int, list], validation: dict[int, list], workers: int) -> dict:
    curve = curve_setting()
    with ProcessPoolExecutor(workers) as pool:
        by_band = {
            band: sample_of(results, rows, {
                "human": None, "now": (curve, band, SAMPLES), "T1": ("T1", band, SAMPLES), "top": ("T0", band, 1),
            }, pool)
            for band, rows in validation.items()
        }
        levels = {str(elo): (curve, elo, SAMPLES) for elo in ELO_BINS}
        ladders = {
            name: {band: sample_of(results, rows, levels, pool)
                   for band, rows in probe.ladder_positions(natural).items()}
            for name, natural in (("validation", validation), ("fit", fit))
        }
        contrasts = [("now", "human"), ("T1", "human"), ("top", "human"), ("now", "top"), ("now", "T1")]
        steps = [(str(b), str(a)) for a, b in zip(ELO_BINS, ELO_BINS[1:])]
        band_jobs = {
            band: pool.submit(rates, {band: sample}, contrasts, f"{SEED}:{band}", len(by_band))
            for band, sample in by_band.items()
        }
        ladder_jobs = {
            name: pool.submit(rates, samples, steps, f"{SEED}:{name}", len(steps))
            for name, samples in ladders.items()
        }
        common = {band: fit[band][: probe.H1_PER_BAND] for band in probe.BANDS}
        found = sum(map(len, common.values()))
        equivalent = (
            pool.submit(equivalents, {b: equivalent_sample(results, rows, curve) for b, rows in common.items()})
            if found >= MIN_EQUIVALENT_POSITIONS else None
        )
        return {
            "bands": {band: job.result() for band, job in band_jobs.items()},
            "ladder": {name: job.result() for name, job in ladder_jobs.items()},
            "old_level_equivalent": equivalent.result() if equivalent else None,
        }


def pct(entry: dict, key: str = "interval", sign: str = "") -> str:
    low, high = entry[key]
    return f"{entry['value'] * 100:{sign}.2f} [{low * 100:{sign}.2f}, {high * 100:{sign}.2f}]"


def lines(report: dict) -> Iterator[str]:
    for metric in METRICS:
        yield f"\n{metric}: % of moves from playable boards, blitz validation pool"
        yield f"{'band':>5} {'boards':>6}  {'human':<20}{'now':<20}{'T=1':<20}{'top move':<20}now - human, adjusted"
        for band, r in report["bands"].items():
            cells = "".join(f"{pct(r['arms'][a][metric]):<20}" for a in ("human", "now", "T1", "top"))
            yield f"{band:>5} {r['playable']:>6}  {cells}{pct(r['differences']['now - human'][metric], 'adjusted', '+')}"
    for name, r in report["ladder"].items():
        yield f"\nall levels on the same {r['playable']} playable boards ({name} pool): decisive | mate in one"
        for elo, arm in r["arms"].items():
            yield f"{elo:>5}  {pct(arm['decisive']):<22}{pct(arm['mate1'])}"
    if report["old_level_equivalent"]:
        e = report["old_level_equivalent"]
        yield f"\ntop-move level with the same mean loss ({e['positions']} positions)"
        for name in ("now", "T1"):
            for elo, x in e[name].items():
                low, high = x["interval"]
                yield f"{name:>4} {elo:>5}  {probe.fmt_elo(x['value'])} [{probe.fmt_elo(low)}, {probe.fmt_elo(high)}]"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache", type=Path, required=True, help="a finished --validate cache of probe_maia3")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(argv)
    settings = probe.parse_args(["--report"])
    fit, _opening, _pools = probe.fit_pools(settings)
    validation, _opening, pools = probe.validation_pools(settings)
    cache = StoredCache(args.cache)
    try:
        engine = probe._cached_engine_name(cache)
        results = probe.Results(cache, MODEL, engine)
    finally:
        cache.close()
    report = {
        "run": {
            "model": MODEL, "curve": curve_setting(), "scores": f"{engine} depth {probe.SF_DEPTH}",
            "playable_cp": games.PLAYABLE, "lost_cp": games.LOST, "resamples": RESAMPLES, "seed": SEED,
            "cache_sha256": probe.fixture_digest(args.cache),
            "fixtures": {p.name: p.sha256 for p in pools},
        },
        **build(results, fit, validation, args.workers),
    }
    print("\n".join(lines(report)))
    if args.json:
        args.json.write_text(json.dumps(probe._jsonable(report), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
