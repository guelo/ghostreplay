"""Offline full games between bot settings, and paired human moves. Run from backend with
python -m scripts.probe_maia3_games.

--plan pilot (the default) is the 1500-2000 study, piped through stdin and stdout:
docs/analysis/maia3-game-calibration-2026-12-15.md.

--plan ladder plays every step of the 16-level ladder, and top move against the
deployed curve at six levels (stage B of g-maia3-difficulty). It keeps its files in
--dir and appends one line per finished opening, so a stopped run resumes:

    zstd -dc sample.pgn.zst | python -m scripts.probe_maia3_games sample --plan ladder \\
        --dir DIR --exclude <the pilot's scored.json>
    python -m scripts.probe_maia3_games play --plan ladder --dir DIR [--openings 4]
    python -m scripts.probe_maia3_games judge --plan ladder --dir DIR
    python -m scripts.probe_maia3_games report --plan ladder --dir DIR

--plan spacing plays seven levels against themselves at other temperatures and builds
one candidate curve with even steps (stage 1 of g-bot-level-spacing). It has no judge
stage, because only results count:

    zstd -dc sample.pgn.zst | python -m scripts.probe_maia3_games sample --plan spacing \\
        --dir DIR --exclude <the pilot's scored.json> <the ladder's pool.json>
    python -m scripts.probe_maia3_games play --plan spacing --dir DIR
    python -m scripts.probe_maia3_games report --plan spacing --dir DIR

--plan spacing-2400 adds level 2400 on the same openings: copy the spacing pool.json into
a new --dir, play, and report with --stage1 naming the spacing directory. The candidate
then uses all eight levels.

--plan spacing-ladder plays the frozen candidate and the earlier curve on the same fresh
openings, one and two levels apart, and applies the rule S1-S4 (stage 2). Sample with
--exclude naming every earlier file (the pilot's scored.json, the pool.json of the ladder
and of the spacing run), then play and report as above.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import statistics
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import chess
import chess.engine

from app import maia3_client as client
from app import maia3_pins
from scripts import probe_maia3 as probe

SEED = 20261215
RESAMPLES = 4000
SPEEDS = ("rapid", "blitz")
LEVELS = tuple(range(1500, 2001, 100))
DIAGNOSTICS = {"T.85": 0.85, "T.75": 0.75, "T0": 0.0}
MATCHES = [(str(elo), str(elo - 100)) for elo in LEVELS[1:]] + [
    (arm, "1800") for arm in DIAGNOSTICS
]
ARMS = ("1800", *DIAGNOSTICS)
DEPTH = 14

# (first, second, openings). A bare level plays on the deployed curve and
# level@temperature overrides it, so 600@0 is top-move play at 600.
LADDER_SEED = 20261227
LADDER_OPENINGS = 128
OLD_OPENINGS = 64
STEPS = [(str(high), str(low), LADDER_OPENINGS)
         for low, high in zip(client.ELO_BINS, client.ELO_BINS[1:])]
OLD = [(f"{elo}@0", str(elo), OLD_OPENINGS) for elo in (600, 1100, 1300, 1500, 2000, 2600)]
LADDER = STEPS + OLD

# Both arms name their temperature, so a later curve cannot change what was played.
SPACING_SEED = 20261228
SPACING_CURVE = ((600, 0.72), (1300, 1.0), (1500, 1.0), (2000, 0.94), (2300, 0.7), (2600, 0.49))
SPACING_SHIFTS = {800: (0.08, 0.16), 1000: (0.08, 0.16),
                  **{elo: (-0.08, -0.16) for elo in (1200, 1400, 1600, 1800, 2000)}}
# An anchor is left out only if no level then misses its needed change by more than this
# many Elo. The needed changes themselves are uncertain by 20 to 40, so less only fits noise.
SPACING_TOLERANCE = 25
LADDER_RESULT = Path(__file__).resolve().parents[2] / "docs/analysis/bot-strength-full-games-2026-12-27.json"


def spacing_match(elo, shift):
    now = client.temperature_at(SPACING_CURVE, elo)
    return f"{elo}@{round(now + shift, 4)}", f"{elo}@{now}", LADDER_OPENINGS


SPACING = [spacing_match(elo, shift) for elo, shifts in SPACING_SHIFTS.items() for shift in shifts]
# Separate from SPACING, whose games file records its own match list.
SPACING_2400 = [spacing_match(2400, shift) for shift in (0.08, 0.16)]
# The warmest temperature tested at 2400. Its slope may be too small to reach the needed change.
SPACING_CAPS = {2400: 0.79}
# The candidate the two runs above gave, frozen on 2026-12-28 before stage 2.
SPACED_CURVE = ((600, 0.72), (800, 0.95), (1300, 0.85), (1700, 0.88), (1800, 0.79), (2400, 0.79),
                (2600, 0.49))
SPACED_SEED = 20270101
# Twice the earlier runs. In simulations a good curve passed 69% of the time, not 48%.
SPACED_OPENINGS = 256
SPACING_CURVES = {"now": SPACING_CURVE, "candidate": SPACED_CURVE}


def level_pairs(apart):
    """(high, low) bot levels that many places apart."""
    return [(high, low) for low, high in zip(client.ELO_BINS, client.ELO_BINS[apart:])]


def curve_matches(curve):
    """Every pair one and two levels apart, so errors do not simply add up along the ladder."""
    return [(*(f"{elo}@{client.temperature_at(curve, elo)}" for elo in pair), SPACED_OPENINGS)
            for pair in level_pairs(1) + level_pairs(2)]


SPACING_LADDER = [match for curve in SPACING_CURVES.values() for match in curve_matches(curve)]
PLANS = {"ladder": (LADDER_SEED, LADDER), "spacing": (SPACING_SEED, SPACING),
         "spacing-2400": (SPACING_SEED, SPACING_2400),
         "spacing-ladder": (SPACED_SEED, SPACING_LADDER)}


def openings_in(matches):
    """How many openings a plan needs: sample, play and report must agree."""
    return max(openings for *_arms, openings in matches)


def end(board: chess.Board) -> str | None:
    """GhostReplay ends on the actual third occurrence or 100th quiet ply."""
    outcome = board.outcome()
    if outcome:
        return outcome.termination.name
    if board.is_repetition(3):
        return "THREEFOLD_REPETITION"
    if board.is_fifty_moves():
        return "FIFTY_MOVES"
    return None


def replay(moves):
    board = chess.Board()
    for move in moves:
        if end(board):
            raise ValueError("moves after game over")
        board.push_uci(move)
    return board


def prior_positions():
    return {
        probe.position_id(position)
        for path in (probe.FIXTURE_PATH, probe.FIT_EXTRA_PATH, probe.VALIDATION_PATH)
        for position in probe.load_fixture(path, check=False)[1]
    }


def sample(games, fish, openings, positions, exclude=frozenset()):
    """Take disjoint games in dump order. Never persist names or game IDs."""
    seen = prior_positions() | exclude
    used = set()
    pools = {key: [] for key in ("opening", *SPEEDS)}
    for index, game in enumerate(games):
        h = game.headers
        speed = probe.speed_of(probe.rated_standard_seconds(h))
        if speed not in SPEEDS or probe.players_band(h, LEVELS) is None:
            continue
        ratings = [int(h[c + "Elo"]) for c in ("White", "Black")]
        if max(abs(r - 1800) for r in ratings) <= 50:
            if len(pools[speed]) == positions:
                continue
            candidate = probe.candidate_from_game(game, 1800, SEED, index)
            if not candidate or candidate.epd in seen or candidate.mover in used:
                continue
            if end(replay(candidate.moves)):
                continue
            used.add(candidate.mover)
            seen.add(candidate.epd)
            pools[speed].append(dict(moves=candidate.moves, human=candidate.human,
                                     rating=ratings[len(candidate.moves) % 2]))
        elif (speed == "rapid" and len(pools["opening"]) < openings
              and min(ratings) >= 1500 and max(ratings) <= 2000):
            sans, _ = probe.parse_movetext(game.movetext)
            if len(sans) < 10:
                continue
            board = chess.Board()
            try:
                for san in sans[:10]:
                    board.push_san(san)
            except ValueError:
                continue
            if end(board) or board.epd() in seen:
                continue
            cp = fish.executor.submit(fish.root, board, board.epd()).result()[0]
            if abs(cp) <= 60:
                seen.add(board.epd())
                pools["opening"].append(dict(moves=[m.uci() for m in board.move_stack], cp=cp))
        if len(pools["opening"]) == openings and all(len(pools[s]) == positions for s in SPEEDS):
            return pools
    raise ValueError(f"insufficient games: {[(k, len(v)) for k, v in pools.items()]}")


def options(arm, settings):
    if arm in DIAGNOSTICS:
        return 1800, DIAGNOSTICS[arm]
    level, override, temperature = arm.partition("@")
    elo = int(level)
    if elo not in client.ELO_BINS:
        raise ValueError(f"{arm}: {elo} is not a bot level")
    if not override:
        return elo, settings.temperature_for(elo)
    if not 0 <= float(temperature) <= client.MAX_TEMPERATURE:
        raise ValueError(f"{arm}: temperature out of range")
    return elo, float(temperature)


async def choose(engine, board, arm, settings):
    async with asyncio.timeout(60):
        move = await engine.play(board.copy(stack=client.HISTORY_PLIES), *options(arm, settings))
    if move is None or not board.is_legal(move):
        raise ValueError(f"illegal reply {move} for {board.fen()}")
    return move


async def play_game(engine, settings, opening, white, black):
    board = replay(opening)
    moves = []
    while not (reason := end(board)):
        move = await choose(engine, board, white if board.turn else black, settings)
        moves.append(move.uci())
        board.push(move)
    return dict(white=white, black=black, moves=moves, end=reason)


async def play(pools, settings, workers):
    """Stable round-robin assignment. One independent RNG stream per child."""
    maia3_pins.verify_weights(settings.weights_path, settings.pin)

    async def worker(lane):
        argv, env = client.engine_command(settings, settings.weights_path, SEED + lane)
        async with asyncio.timeout(180):
            engine = await client.open_uci(argv, env)
        try:
            async with asyncio.timeout(180):
                await engine.ping()
            for i in range(lane, len(pools["opening"]), workers):
                row = pools["opening"][i]
                row["games"] = [
                    await play_game(engine, settings, row["moves"], white, black)
                    for a, b in MATCHES for white, black in ((a, b), (b, a))
                ]
                print(f"finished opening {i}", file=sys.stderr, flush=True)
            for speed in SPEEDS:
                for i in range(lane, len(pools[speed]), workers):
                    row = pools[speed][i]
                    board = replay(row["moves"])
                    row["draws"] = {
                        arm: [(await choose(engine, board, arm, settings)).uci()
                              for _ in range(1 if arm == "T0" else 20 if i < 64 else 5)]
                        for arm in ARMS
                    }
        finally:
            await engine.quit()

    async with asyncio.TaskGroup() as group:
        for lane in range(workers):
            group.create_task(worker(lane))


# Positive always favors the side to move. Use a fresh hash for each human
# decision and each of its alternatives. During a game retain it for that game.
GAME_NODES = 6000
PLAYABLE = -100
LOST = -300


def mate_in_one(board):
    """Existence of a legal mating reply, independent of which move was played."""
    for move in board.legal_moves:
        if board.gives_check(move):
            board.push(move)
            mate = board.is_checkmate()
            board.pop()
            if mate:
                return True
    return False


def evaluate(fish, board, limit, key):
    reason = end(board)
    if reason:
        return -probe.MATE_CP if reason == "CHECKMATE" else 0, False
    info = fish.engine.analyse(board, limit, game=key, info=chess.engine.INFO_SCORE)
    immediate = mate_in_one(board)
    cp = probe.mover_score(info, board.turn)
    return (probe.MATE_CP - 1 if immediate else cp), immediate


def judge_position(fish, row):
    board = replay(row["moves"])
    limit = chess.engine.Limit(depth=DEPTH)
    row["before"] = evaluate(fish, board, limit, object())[0]
    row["after"] = {}
    moves = {row["human"]} | {m for draws in row["draws"].values() for m in draws}
    for move in sorted(moves):
        board.push_uci(move)
        cp, immediate = evaluate(fish, board, limit, object())
        row["after"][move] = (-cp, immediate)
        board.pop()


def errors(before, after, immediate):
    """All conditional rates use the same pre-move denominator."""
    playable = before >= PLAYABLE
    return Counter(
        moves=1, playable=int(playable), decisive=int(playable and after <= LOST),
        mate=int(playable and after <= -probe.MATE_CP // 2),
        mate1=int(playable and immediate), all_mate1=int(immediate),
    )


def finish(board, game):
    """Score a game from its final board, refusing one that did not really end there."""
    if not game["end"] or end(board) != game["end"]:
        raise ValueError("incomplete game or incorrect termination")
    game["white_score"] = float(not board.turn) if board.is_checkmate() else 0.5


def judge_game(fish, opening, game):
    board = replay(opening)
    limit = chess.engine.Limit(nodes=GAME_NODES)
    key = object()
    before, _ = evaluate(fish, board, limit, key)
    stats = {"white": Counter(), "black": Counter()}
    for move in game["moves"]:
        if end(board):
            raise ValueError("extra moves after termination")
        color = "white" if board.turn else "black"
        board.push_uci(move)
        child, immediate = evaluate(fish, board, limit, key)
        stats[color].update(errors(before, -child, immediate))
        before = child
    game["stats"] = stats
    finish(board, game)


def judge(pools, fish):
    for speed in SPEEDS:
        jobs = [fish.executor.submit(judge_position, fish, row) for row in pools[speed]]
        for i, job in enumerate(jobs, 1):
            job.result()
            if i % 100 == 0:
                print(f"{speed} {i}/{len(jobs)}", file=sys.stderr, flush=True)
    jobs = [fish.executor.submit(judge_game, fish, row["moves"], game)
            for row in pools["opening"] for game in row["games"]]
    for i, job in enumerate(jobs, 1):
        job.result()
        if i % 100 == 0:
            print(f"games {i}/{len(jobs)}", file=sys.stderr, flush=True)


def estimate(values, families=1):
    """Point estimate and 95% percentile interval over independent units, adjusted for ``families``."""
    if not values:
        return None
    rng = random.Random(SEED)
    draws = [statistics.fmean(rng.choices(values, k=len(values))) for _ in range(RESAMPLES)]
    tail = 0.025 / families
    bounds = (probe.percentile(draws, tail), probe.percentile(draws, 1 - tail))
    return [round(v, 6) for v in (statistics.fmean(values), *bounds)]


def human_report(rows):
    """Equal weight per decision, including those with extra variety draws."""
    playable = [r for r in rows if r["before"] >= PLAYABLE]
    reference = {}
    arms = {}
    for arm in ("human", *ARMS):
        counts = Counter()
        rates = []
        variety = []
        for row in rows:
            draws = [row["human"]] if arm == "human" else row["draws"][arm]
            if len(draws) == 20:
                variety.append(len(set(draws)))
            position = Counter()
            for move in draws[:5]:
                position.update(errors(row["before"], *row["after"][move]))
            counts.update(position)
            if position["playable"]:
                rates.append(position["decisive"] / position["playable"])
        arm_stats = arms[arm] = dict(counts=counts, decisive_rate=estimate(rates))
        reference[arm] = rates
        if arm != "human":
            if variety:
                arm_stats["distinct_in_20"] = estimate(variety)
            for ref in ("human", "1800"):
                if ref != arm:
                    arm_stats[f"minus_{ref}"] = estimate(
                        [a - b for a, b in zip(rates, reference[ref], strict=True)]
                    )
    return dict(positions=len(rows), playable=len(playable),
                mean_rating=statistics.fmean(r["rating"] for r in rows), arms=arms)


def tally(a, b, pairs):
    """One contrast, from (a as White, a as Black) game pairs. Both colors share one opening."""
    totals = {a: Counter(), b: Counter()}
    scores = []
    for white, black in pairs:
        if (white["white"], white["black"], black["white"], black["black"]) != (a, b, b, a):
            raise ValueError("missing, reordered or mismatched color pairs")
        scores.append((white["white_score"], 1 - black["white_score"]))
        for game in (white, black):
            for color, stats in game["stats"].items():
                totals[game[color]].update(stats)
                for key in ("decisive", "mate", "mate1", "all_mate1"):
                    totals[game[color]]["games_with_" + key] += int(stats[key] > 0)
    flat = [s for pair in scores for s in pair]
    wdl = [flat.count(x) for x in (1, 0.5, 0)]
    return wdl, [statistics.fmean(pair) for pair in scores], totals


def game_report(openings):
    """Never treat two colors or different contrasts on one opening as independent."""
    contrasts = {}
    adjacent = [0.0] * len(openings)
    endings = Counter()
    expected = [(w, b) for a, b in MATCHES for w, b in ((a, b), (b, a))]
    for row in openings:
        if [(g["white"], g["black"]) for g in row["games"]] != expected:
            raise ValueError("missing, reordered or mismatched color pairs")
    for j, (a, b) in enumerate(MATCHES):
        pairs = [row["games"][2 * j : 2 * j + 2] for row in openings]
        wdl, pair_means, totals = tally(a, b, pairs)
        endings.update(game["end"] for pair in pairs for game in pair)
        if a not in DIAGNOSTICS:
            for i, value in enumerate(pair_means):
                adjacent[i] += value / (len(LEVELS) - 1)
        contrasts[f"{a} vs {b}"] = dict(wdl=wdl, score=estimate(pair_means), totals=totals)
    return dict(openings=len(openings), endings=endings, adjacent_score=estimate(adjacent),
                matches=contrasts)


def report(pools):
    return dict(run=pools["run"], games=game_report(pools["opening"]),
                **{speed: human_report(pools[speed]) for speed in SPEEDS})


def engine_info(settings):
    return dict(commit=maia3_pins.UPSTREAM_COMMIT, model=settings.model,
                weights=settings.pin.sha256, top_p=settings.top_p, threads=settings.threads)


def play_info(settings, workers):
    return dict(
        **engine_info(settings), workers=workers, seed=SEED,
        options={arm: options(arm, settings) for arm in (*map(str, LEVELS), *DIAGNOSTICS)},
    )


# ---------------------------------------------------------------------------
# The whole ladder, resumable
# ---------------------------------------------------------------------------


def read_log(path):
    """The run line, finished openings by index, and the length of the whole lines.

    Never writes, so it is safe while another stage appends. A last line without
    its newline is still being written, or was cut off by a crash: it is ignored.
    """
    raw = path.read_bytes() if path.exists() else b""
    size = raw.rfind(b"\n") + 1
    lines = [json.loads(line) for line in raw[:size].splitlines()]
    done = {row["index"]: row for row in lines[1:]}
    if len(done) != max(len(lines) - 1, 0):
        raise ValueError(f"{path} has an opening twice")
    return (lines[0] if lines else None), done, size


@contextmanager
def opening_log(path, run):
    """Finished openings by index, and a function that appends one more. Refuses another run's file."""
    found, done, size = read_log(path)
    if found is not None and found != json.loads(json.dumps(run)):
        raise ValueError(f"{path} belongs to a run with other settings")
    with path.open("ab") as handle:
        handle.truncate(size)

        def write(entry):
            handle.write(json.dumps(entry).encode() + b"\n")
            handle.flush()

        def append(row):
            write(row)
            done[row["index"]] = row

        if found is None:
            write(run)
        yield done, append


def matches_at(index, matches):
    """The contrasts an opening is used for: the first ``openings`` of each."""
    return [(a, b) for a, b, openings in matches if index < openings]


async def play_opening(index, opening, settings, matches, seed=LADDER_SEED):
    """A fresh engine seeded by the opening, so neither workers nor restarts change its games."""
    argv, env = client.engine_command(settings, settings.weights_path, seed + index)
    async with asyncio.timeout(180):
        engine = await client.open_uci(argv, env)
    try:
        async with asyncio.timeout(180):
            await engine.ping()
        return [await play_game(engine, settings, opening, white, black)
                for a, b in matches_at(index, matches) for white, black in ((a, b), (b, a))]
    finally:
        await engine.quit()


async def play_ladder(openings, done, append, settings, matches, workers, seed=LADDER_SEED):
    todo = iter([i for i in range(len(openings)) if i not in done])
    started = time.monotonic()
    plies = 0

    async def worker():
        nonlocal plies
        for i in todo:
            games = await play_opening(i, openings[i], settings, matches, seed)
            append(dict(index=i, moves=openings[i], games=games))
            plies += sum(len(game["moves"]) for game in games)
            seconds = time.monotonic() - started
            print(f"opening {i}: {len(done)}/{len(openings)} done, {plies} moves in {seconds:.0f} s",
                  file=sys.stderr, flush=True)

    async with asyncio.TaskGroup() as group:
        for _ in range(workers):
            group.create_task(worker())


def judge_ladder(played, done, append, fish):
    started = time.monotonic()
    todo = [row for index, row in sorted(played.items()) if index not in done]
    jobs = [(row, [fish.executor.submit(judge_game, fish, row["moves"], game) for game in row["games"]])
            for row in todo]
    for row, games in jobs:
        for job in games:
            job.result()
        append(row)
        print(f"judged opening {row['index']}, {time.monotonic() - started:.0f} s",
              file=sys.stderr, flush=True)


def elo_of(score):
    """The Elo gap a score implies, or None when one side took everything."""
    return round(400 * math.log10(score / (1 - score))) if 0 < score < 1 else None


def color_pairs(rows, matches):
    """Each contrast's game pairs in opening order. Refuses a partial run."""
    needed = openings_in(matches)
    if sorted(rows) != list(range(needed)):
        raise ValueError(f"the report needs openings 0 to {needed - 1}, found {len(rows)}")
    pairs = {(a, b): [] for a, b, _openings in matches}
    for index, row in sorted(rows.items()):
        here = matches_at(index, matches)
        if len(row["games"]) != 2 * len(here):
            raise ValueError(f"opening {index} has missing or extra games")
        for j, match in enumerate(here):
            pairs[match].append(row["games"][2 * j : 2 * j + 2])
    return pairs


def ladder_report(rows, matches=None):
    """Steps are 100 or 200 Elo, so they are never averaged. Refuses a partial run."""
    pairs = color_pairs(rows, LADDER if matches is None else matches)
    is_step = {(a, b): "@" not in a + b for a, b in pairs}
    out = dict(steps={}, old_vs_now={})
    for (a, b), found in pairs.items():
        step = is_step[a, b]
        wdl, means, totals = tally(a, b, found)
        score = estimate(means)
        entry = dict(
            openings=len(found), wdl=wdl, score=score,
            adjusted=estimate(means, sum(v == step for v in is_step.values())),
            elo=[elo_of(v) for v in score],
            verdict="stronger" if score[1] > 0.5 else "reversed" if score[2] < 0.5 else "flat",
            endings=Counter(game["end"] for pair in found for game in pair),
            decisive_rate={arm: round(t["decisive"] / t["playable"], 6) for arm, t in totals.items()
                           if t["playable"]},
            totals=totals,
        )
        if step:
            gap = int(a) - int(b)
            entry.update(label_gap=gap, label_score=round(1 / (1 + 10 ** (-gap / 400)), 6))
        out["steps" if step else "old_vs_now"][f"{a} vs {b}"] = entry
    return out


# ---------------------------------------------------------------------------
# Even spacing: strength against temperature, and one candidate curve
# ---------------------------------------------------------------------------


def expected_score(gap):
    return 1 / (1 + 10 ** (-gap / 400))


def temperature_slope(points):
    """Elo per +0.01 of temperature, from (shift in hundredths, score) points.

    The most likely logistic line through zero at shift 0, where a bot meets itself.
    """
    low, high = -100.0, 100.0
    for _ in range(40):
        middle = (low + high) / 2
        if sum(d * (score - expected_score(middle * d)) for d, score in points) > 0:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def needed_changes(steps):
    """Elo to add at each level so that equal label gaps become equal steps, ends fixed."""
    levels = client.ELO_BINS
    now = {levels[0]: 0}
    for low, high in zip(levels, levels[1:]):
        now[high] = now[low] + steps[f"{high} vs {low}"]["elo"][0]
    per_label = now[levels[-1]] / (levels[-1] - levels[0])
    return {elo: per_label * (elo - levels[0]) - now[elo] for elo in levels}


def slope_at(slopes, elo):
    """Linear between measured levels, and the nearest measured slope outside them."""
    return client.temperature_at(tuple(sorted(slopes.items())), elo)


def candidate_curve(slopes, changes):
    """The fewest anchors that keep every level within SPACING_TOLERANCE of its needed change.

    A level whose needed change lies beyond its cap aims for what the cap reaches instead.
    """
    if max(slopes.values()) >= 0:
        raise ValueError("a warmer bot was not weaker at every level, so no curve follows")
    levels = client.ELO_BINS
    now = {elo: client.temperature_at(SPACING_CURVE, elo) for elo in levels}
    slope = {elo: slope_at(slopes, elo) for elo in levels}
    target = {elo: round(now[elo] + changes[elo] / slope[elo] / 100, 2) for elo in levels}
    ends = {levels[0]: now[levels[0]], levels[-1]: now[levels[-1]]}
    target.update(ends)
    capped = [elo for elo, cap in SPACING_CAPS.items() if target[elo] > cap]
    target.update({elo: SPACING_CAPS[elo] for elo in capped})
    goal = changes | {elo: (target[elo] - now[elo]) * 100 * slope[elo] for elo in capped}
    if not all(0 <= value <= client.MAX_TEMPERATURE for value in target.values()):
        raise ValueError(f"temperature out of range: {target}")

    def gain(curve, elo):
        return (client.temperature_at(curve, elo) - now[elo]) * 100 * slope[elo]

    # The best way to reach each level as an anchor: (anchors, squared misses, curve so far).
    best = {levels[0]: (0, 0.0, ((levels[0], target[levels[0]]),))}
    for high in levels[1:]:
        found = []
        for low, (count, error, path) in best.items():
            line = (path[-1], (high, target[high]))
            inside = [elo for elo in levels if low < elo <= high]
            if any(client.temperature_at(line, elo) > SPACING_CAPS.get(elo, math.inf) for elo in inside):
                continue
            misses = [gain(line, elo) - goal[elo] for elo in inside]
            if max(map(abs, misses)) <= SPACING_TOLERANCE:
                found.append((count + 1, error + sum(miss * miss for miss in misses), (*path, line[1])))
        if found:
            best[high] = min(found)
    if levels[-1] not in best:
        raise ValueError("rounded temperatures miss the tolerance even with every anchor")
    curve = best[levels[-1]][2]
    tested = {}
    for arm in (arm for a, b, _openings in SPACING + SPACING_2400 for arm in (a, b)):
        elo, temperature = options(arm, None)
        tested.setdefault(elo, []).append(temperature)

    def in_tested_range(elo):
        if elo not in slopes:
            return None
        return min(tested[elo]) <= client.temperature_at(curve, elo) <= max(tested[elo])

    return dict(
        curve=client.format_temperature_curve(curve),
        capped=capped,
        levels={elo: dict(
            now=now[elo], candidate=client.temperature_at(curve, elo),
            change_needed=round(changes[elo], 1), change_predicted=round(gain(curve, elo), 1),
            slope=round(slope[elo], 2), slope_measured=elo in slopes,
            in_tested_range=in_tested_range(elo),
        ) for elo in levels},
    )


def join_rows(first, second):
    """Both runs' games for each opening, from (run line, rows) pairs.

    Refuses runs that differ in anything but the matches they played.
    """
    (run_a, rows_a), (run_b, rows_b) = first, second
    if not run_a or not run_b:
        raise ValueError("one of the two runs has no games")
    differ = sorted(key for key in (run_a.keys() | run_b.keys()) - {"matches", "options"}
                    if run_a.get(key) != run_b.get(key))
    if differ:
        raise ValueError(f"the two runs have other settings: {', '.join(differ)}")
    if {i: row["moves"] for i, row in rows_a.items()} != {i: row["moves"] for i, row in rows_b.items()}:
        raise ValueError("the two runs did not play the same openings")
    return {i: dict(row, games=row["games"] + rows_b[i]["games"]) for i, row in rows_a.items()}


def score_games(rows):
    """Scores without a judge: only results count here."""
    for row in rows.values():
        for game in row["games"]:
            finish(replay(row["moves"] + game["moves"]), game)
            game["stats"] = {}


def spacing_report(rows, steps, matches=None):
    """Slopes by level and the candidate. All levels share each resampled set of openings.

    No candidate if some level did not get weaker when warmed: that needs a decision.
    """
    matches = SPACING if matches is None else matches
    score_games(rows)
    levels = {}
    contrasts = {}
    for (a, b), found in color_pairs(rows, matches).items():
        wdl, means, _totals = tally(a, b, found)
        score = estimate(means)
        elo, warm = options(a, None)
        shift = round((warm - options(b, None)[1]) * 100, 2)
        levels.setdefault(elo, []).append((shift, means))
        contrasts[f"{a} vs {b}"] = dict(
            openings=len(found), wdl=wdl, shift=shift, score=score, elo=[elo_of(v) for v in score],
            endings=Counter(game["end"] for pair in found for game in pair))

    def slopes(picked):
        return {elo: temperature_slope([(shift, statistics.fmean(means[i] for i in picked))
                                        for shift, means in points])
                for elo, points in levels.items()}

    best = slopes(range(len(rows)))
    rng = random.Random(SEED)
    draws = [slopes(rng.choices(range(len(rows)), k=len(rows))) for _ in range(RESAMPLES)]
    return dict(
        matches=contrasts,
        elo_per_hundredth={elo: [round(v, 2) for v in (
            slope, *probe.interval([draw[elo] for draw in draws]))] for elo, slope in best.items()},
        candidate=candidate_curve(best, needed_changes(steps)) if max(best.values()) < 0 else None,
    )


# ---------------------------------------------------------------------------
# Stage 2: is the candidate's ladder more even than the earlier curve's?
# ---------------------------------------------------------------------------


def strengths(scores, start=None):
    """Elo of every level, the lowest at 0, from the score of each (high, low) pair.

    The most likely logistic fit, by Newton's method. All pairs have the same number of games.
    """
    levels = client.ELO_BINS
    place = {elo: i for i, elo in enumerate(levels)}
    size = len(levels)
    scale = 400 / math.log(10)
    value = [start[elo] / scale for elo in levels] if start else [0.0] * size
    for _ in range(50):
        # Gradient in the last column, minus the second derivatives before it.
        system = [[0.0] * (size + 1) for _ in range(size)]
        for (high, low), score in scores.items():
            i, j = place[high], place[low]
            chance = 1 / (1 + math.exp(value[j] - value[i]))
            weight = chance * (1 - chance)
            system[i][i] += weight
            system[j][j] += weight
            system[i][j] -= weight
            system[j][i] -= weight
            system[i][size] += score - chance
            system[j][size] -= score - chance
        # The lowest level stays at 0, so its row and column drop out.
        step = [0.0] * size
        try:
            for i in range(1, size):
                for k in range(i + 1, size):
                    if system[k][i]:
                        factor = system[k][i] / system[i][i]
                        for c in range(i, size + 1):
                            system[k][c] -= factor * system[i][c]
            for i in reversed(range(1, size)):
                rest = sum(system[i][c] * step[c] for c in range(i + 1, size))
                step[i] = (system[i][size] - rest) / system[i][i]
            value = [v + s for v, s in zip(value, step)]
            if max(map(abs, step)) < 1e-9:
                return {elo: v * scale for elo, v in zip(levels, value)}
        except (ZeroDivisionError, OverflowError):
            break
    raise ValueError("the results do not fix the strength of every level")


def even_strengths(strength):
    """The straight line through the curve's own lowest and highest level."""
    levels = client.ELO_BINS
    return {elo: strength[levels[-1]] * (elo - levels[0]) / (levels[-1] - levels[0]) for elo in levels}


def unevenness(strength):
    """Root-mean-square distance of the levels from that line."""
    even = even_strengths(strength)
    return math.sqrt(statistics.fmean((strength[elo] - even[elo]) ** 2 for elo in even))


def spacing_rule(means):
    """S1-S4 of g-bot-level-spacing, from means[curve][high, low]: one score per opening.

    Both curves share each resampled set of openings.
    """
    openings = len(means["now"][level_pairs(1)[0]])

    def fits(picked, start):
        return {curve: strengths({pair: sum(map(values.__getitem__, picked)) / openings
                                  for pair, values in pairs.items()}, start and start[curve])
                for curve, pairs in means.items()}

    best = fits(range(openings), None)
    rng = random.Random(SEED)
    draws = [fits(rng.choices(range(openings), k=openings), best) for _ in range(RESAMPLES)]

    def with_interval(measure):
        return [round(v, 1) for v in (measure(best), *probe.interval([measure(d) for d in draws]))]

    def width(fit, curve):
        return fit[curve][client.ELO_BINS[-1]]

    curves = {}
    for curve, pairs in means.items():
        even = even_strengths(best[curve])
        apart = level_pairs(2)
        check = {}
        for high, low in apart:
            values = pairs[high, low]
            predicted = expected_score(best[curve][high] - best[curve][low])
            score = estimate(values, len(apart))
            check[f"{high} vs {low}"] = dict(
                score=score, predicted=round(predicted, 6), fits=score[1] <= predicted <= score[2])
        steps = {f"{high} vs {low}": estimate(pairs[high, low], len(level_pairs(1)))
                 for high, low in level_pairs(1)}
        curves[curve] = dict(
            unevenness=with_interval(lambda fit: unevenness(fit[curve])),
            levels={elo: dict(
                temperature=client.temperature_at(SPACING_CURVES[curve], elo), even=round(even[elo], 1),
                strength=with_interval(lambda fit: fit[curve][elo])) for elo in client.ELO_BINS},
            steps=steps, reversed_steps=[name for name, score in steps.items() if score[2] < 0.5],
            two_apart=check,
        )
    evener = with_interval(lambda fit: unevenness(fit["candidate"]) - unevenness(fit["now"]))
    middle = with_interval(lambda fit: fit["candidate"][1400] - fit["candidate"][1000])
    even = even_strengths(best["candidate"])
    share = even[1400] - even[1000]
    wider = with_interval(lambda fit: width(fit, "candidate") - width(fit, "now"))
    rule = dict(
        S1=dict(passed=evener[2] < 0, unevenness_change=evener),
        S2=dict(passed=not curves["candidate"]["reversed_steps"],
                reversed_steps=curves["candidate"]["reversed_steps"]),
        S3=dict(passed=middle[1] > 0 and middle[0] >= share * 2 / 3,
                elo_1000_to_1400=middle, even_share=round(share, 1)),
        S4=dict(passed=wider[2] >= 0, width_change=wider),
    )
    return dict(passed=all(part["passed"] for part in rule.values()), rule=rule, curves=curves)


def spacing_ladder_report(rows):
    score_games(rows)
    found = color_pairs(rows, SPACING_LADDER)
    means = {}
    results = {}
    for name, curve in SPACING_CURVES.items():
        means[name] = {}
        results[name] = {}
        for (a, b, _openings), pair in zip(curve_matches(curve), level_pairs(1) + level_pairs(2), strict=True):
            wdl, means[name][pair], _totals = tally(a, b, found[a, b])
            results[name][f"{a} vs {b}"] = wdl
    return dict(**spacing_rule(means), wdl=results)


def earlier_boards(paths):
    """Boards of earlier pools. Refuses a file without openings, such as a report."""
    boards = set()
    for path in paths:
        pools = json.loads(path.read_text())
        if not isinstance(pools, dict) or not isinstance(pools.get("opening"), list) or not pools["opening"]:
            raise SystemExit(f"{path} has no openings to exclude; name a pool.json or the pilot's scored.json")
        boards |= {replay(row["moves"]).epd()
                   for key in ("opening", *SPEEDS) for row in pools.get(key, ())}
    return frozenset(boards)


def ladder(args):
    seed, matches = PLANS[args.plan]
    pool_path, played_path, scored_path = (
        args.dir / name for name in ("pool.json", "games.jsonl", "scored.jsonl"))
    if args.stage == "sample":
        if pool_path.exists():
            raise SystemExit(f"{pool_path} exists; a new pool needs a new --dir")
        exclude = earlier_boards(args.exclude or ())
        fish = probe.StockfishWorkers(probe.stockfish_path(None), 1, depth=DEPTH)
        try:
            pools = sample(probe.iter_games(sys.stdin.buffer), fish, openings_in(matches), 0, exclude)
        finally:
            fish.close()
        args.dir.mkdir(parents=True, exist_ok=True)
        pool_path.write_text(json.dumps(dict(
            run=dict(opening_engine=fish.name, depth=DEPTH, excluded=len(exclude)),
            opening=pools["opening"])))
    elif args.stage == "play":
        pool = json.loads(pool_path.read_text())
        openings = [row["moves"] for row in pool["opening"]]
        if len(openings) < openings_in(matches):
            raise SystemExit(f"{pool_path} has {len(openings)} openings, "
                             f"but --plan {args.plan} needs {openings_in(matches)}")
        settings = client.Maia3Settings(weights_dir=args.weights_dir)
        maia3_pins.verify_weights(settings.weights_path, settings.pin)
        arms = sorted({arm for a, b, _openings in matches for arm in (a, b)})
        run = dict(
            **pool["run"], **engine_info(settings), seed=seed, matches=matches,
            openings_sha256=hashlib.sha256(json.dumps(openings).encode()).hexdigest(),
            options={arm: options(arm, settings) for arm in arms},
        )
        with opening_log(played_path, run) as (done, append):
            asyncio.run(play_ladder(openings[: args.openings], done, append, settings, matches,
                                    args.workers, seed))
    elif args.stage == "judge":
        run, played, _size = read_log(played_path)
        fish = probe.StockfishWorkers(probe.stockfish_path(None), args.workers, depth=DEPTH)
        try:
            run = dict(run, judge=fish.name, game_nodes=GAME_NODES, playable=PLAYABLE, lost=LOST)
            with opening_log(scored_path, run) as (done, append):
                judge_ladder(played, done, append, fish)
        finally:
            fish.close()
    elif args.plan == "spacing-ladder":
        run, rows, _size = read_log(played_path)
        print(json.dumps(dict(run=run, **spacing_ladder_report(rows)), indent=2))
    elif args.plan != "ladder":
        run, rows, _size = read_log(played_path)
        if args.stage1:
            stage1, first, _size = read_log(args.stage1 / "games.jsonl")
            rows, matches = join_rows((stage1, first), (run, rows)), SPACING + matches
            run = dict(stage1=stage1, top=run)
        steps = json.loads(LADDER_RESULT.read_text())["steps"]
        print(json.dumps(dict(run=run, **spacing_report(rows, steps, matches)), indent=2))
    else:
        run, rows, _size = read_log(scored_path)
        print(json.dumps(dict(run=run, **ladder_report(rows)), indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=("sample", "play", "judge", "report"))
    parser.add_argument("--weights-dir", type=Path, default=maia3_pins.default_weights_dir())
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--openings", type=int,
                        help="pilot: how many to sample (64); others: play only the first N")
    parser.add_argument("--positions", type=int, default=768, help="per speed, pilot only")
    parser.add_argument("--plan", choices=("pilot", *PLANS), default="pilot")
    parser.add_argument("--dir", type=Path, help="ladder or spacing files")
    parser.add_argument("--exclude", type=Path, nargs="+",
                        help="ladder or spacing sample: earlier files whose boards to avoid")
    parser.add_argument("--stage1", type=Path, help="spacing-2400 report: the spacing directory")
    args = parser.parse_args()
    if args.openings is None:
        args.openings = 64 if args.plan == "pilot" else openings_in(PLANS[args.plan][1])
    if min(args.workers, args.openings, args.positions) < 1:
        parser.error("workers, openings and positions must be positive")
    if (args.plan in PLANS) != (args.dir is not None):
        parser.error("--plan ladder and spacing need --dir, and the pilot takes none")
    if args.plan.startswith("spacing") and args.stage == "judge":
        parser.error("the spacing plans have no judge stage")
    if (args.plan == "spacing-2400" and args.stage == "report") != (args.stage1 is not None):
        parser.error("the spacing-2400 report needs --stage1, and nothing else takes it")
    if args.plan == "spacing-2400" and args.stage == "sample":
        parser.error("--plan spacing-2400 reuses the spacing pool.json")
    if args.plan == "spacing-ladder" and args.stage == "sample" and not args.exclude:
        parser.error("--plan spacing-ladder needs --exclude with every earlier file")
    if args.plan in PLANS:
        return ladder(args)
    if args.stage != "sample":
        pools = json.load(sys.stdin)
    if args.stage in ("sample", "judge"):
        fish = probe.StockfishWorkers(probe.stockfish_path(None), args.workers, depth=DEPTH)
        try:
            if args.stage == "sample":
                pools = sample(probe.iter_games(sys.stdin.buffer), fish, args.openings, args.positions)
                pools["run"] = dict(opening_engine=fish.name, depth=DEPTH)
            else:
                judge(pools, fish)
                pools["run"].update(judge=fish.name, game_nodes=GAME_NODES,
                                    human_depth=DEPTH, playable=PLAYABLE, lost=LOST)
        finally:
            fish.close()
    elif args.stage == "play":
        settings = client.Maia3Settings(weights_dir=args.weights_dir)
        asyncio.run(play(pools, settings, args.workers))
        pools["run"].update(play_info(settings, args.workers))
    else:
        pools = report(pools)
    print(json.dumps(pools, indent=2 if args.stage == "report" else None))


if __name__ == "__main__":
    main()
