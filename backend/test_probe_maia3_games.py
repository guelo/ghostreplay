"""Behavior of the offline game pilot. No weights, network or engine required."""

import asyncio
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
