"""Behavior of the offline game pilot. No weights, network or engine required."""

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import chess
import chess.engine
import pytest

from scripts import probe_maia3_games as games


def test_draw_only_after_played_move():
    cycle = ["g1f3", "g8f6", "f3g1", "f6g8"]
    board = games.replay(cycle + cycle[:-1])
    assert board.can_claim_threefold_repetition()
    assert games.end(board) is None
    board.push_uci(cycle[-1])
    assert games.end(board) == "THREEFOLD_REPETITION"
    with pytest.raises(ValueError, match="after game over"):
        games.replay(cycle * 2 + ["e2e4"])
    board = chess.Board("8/8/8/8/8/8/R3K3/6k1 w - - 99 80")
    assert games.end(board) is None
    board.push_uci("a2a3")
    assert games.end(board) == "FIFTY_MOVES"


def test_play_uses_moving_side_settings_and_bounded_history():
    calls = []
    moves = iter(["f2f3", "e7e5", "g2g4", "d8h4"])

    class Engine:
        async def play(self, board, elo, temperature):
            calls.append((elo, temperature, len(board.move_stack)))
            return chess.Move.from_uci(next(moves))

    settings = games.client.Maia3Settings()
    game = asyncio.run(games.play_game(Engine(), settings, [], "1800", "T.75"))
    assert game["end"] == "CHECKMATE"
    assert calls == [(1800, .964, 0), (1800, .75, 1), (1800, .964, 2), (1800, .75, 3)]
    board = games.replay("e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 b5a4 g8f6 e1g1 f8e7".split())
    moves = iter(["f1e1"])
    asyncio.run(games.choose(Engine(), board, "1900", settings))
    assert calls[-1] == (1900, .952, 8)
    assert len(board.move_stack) == 10


class EqualEngine:
    def analyse(self, board, limit, **kwargs):
        return {"score": chess.engine.PovScore(chess.engine.Cp(0), board.turn)}


def test_immediate_mate_is_legal_opportunity_even_when_missed():
    board = games.replay(["f2f3", "e7e5", "g2g4"])
    before = board.fen()
    assert games.mate_in_one(board)
    assert board.fen() == before
    # Black ignores Qh4#, blocking the diagonal with Nf6. The opportunity
    # returns after Nb1 once, then repetition ends the game before a reply.
    cycle = ["g8f6", "b1c3", "f6g8", "c3b1"]
    game = dict(moves=["f2f3", "e7e5", "g2g4"] + cycle * 2, end="THREEFOLD_REPETITION")
    games.judge_game(SimpleNamespace(engine=EqualEngine()), [], game)
    assert game["white_score"] == .5
    assert game["stats"]["white"]["mate1"] == 2
    assert game["stats"]["black"]["mate1"] == 0
    assert game["stats"]["white"]["moves"] == 6


@pytest.mark.parametrize("moves,score", [
    ("f2f3 e7e5 g2g4 d8h4", 0),
    ("e2e4 e7e5 f1c4 b8c6 d1h5 g8f6 h5f7", 1),
])
def test_mate_scored_from_root_movers_perspective(moves, score):
    game = dict(moves=moves.split(), end="CHECKMATE")
    games.judge_game(SimpleNamespace(engine=EqualEngine()), [], game)
    assert game["white_score"] == score
    winner, loser = ("white", "black") if score else ("black", "white")
    assert game["stats"][winner]["decisive"] == 0
    assert game["stats"][loser]["mate"] == 1
    assert game["stats"][loser]["decisive"] == 1


def test_thresholds_and_already_lost_position():
    assert games.errors(-100, -300, False)["decisive"] == 1
    assert games.errors(500, -299, False)["decisive"] == 0
    assert games.errors(10, -400, False)["mate"] == 0
    assert games.errors(-101, -99999, True) == Counter(moves=1, all_mate1=1)
    assert games.errors(0, -99996, False)["mate"] == 1


def test_human_contrasts_use_five_draws_and_one_vote_per_playable_position():
    def row(n, bad, cp=0):
        draws = {a: ["bad"] * bad + ["ok"] * (n - bad) for a in games.ARMS}
        draws["T0"] = ["ok"]
        return dict(rating=1800, before=cp, human="bad", draws=draws,
                    after={"ok": (10, False), "bad": (-500, False)})

    result = games.human_report([row(20, 5), row(5, 0), row(5, 5, -101)])
    assert result["playable"] == 2
    curve = result["arms"]["1800"]
    assert curve["counts"]["playable"] == 10
    assert curve["decisive_rate"][0] == .5
    assert curve["minus_human"][0] == -.5
    assert curve["distinct_in_20"] == [2, 2, 2]
    assert result["arms"]["T0"]["minus_1800"][0] == -.5


def test_matched_colors_are_scored_and_resampled_together():
    def opening(white_score):
        return {"games": [
            dict(white=w, black=b, white_score=white_score, stats={}, end="CHECKMATE")
            for a, b in games.MATCHES for w, b in ((a, b), (b, a))
        ]}

    rows = [opening(1), opening(0)]
    report = games.game_report(rows)
    assert report["adjacent_score"] == [.5, .5, .5]
    for match in report["matches"].values():
        assert match["wdl"] == [2, 0, 2]
        assert match["score"] == [.5, .5, .5]
    rows[0]["games"].pop()
    with pytest.raises(ValueError, match="color pairs"):
        games.game_report(rows)


def test_sample_excludes_old_boards_repeated_movers_and_bot_games(monkeypatch):
    def game(last, name, speed="600+0", **changes):
        headers = dict(Event="Rated game", TimeControl=speed, WhiteElo="1800",
                       BlackElo="1800", White=name, Black="other", Site="example")
        headers.update(changes)
        # Exactly 17 plies leaves only the position at ply 16 to sample.
        moves = f"e4 e5 Nf3 Nc6 Bc4 Nf6 d3 d6 Nc3 Be7 Be3 O-O Qd2 a6 a3 {last} h3"
        text = " { [%clk 0:02:00] } ".join(moves.split())
        return games.probe.PgnGame(headers, text)

    old = game("h6", "old")
    seen = games.probe.candidate_from_game(old, 1800, games.SEED, 0).epd
    monkeypatch.setattr(games, "prior_positions", lambda: {seen})
    pools = games.sample([
        old, game("h5", "bot", WhiteTitle="BOT"), game("b6", "first"),
        game("b6", "second", "180+0"), game("g6", "first", "180+0"),
        game("b5", "third", "180+0"),
    ], None, openings=0, positions=1)
    assert pools["rapid"][0]["moves"][-1] == "b7b6"
    assert pools["blitz"][0]["moves"][-1] == "b7b5"


def test_arms_name_a_bot_level_and_an_optional_temperature():
    settings = games.client.Maia3Settings()
    assert games.options("600", settings) == (600, .72)
    assert games.options("600@0", settings) == (600, 0)
    assert games.options("2600@1", settings) == (2600, 1)
    for bad in ("2300", "600@", "600@nan", "600@-1", "600@3"):
        with pytest.raises(ValueError):
            games.options(bad, settings)


def test_ladder_covers_every_adjacent_pair_of_bot_levels():
    levels = games.client.ELO_BINS
    assert [(int(low), int(high)) for high, low, _n in games.STEPS] == list(zip(levels, levels[1:]))
    # Openings past the old-vs-now count still play every step, in the same order.
    first, last = (games.matches_at(i, games.LADDER) for i in (0, games.LADDER_OPENINGS - 1))
    assert len(first) == len(games.LADDER)
    assert last == first[: len(games.STEPS)]


SMALL = [("800", "600", 3), ("1000", "800", 3), ("600@0", "600", 2)]
OPENINGS = [["e2e4"], ["d2d4"], ["c2c4"]]


@pytest.fixture
def fake_engines(monkeypatch):
    """Engines whose replies depend only on their seed and the calls made so far."""
    started = []

    class Engine:
        def __init__(self, seed):
            self.rng = games.random.Random(seed)

        async def ping(self): ...

        async def quit(self): ...

        async def play(self, board, elo, temperature):
            await asyncio.sleep(0)
            return self.rng.choice(sorted(board.legal_moves, key=str))

    async def open_uci(argv, env):
        seed = int(argv[argv.index("--seed") + 1])
        started.append(seed - games.LADDER_SEED)
        return Engine(seed)

    monkeypatch.setattr(games.client, "open_uci", open_uci)
    return started


def play_small(path, workers, openings=OPENINGS):
    with games.opening_log(path, {"run": 1, "matches": SMALL}) as (done, append):
        asyncio.run(games.play_ladder(openings, done, append, games.client.Maia3Settings(), SMALL, workers))
    return games.read_log(path)[1]


def test_restart_and_worker_count_do_not_change_the_games(tmp_path, fake_engines):
    whole = play_small(tmp_path / "whole", workers=3)
    assert sorted(whole) == [0, 1, 2]
    assert [len(whole[i]["games"]) for i in range(3)] == [6, 6, 4]

    path = tmp_path / "resumed"
    play_small(path, workers=1, openings=OPENINGS[:1])
    with path.open("ab") as handle:
        handle.write(b'{"index": 1, "moves": ["d2')  # killed while writing
    before = path.read_bytes()
    assert sorted(games.read_log(path)[1]) == [0]
    assert path.read_bytes() == before  # reading never changes the file
    fake_engines.clear()
    assert play_small(path, workers=2) == whole
    assert sorted(fake_engines) == [1, 2]
    fake_engines.clear()
    play_small(path, workers=2)
    assert fake_engines == []


def test_log_refuses_another_run_and_duplicate_openings(tmp_path):
    path = tmp_path / "log"
    with games.opening_log(path, {"seed": 1}) as (_done, append):
        append({"index": 0})
    before = path.read_bytes()
    with pytest.raises(ValueError, match="other settings"):
        with games.opening_log(path, {"seed": 2}):
            pass
    assert path.read_bytes() == before
    path.write_bytes(before + b'{"index": 0}\n')
    with pytest.raises(ValueError, match="twice"):
        games.read_log(path)


def scored(outcomes):
    """Rows of SMALL whose first arm scores ``outcomes[opening][match]`` in both colors."""
    return {i: {"games": [
        dict(white=w, black=b, end="CHECKMATE", stats={},
             white_score=value if w == first else 1 - value)
        for (first, second), value in zip(games.matches_at(i, SMALL), values, strict=True)
        for w, b in ((first, second), (second, first))
    ]} for i, values in enumerate(outcomes)}


def test_ladder_report_keeps_unequal_steps_apart():
    result = games.ladder_report(scored([(1, 0, 1), (1, 0, 1), (1, 0)]), SMALL)
    assert {k: v["verdict"] for k, v in result["steps"].items()} == {
        "800 vs 600": "stronger", "1000 vs 800": "reversed"}
    step = result["steps"]["800 vs 600"]
    assert (step["label_gap"], step["label_score"]) == (200, .759747)
    assert step["wdl"] == [6, 0, 0]
    assert step["elo"] == [None] * 3  # a clean sweep has no finite Elo
    old = result["old_vs_now"]["600@0 vs 600"]
    assert old["openings"] == 2
    assert "label_score" not in old
    mixed = games.ladder_report(scored([(1, .5, 1), (0, .5, 1), (.5, .5)]), SMALL)
    assert mixed["steps"]["800 vs 600"]["verdict"] == "flat"
    assert mixed["steps"]["1000 vs 800"]["elo"] == [0, 0, 0]
    assert games.elo_of(1 / (1 + 10 ** -.5)) == 200


def test_ladder_report_refuses_a_partial_or_damaged_run():
    rows = scored([(1, 0, 1), (1, 0, 1), (1, 0)])
    with pytest.raises(ValueError, match="needs openings"):
        games.ladder_report({i: rows[i] for i in (0, 1)}, SMALL)
    rows[2]["games"].pop()
    with pytest.raises(ValueError, match="missing or extra"):
        games.ladder_report(rows, SMALL)


def test_judging_resumes_and_matches_one_pass(tmp_path, fake_engines):
    played = play_small(tmp_path / "games", workers=2)
    judged = []

    class Executor:
        def submit(self, call, fish, moves, game):
            judged.append(moves)
            call(fish, moves, game)
            return SimpleNamespace(result=lambda: None)

    fish = SimpleNamespace(engine=EqualEngine(), executor=Executor())

    def judge(path, rows):
        with games.opening_log(path, {"judge": 1}) as (done, append):
            games.judge_ladder(json.loads(json.dumps(rows), object_hook=int_keys), done, append, fish)
        return games.read_log(path)[1]

    whole = judge(tmp_path / "whole", played)
    judge(tmp_path / "resumed", {0: played[0]})
    judged.clear()
    assert judge(tmp_path / "resumed", played) == whole
    assert ["e2e4"] not in judged
    assert games.ladder_report(whole, SMALL)["steps"]["800 vs 600"]["openings"] == 3


def test_spacing_plays_each_level_against_itself_at_frozen_temperatures():
    assert games.SPACING[:2] == [("800@0.88", "800@0.8", 128), ("800@0.96", "800@0.8", 128)]
    assert games.SPACING[-1] == ("2000@0.78", "2000@0.94", 128)
    assert len(games.SPACING) == 14
    for a, b, _openings in games.SPACING:
        (elo, changed), (same, now) = games.options(a, None), games.options(b, None)
        assert elo == same
        assert now == games.client.temperature_at(games.SPACING_CURVE, elo)
        assert (changed > now) == (elo <= 1000)


def test_slope_recovers_a_known_strength_per_temperature():
    for slope in (-9, -2.5, 3):
        points = [(shift, games.expected_score(slope * shift)) for shift in (-8, -16)]
        assert games.temperature_slope(points) == pytest.approx(slope)


def test_slope_weighs_each_score_by_its_temperature_change():
    # The two scores disagree, so the answer depends on how much each one counts.
    points = [(-8, .7), (-16, .6)]

    def likelihood(slope):
        return sum(score * games.math.log(games.expected_score(slope * shift))
                   + (1 - score) * games.math.log(games.expected_score(-slope * shift))
                   for shift, score in points)

    slope = games.temperature_slope(points)
    assert likelihood(slope) > max(likelihood(slope - .05), likelihood(slope + .05))


def steps_of(gap):
    levels = games.client.ELO_BINS
    return {f"{high} vs {low}": {"elo": [gap(low, high)]} for low, high in zip(levels, levels[1:])}


def test_needed_changes_even_out_the_ladder_and_keep_its_ends():
    even = games.needed_changes(steps_of(lambda low, high: (high - low) / 2))
    assert set(even.values()) == {0}
    # All the strength sits in the first step: 1000 Elo over 2,000 label points.
    front = games.needed_changes(steps_of(lambda low, high: 1000 if low == 600 else 0))
    assert (front[600], front[800], front[1600], front[2600]) == (0, -900, -500, 0)


def test_needed_changes_match_the_plan_on_the_measured_ladder():
    steps = json.loads(games.LADDER_RESULT.read_text())["steps"]
    changes = games.needed_changes(steps)
    assert {elo: round(changes[elo]) for elo in (600, 800, 1400, 1800, 2400, 2600)} == {
        600: 0, 800: -64, 1400: 76, 1800: 75, 2400: -41, 2600: 0}


def test_candidate_uses_few_anchors_and_reaches_every_target():
    slopes = dict.fromkeys(games.SPACING_SHIFTS, -5.0)
    now = {elo: games.client.temperature_at(games.SPACING_CURVE, elo) for elo in games.client.ELO_BINS}
    # A straight line between the ends needs no anchor; one bend needs exactly one.
    for curve in (((600, .72), (2600, .49)), ((600, .72), (1500, .9), (2600, .49))):
        changes = {elo: (games.client.temperature_at(curve, elo) - now[elo]) * -500 for elo in now}
        found = games.candidate_curve(slopes, changes)
        assert found["curve"] == games.client.format_temperature_curve(curve)
        assert all(abs(level["change_needed"] - level["change_predicted"]) <= games.SPACING_TOLERANCE
                   for level in found["levels"].values())
    assert found["levels"][1800]["slope_measured"]
    assert not found["levels"][2400]["slope_measured"]


def test_candidate_refuses_a_slope_that_does_not_weaken():
    slopes = dict.fromkeys(games.SPACING_SHIFTS, -5.0) | {1400: .1}
    with pytest.raises(ValueError, match="not weaker"):
        games.candidate_curve(slopes, dict.fromkeys(games.client.ELO_BINS, 0))


@pytest.mark.parametrize("slope,expected", [(-4, .73), (-2, .79), (-1, .79), (-.1, .79)])
def test_2400_is_never_set_warmer_than_it_was_tested(slope, expected):
    assert [games.options(a, None) for a, _b, _n in games.SPACING_2400] == [(2400, .71), (2400, .79)]
    slopes = dict.fromkeys(games.SPACING_SHIFTS, -5.0) | {2400: slope}
    changes = games.needed_changes(json.loads(games.LADDER_RESULT.read_text())["steps"])
    found = games.candidate_curve(slopes, changes)
    level = found["levels"][2400]
    assert found["capped"] == ([2400] if expected == .79 else [])
    assert level["candidate"] <= games.SPACING_CAPS[2400]
    # A capped level may fall short of its needed change, but only by what the cap costs.
    reachable = (expected - level["now"]) * 100 * slope
    assert abs(level["change_predicted"] - reachable) <= games.SPACING_TOLERANCE + .1


def test_2400_stays_under_its_cap_when_it_is_not_an_anchor():
    slopes = dict.fromkeys(games.SPACING_SHIFTS, -5.0) | {2400: -2.0}
    now = {elo: games.client.temperature_at(games.SPACING_CURVE, elo) for elo in games.client.ELO_BINS}
    # The fewest anchors would run straight from 2200 to 2600 and pass 2400 at 0.845.
    peak = ((600, .72), (2200, 1.2), (2600, .49))
    changes = {elo: (games.client.temperature_at(peak, elo) - now[elo]) * 100
               * games.slope_at(slopes, elo) for elo in now} | {2400: (.78 - .63) * -200}
    found = games.candidate_curve(slopes, changes)
    assert found["capped"] == []
    assert found["levels"][2200]["candidate"] > .79
    assert found["levels"][2400]["candidate"] <= .79


def test_candidate_says_which_levels_leave_their_tested_range():
    # The real slopes: 1800 lands on 0.79, and the coldest tested there was 0.804.
    slopes = {800: -4.4, 1000: -8.5, 1200: -3.9, 1400: -4.2, 1600: -5.7, 1800: -4.4, 2000: -3.7,
              2400: -2.5}
    changes = games.needed_changes(json.loads(games.LADDER_RESULT.read_text())["steps"])
    found = games.candidate_curve(slopes, changes)
    assert found["curve"] == games.client.format_temperature_curve(games.SPACED_CURVE)
    ranges = {elo: level["in_tested_range"] for elo, level in found["levels"].items()}
    assert [elo for elo, inside in ranges.items() if inside is False] == [1800]
    assert ranges[2400] is True
    assert ranges[1100] is None  # never tested


def test_the_2400_run_joins_only_a_run_with_the_same_openings_and_engine():
    run = {"weights": "a", "top_p": 1.0, "matches": [1], "options": {"x": 1}}
    first = {0: {"index": 0, "moves": ["e2e4"], "games": [1, 2]}}
    second = {0: {"index": 0, "moves": ["e2e4"], "games": [3]}}
    other = dict(run, matches=[2], options={"y": 2})
    assert games.join_rows((run, first), (other, second))[0]["games"] == [1, 2, 3]
    assert first[0]["games"] == [1, 2]
    for changed in (dict(other, weights="b"), dict(other, top_p=.9), dict(other, threads=2)):
        with pytest.raises(ValueError, match="other settings: (weights|top_p|threads)"):
            games.join_rows((run, first), (changed, second))
    with pytest.raises(ValueError, match="no games"):
        games.join_rows((run, first), (None, {}))
    second[0]["moves"] = ["d2d4"]
    with pytest.raises(ValueError, match="same openings"):
        games.join_rows((run, first), (other, second))


FOOLS_MATE = "f2f3 e7e5 g2g4 d8h4".split()
SCHOLARS_MATE = "e2e4 e7e5 f1c4 b8c6 d1h5 g8f6 h5f7".split()


def test_spacing_report_scores_games_without_a_judge_and_refuses_broken_ones():
    matches = [("1800@0.884", "1800@0.964", 4), ("1800@0.804", "1800@0.964", 4)]

    def rows():
        # The colder arm wins both colors on three openings of four.
        return {i: {"index": i, "moves": [], "games": [
            dict(white=w, black=b, end="CHECKMATE",
                 moves=SCHOLARS_MATE if (w == cold) == (i < 3) else FOOLS_MATE)
            for cold, now, _n in matches for w, b in ((cold, now), (now, cold))
        ]} for i in range(4)}

    steps = steps_of(lambda low, high: (high - low) / 2)
    result = games.spacing_report(rows(), steps, matches)
    assert result["matches"]["1800@0.884 vs 1800@0.964"]["wdl"] == [6, 0, 2]
    assert result["matches"]["1800@0.804 vs 1800@0.964"]["shift"] == -16
    slope, low, high = result["elo_per_hundredth"][1800]
    assert slope == round(games.temperature_slope([(-8, .75), (-16, .75)]), 2)
    assert low < slope < 0 and slope <= high
    warmer = [("1800@1.044", "1800@0.964", 4)]
    stronger = {i: dict(row, games=[
        dict(game, white=game["white"].replace("0.884", "1.044"), black=game["black"].replace("0.884", "1.044"))
        for game in row["games"][:2]]) for i, row in rows().items()}
    odd = games.spacing_report(stronger, steps, warmer)
    assert odd["elo_per_hundredth"][1800][0] > 0
    assert odd["candidate"] is None
    broken = rows()
    broken[2]["games"][0]["moves"] = SCHOLARS_MATE[:-1]
    with pytest.raises(ValueError, match="incorrect termination"):
        games.spacing_report(broken, steps, matches)
    partial = rows()
    del partial[3]
    with pytest.raises(ValueError, match="needs openings"):
        games.spacing_report(partial, steps, matches)


def test_spacing_games_use_their_own_seed(tmp_path, fake_engines):
    with games.opening_log(tmp_path / "log", {"run": 1}) as (done, append):
        asyncio.run(games.play_ladder(OPENINGS, done, append, games.client.Maia3Settings(),
                                      SMALL, 2, games.SPACING_SEED))
    offset = games.SPACING_SEED - games.LADDER_SEED
    assert sorted(fake_engines) == [offset, offset + 1, offset + 2]


def run_main(monkeypatch, *argv):
    monkeypatch.setattr(games.sys, "argv", ["probe", *map(str, argv)])
    games.main()


@pytest.mark.parametrize("plan", list(games.PLANS))
def test_play_uses_the_seed_and_matches_of_its_plan(plan, tmp_path, monkeypatch, fake_engines):
    seed, matches = games.PLANS[plan]
    monkeypatch.setitem(games.PLANS, plan, (seed, [(*matches[0][:2], 3)]))
    monkeypatch.setattr(games.maia3_pins, "verify_weights", lambda path, pin: None)
    (tmp_path / "pool.json").write_text(json.dumps(
        dict(run={}, opening=[dict(moves=moves) for moves in OPENINGS])))
    run_main(monkeypatch, "play", "--plan", plan, "--dir", tmp_path, "--workers", 1)
    assert [games.LADDER_SEED + offset for offset in fake_engines] == [seed, seed + 1, seed + 2]
    run, rows, _size = games.read_log(tmp_path / "games.jsonl")
    assert run["seed"] == seed
    assert [game["white"] for game in rows[0]["games"]] == list(matches[0][:2])


def test_play_refuses_a_pool_smaller_than_its_plan(tmp_path, monkeypatch, fake_engines):
    assert {plan: games.openings_in(matches) for plan, (_seed, matches) in games.PLANS.items()} == {
        "ladder": 128, "spacing": 128, "spacing-2400": 128, "spacing-ladder": 256}
    (tmp_path / "pool.json").write_text(json.dumps(
        dict(run={}, opening=[dict(moves=["e2e4"])] * 128)))
    with pytest.raises(SystemExit, match="has 128 openings, but --plan spacing-ladder needs 256"):
        run_main(monkeypatch, "play", "--plan", "spacing-ladder", "--dir", tmp_path)
    assert fake_engines == []
    assert not (tmp_path / "games.jsonl").exists()

    given = []

    async def play_ladder(openings, *_rest):
        given.append(len(openings))

    monkeypatch.setattr(games, "play_ladder", play_ladder)
    monkeypatch.setattr(games.maia3_pins, "verify_weights", lambda path, pin: None)
    (tmp_path / "pool.json").write_text(json.dumps(
        dict(run={}, opening=[dict(moves=["e2e4"])] * 256)))
    run_main(monkeypatch, "play", "--plan", "spacing-ladder", "--dir", tmp_path)
    assert given == [256]


def test_sample_excludes_the_boards_of_every_earlier_file(tmp_path, monkeypatch):
    seen = []

    def sample(found, fish, openings, positions, exclude):
        assert openings == 256
        seen.append(exclude)
        return {"opening": [dict(moves=["c2c4"])]}

    monkeypatch.setattr(games, "sample", sample)
    monkeypatch.setattr(games.probe, "iter_games", lambda stream: iter(()))
    monkeypatch.setattr(games.probe, "stockfish_path", lambda path: "fish")
    monkeypatch.setattr(games.probe, "StockfishWorkers",
                        lambda *args, **kwargs: SimpleNamespace(name="fish", close=lambda: None))
    monkeypatch.setattr(games.sys, "stdin", SimpleNamespace(buffer=None))
    pilot, pool, report = (tmp_path / name for name in ("scored.json", "pool.json", "report.json"))
    pilot.write_text(json.dumps(dict(opening=[dict(moves=["e2e4"])], rapid=[dict(moves=["a2a3"])])))
    pool.write_text(json.dumps(dict(opening=[dict(moves=["d2d4"])])))
    report.write_text(json.dumps(dict(run={}, matches={})))

    def go(name, *exclude):
        run_main(monkeypatch, "sample", "--plan", "spacing-ladder", "--dir", tmp_path / name, *exclude)

    go("new", "--exclude", pilot, pool)
    assert seen == [{games.replay([move]).epd() for move in ("e2e4", "a2a3", "d2d4")}]
    with pytest.raises(SystemExit, match="report.json has no openings"):
        go("wrong", "--exclude", pilot, report)
    with pytest.raises(SystemExit):
        go("none")
    assert len(seen) == 1
    assert not (tmp_path / "wrong").exists()


def test_spacing_ladder_plays_both_curves_one_and_two_levels_apart():
    matches = games.SPACING_LADDER
    assert len(matches) == len(set(matches)) == 58
    assert sum(2 * openings for *_arms, openings in matches) == 29_696
    levels = games.client.ELO_BINS
    for curve, found in zip(games.SPACING_CURVES.values(), (matches[:29], matches[29:]), strict=True):
        for a, b, _openings in found:
            (high, warm), (low, cold) = games.options(a, None), games.options(b, None)
            assert levels.index(high) - levels.index(low) in (1, 2)
            assert warm == games.client.temperature_at(curve, high)
            assert cold == games.client.temperature_at(curve, low)


EVEN = {elo: (elo - 600) * .45 for elo in games.client.ELO_BINS}
BUMPY = {elo: gap + (60 if 1000 <= elo <= 1300 else 0) for elo, gap in EVEN.items()}


def means_of(openings=16, noise=.05, **curves):
    """Made-up opening scores for known strengths. Noise is balanced, so means stay exact."""
    rng = games.random.Random(1)
    means = {}
    for curve, strength in curves.items():
        means[curve] = {}
        for high, low in games.level_pairs(1) + games.level_pairs(2):
            shifts = [noise, -noise] * (openings // 2)
            rng.shuffle(shifts)
            score = games.expected_score(strength[high] - strength[low])
            means[curve][high, low] = [score + shift for shift in shifts]
    return means


def test_strengths_are_recovered_from_scores():
    scores = {(high, low): games.expected_score(BUMPY[high] - BUMPY[low])
              for high, low in games.level_pairs(1) + games.level_pairs(2)}
    assert games.strengths(scores) == pytest.approx(BUMPY)
    assert games.strengths(scores, start=EVEN) == pytest.approx(BUMPY)
    # When results disagree the fit balances them: the residuals at each level cancel.
    scores[800, 600] += .1
    fit = games.strengths(scores)
    for elo in games.client.ELO_BINS[1:]:
        assert sum((score - games.expected_score(fit[high] - fit[low])) * ((elo == high) - (elo == low))
                   for (high, low), score in scores.items()) == pytest.approx(0, abs=1e-9)
    with pytest.raises(ValueError, match="do not fix"):
        games.strengths({pair: 1 for pair in scores})


@pytest.fixture
def fewer_draws(monkeypatch):
    """Resample 200 times, which is plenty for made-up results."""
    monkeypatch.setattr(games, "RESAMPLES", 200)


def test_spacing_rule_passes_an_even_candidate(fewer_draws):
    result = games.spacing_rule(means_of(now=BUMPY, candidate=EVEN))
    assert result["passed"]
    assert all(part["passed"] for part in result["rule"].values())
    now, candidate = (result["curves"][name] for name in ("now", "candidate"))
    assert candidate["unevenness"][0] == pytest.approx(0, abs=.1)
    assert now["unevenness"][0] == pytest.approx(30, abs=.1)  # 60 Elo at 4 levels of 16
    assert candidate["levels"][2600]["strength"][0] == 900
    assert result["rule"]["S3"]["even_share"] == 180
    assert all(pair["fits"] for pair in candidate["two_apart"].values())


@pytest.mark.parametrize("now,candidate,failed", [
    (EVEN, {elo: gap + 60 * (1500 < elo < 2000) for elo, gap in EVEN.items()}, {"S1"}),
    (EVEN, EVEN, {"S1"}),
    # 1800 above 1900, with an uneven curve before it so that S1 still passes.
    ({elo: gap + 200 * (900 < elo < 2500) for elo, gap in EVEN.items()},
     EVEN | {1800: EVEN[1900] + 60}, {"S2"}),
    # 1000 to 1400 keeps 80 of its 180 Elo.
    ({elo: gap + 200 * (900 < elo < 2500) for elo, gap in EVEN.items()},
     EVEN | {1000: EVEN[1000] + 50, 1100: EVEN[1100] + 25, 1300: EVEN[1300] - 25,
             1400: EVEN[1400] - 50}, {"S3"}),
    ({elo: gap * 1.3 + 60 * (900 < elo < 1400) for elo, gap in EVEN.items()}, EVEN, {"S4"}),
])
def test_each_part_of_the_spacing_rule_can_fail_alone(now, candidate, failed, fewer_draws):
    result = games.spacing_rule(means_of(now=now, candidate=candidate))
    assert not result["passed"]
    assert {name for name, part in result["rule"].items() if not part["passed"]} == failed


def test_a_slightly_evener_candidate_is_not_enough_when_the_results_are_noisy(fewer_draws):
    slightly = {elo: gap + 10 * (900 < elo < 1400) for elo, gap in EVEN.items()}
    part = games.spacing_rule(means_of(noise=.3, now=slightly, candidate=EVEN))["rule"]["S1"]
    change, _low, high = part["unevenness_change"]
    assert change < 0 < high
    assert not part["passed"]


def test_a_reversed_step_counts_only_beyond_the_interval_for_15_steps(fewer_draws):
    means = means_of(now=BUMPY, candidate=EVEN, openings=64, noise=.2)
    for drop, clearly in ((.06, False), (.12, True)):
        means["candidate"][1900, 1800] = [.5 - drop + shift for shift in [.2, -.2] * 32]
        assert games.estimate(means["candidate"][1900, 1800])[2] < .5  # alone, both look reversed
        part = games.spacing_rule(means)["rule"]["S2"]
        assert part["passed"] is not clearly
        assert part["reversed_steps"] == (["1900 vs 1800"] if clearly else [])


def test_an_uncertain_rise_from_1000_to_1400_does_not_pass(fewer_draws):
    part = games.spacing_rule(means_of(noise=.45, now=BUMPY, candidate=EVEN))["rule"]["S3"]
    rise, low, _high = part["elo_1000_to_1400"]
    assert rise >= part["even_share"] * 2 / 3
    assert low < 0
    assert not part["passed"]


def test_a_ladder_that_may_be_narrower_is_not_clearly_narrower(fewer_draws):
    wider = {elo: gap * 1.02 for elo, gap in EVEN.items()}
    part = games.spacing_rule(means_of(noise=.3, now=wider, candidate=EVEN))["rule"]["S4"]
    change, _low, high = part["width_change"]
    assert change < 0 < high
    assert part["passed"]


def test_both_curves_share_each_resampled_set_of_openings(fewer_draws):
    same = means_of(noise=.3, now=BUMPY)["now"]
    rule = games.spacing_rule({"now": same, "candidate": same})["rule"]
    assert rule["S1"]["unevenness_change"] == [0, 0, 0]
    assert rule["S4"]["width_change"] == [0, 0, 0]


def test_spacing_rule_reports_two_apart_scores_the_fit_cannot_explain(fewer_draws):
    means = means_of(now=BUMPY, candidate=EVEN)
    means["candidate"][2000, 1800] = [score - .15 for score in means["candidate"][2000, 1800]]
    found = games.spacing_rule(means)["curves"]["candidate"]["two_apart"]
    assert not found["2000 vs 1800"]["fits"]
    assert found["1000 vs 600"]["fits"]


def test_spacing_ladder_report_keeps_the_curves_apart(monkeypatch):
    """600 plays at the same temperature under both curves, so only the pair tells them apart."""
    seen = {}
    monkeypatch.setattr(games, "spacing_rule", lambda means: seen.update(means) or {"passed": True})
    now = {match[:2] for match in games.curve_matches(games.SPACING_CURVE)}
    rows = {i: {"index": i, "moves": [], "games": [
        dict(white=w, black=b, end="CHECKMATE",
             # The higher level wins as White only under today's curve, and always as Black.
             moves=SCHOLARS_MATE if w == a and (a, z) in now else FOOLS_MATE)
        for a, z, _n in games.SPACING_LADDER for w, b in ((a, z), (z, a))
    ]} for i in range(games.SPACED_OPENINGS)}
    report = games.spacing_ladder_report(rows)
    assert {score for scores in seen["now"].values() for score in scores} == {1}
    assert {score for scores in seen["candidate"].values() for score in scores} == {.5}
    assert list(seen["candidate"]) == games.level_pairs(1) + games.level_pairs(2)
    assert report["wdl"]["now"]["800@0.8 vs 600@0.72"] == [512, 0, 0]
    assert report["wdl"]["candidate"]["800@0.95 vs 600@0.72"] == [256, 0, 256]
    del rows[5]
    with pytest.raises(ValueError, match="needs openings"):
        games.spacing_ladder_report(rows)


def int_keys(entry):
    return {int(k) if k.isdigit() else k: v for k, v in entry.items()}
