"""Offline full-game and paired human-move pilot. Run from backend with
python -m scripts.probe_maia3_games. See docs/analysis/maia3-game-calibration-2026-12-15.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
from collections import Counter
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


def sample(games, fish, openings, positions):
    """Take disjoint games in dump order. Never persist names or game IDs."""
    seen = prior_positions()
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
    elo = int(arm)
    return elo, settings.temperature_for(elo)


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


def estimate(values):
    """Point estimate and pointwise percentile interval over independent units."""
    if not values:
        return None
    rng = random.Random(SEED)
    draws = [statistics.fmean(rng.choices(values, k=len(values))) for _ in range(4000)]
    return [round(v, 6) for v in (statistics.fmean(values), *probe.interval(draws))]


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
        totals = {a: Counter(), b: Counter()}
        scores = []
        pair_means = []
        for i, row in enumerate(openings):
            white, black = row["games"][2 * j : 2 * j + 2]
            pair = [white["white_score"], 1 - black["white_score"]]
            scores.extend(pair)
            pair_means.append(statistics.fmean(pair))
            if a not in DIAGNOSTICS:
                adjacent[i] += pair_means[-1] / (len(LEVELS) - 1)
            for game in (white, black):
                endings[game["end"]] += 1
                for color, stats in game["stats"].items():
                    totals[game[color]].update(stats)
                    for key in ("decisive", "mate", "mate1", "all_mate1"):
                        totals[game[color]]["games_with_" + key] += int(stats[key] > 0)
        contrasts[f"{a} vs {b}"] = dict(
            wdl=[scores.count(x) for x in (1, 0.5, 0)],
            score=estimate(pair_means),
            totals=totals,
        )
    return dict(openings=len(openings), endings=endings, adjacent_score=estimate(adjacent),
                matches=contrasts)


def report(pools):
    return dict(run=pools["run"], games=game_report(pools["opening"]),
                **{speed: human_report(pools[speed]) for speed in SPEEDS})


def play_info(settings, workers):
    return dict(
        commit=maia3_pins.UPSTREAM_COMMIT, model=settings.model,
        weights=settings.pin.sha256, top_p=settings.top_p, threads=settings.threads,
        workers=workers, seed=SEED,
        options={arm: options(arm, settings) for arm in (*map(str, LEVELS), *DIAGNOSTICS)},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("sample", "play", "judge", "report"))
    parser.add_argument("--weights-dir", type=Path, default=maia3_pins.default_weights_dir())
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--openings", type=int, default=64)
    parser.add_argument("--positions", type=int, default=768, help="per speed")
    args = parser.parse_args()
    if min(args.workers, args.openings, args.positions) < 1:
        parser.error("workers, openings and positions must be positive")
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
