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
    if not game["end"] or end(board) != game["end"]:
        raise ValueError("incomplete game or incorrect termination")
    game["stats"] = stats
    game["white_score"] = float(not board.turn) if board.is_checkmate() else 0.5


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
    draws = [statistics.fmean(rng.choices(values, k=len(values))) for _ in range(4000)]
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


async def play_opening(index, opening, settings, matches):
    """A fresh engine seeded by the opening, so neither workers nor restarts change its games."""
    argv, env = client.engine_command(settings, settings.weights_path, LADDER_SEED + index)
    async with asyncio.timeout(180):
        engine = await client.open_uci(argv, env)
    try:
        async with asyncio.timeout(180):
            await engine.ping()
        return [await play_game(engine, settings, opening, white, black)
                for a, b in matches_at(index, matches) for white, black in ((a, b), (b, a))]
    finally:
        await engine.quit()


async def play_ladder(openings, done, append, settings, matches, workers):
    todo = iter([i for i in range(len(openings)) if i not in done])
    started = time.monotonic()
    plies = 0

    async def worker():
        nonlocal plies
        for i in todo:
            games = await play_opening(i, openings[i], settings, matches)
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


def ladder_report(rows, matches=None):
    """Steps are 100 or 200 Elo, so they are never averaged. Refuses a partial run."""
    matches = LADDER if matches is None else matches
    needed = max(openings for *_arms, openings in matches)
    if sorted(rows) != list(range(needed)):
        raise ValueError(f"the ladder needs openings 0 to {needed - 1}, found {len(rows)}")
    pairs = {(a, b): [] for a, b, _openings in matches}
    for index, row in sorted(rows.items()):
        here = matches_at(index, matches)
        if len(row["games"]) != 2 * len(here):
            raise ValueError(f"opening {index} has missing or extra games")
        for j, match in enumerate(here):
            pairs[match].append(row["games"][2 * j : 2 * j + 2])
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


def ladder(args):
    pool_path, played_path, scored_path = (
        args.dir / name for name in ("pool.json", "games.jsonl", "scored.jsonl"))
    if args.stage == "sample":
        if pool_path.exists():
            raise SystemExit(f"{pool_path} exists; a new pool needs a new --dir")
        exclude = frozenset()
        if args.exclude:
            pilot = json.loads(args.exclude.read_text())
            exclude = frozenset(replay(row["moves"]).epd()
                                for key in ("opening", *SPEEDS) for row in pilot[key])
        fish = probe.StockfishWorkers(probe.stockfish_path(None), 1, depth=DEPTH)
        try:
            pools = sample(probe.iter_games(sys.stdin.buffer), fish, LADDER_OPENINGS, 0, exclude)
        finally:
            fish.close()
        args.dir.mkdir(parents=True, exist_ok=True)
        pool_path.write_text(json.dumps(dict(
            run=dict(opening_engine=fish.name, depth=DEPTH, excluded=len(exclude)),
            opening=pools["opening"])))
    elif args.stage == "play":
        pool = json.loads(pool_path.read_text())
        openings = [row["moves"] for row in pool["opening"]]
        settings = client.Maia3Settings(weights_dir=args.weights_dir)
        maia3_pins.verify_weights(settings.weights_path, settings.pin)
        arms = sorted({arm for a, b, _openings in LADDER for arm in (a, b)})
        run = dict(
            **pool["run"], **engine_info(settings), seed=LADDER_SEED, matches=LADDER,
            openings_sha256=hashlib.sha256(json.dumps(openings).encode()).hexdigest(),
            options={arm: options(arm, settings) for arm in arms},
        )
        with opening_log(played_path, run) as (done, append):
            asyncio.run(play_ladder(openings[: args.openings], done, append, settings, LADDER, args.workers))
    elif args.stage == "judge":
        run, played, _size = read_log(played_path)
        fish = probe.StockfishWorkers(probe.stockfish_path(None), args.workers, depth=DEPTH)
        try:
            run = dict(run, judge=fish.name, game_nodes=GAME_NODES, playable=PLAYABLE, lost=LOST)
            with opening_log(scored_path, run) as (done, append):
                judge_ladder(played, done, append, fish)
        finally:
            fish.close()
    else:
        run, rows, _size = read_log(scored_path)
        print(json.dumps(dict(run=run, **ladder_report(rows)), indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=("sample", "play", "judge", "report"))
    parser.add_argument("--weights-dir", type=Path, default=maia3_pins.default_weights_dir())
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--openings", type=int,
                        help="pilot: how many to sample (64); ladder: play only the first N")
    parser.add_argument("--positions", type=int, default=768, help="per speed, pilot only")
    parser.add_argument("--plan", choices=("pilot", "ladder"), default="pilot")
    parser.add_argument("--dir", type=Path, help="ladder files")
    parser.add_argument("--exclude", type=Path, help="ladder sample: a pilot file whose boards to avoid")
    args = parser.parse_args()
    if args.openings is None:
        args.openings = 64 if args.plan == "pilot" else LADDER_OPENINGS
    if min(args.workers, args.openings, args.positions) < 1:
        parser.error("workers, openings and positions must be positive")
    if (args.plan == "ladder") != (args.dir is not None):
        parser.error("--plan ladder needs --dir, and the pilot takes none")
    if args.plan == "ladder":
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
