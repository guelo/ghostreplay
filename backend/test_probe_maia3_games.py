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


def int_keys(entry):
    return {int(k) if k.isdigit() else k: v for k, v in entry.items()}
