"""Mapping one exported Lichess game to the rows an import writes (g-lichess-import-api).

The games are made up. Writing them is tested in test_lichess_import_api.py.
"""

from __future__ import annotations

import copy
import random
from datetime import datetime, timedelta, timezone

import chess
import pytest

from app.accuracy import expected_total_moves_from_pgn
from app.lichess_import import MappedGame, SkipReason, map_lichess_game
from app.terminal_pgn import MAX_TERMINAL_PGN_BYTES, bounded_replay_pgn_mainline

NOW = datetime(2026, 12, 28, 12, 0, 0, 500_000, tzinfo=timezone.utc)
MISSING = object()
QUIET = "e4 e5 Nf3 Nc6 h3 a6 Bb5 Nf6 d3 d6"
BLACK_MATES = "f3 e5 g4 Qh4#"
WHITE_MATES = "e4 e5 Bc4 Nc6 Qh5 Nf6 Qxf7#"
STALEMATE = (
    "e3 a5 Qh5 Ra6 Qxa5 h5 h4 Rah6 Qxc7 f6 Qxd7+ Kf7 Qxb7 Qd3 Qxb8 Qh7 Qxc8 Kg6 Qe6"
)
# White's 3.h3 with a better move, as Lichess writes it: UCI in best, SAN in variation.
INACCURACY = {
    "eval": -40, "best": "f1b5", "variation": "Bb5 a6 Ba4 Nf6",
    "judgment": {"name": "Inaccuracy", "comment": "Inaccuracy. Bb5 was best."},
}


def millis(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def lichess_game(moves=QUIET, *, entries=None, color="white", ended=None, **changes) -> dict:
    """An exported game of the user "Player_1".

    ``entries`` replaces single analysis entries by ply. ``changes`` replaces top-level
    fields; MISSING removes one.
    """
    ended = ended or NOW - timedelta(days=3)
    player = {"user": {"name": "Player_1", "id": "player_1"}, "rating": 1650}
    opponent = {"user": {"name": "Other-2", "id": "other-2"}, "rating": 1702}
    analysis = [{"eval": 20} for _ in moves.split()]
    for ply, entry in (entries or {}).items():
        analysis[ply] = entry
    game = {
        "id": "abcd1234", "rated": True, "variant": "standard", "speed": "blitz",
        "perf": "blitz", "status": "outoftime", "winner": color,
        "createdAt": millis(ended - timedelta(minutes=9)), "lastMoveAt": millis(ended),
        "players": {
            "white": player if color == "white" else opponent,
            "black": opponent if color == "white" else player,
        },
        "moves": moves, "analysis": analysis,
    }
    game.update(changes)
    return {key: value for key, value in game.items() if value is not MISSING}


def mapped(game: dict) -> MappedGame:
    result = map_lichess_game(game, username="Player_1", now=NOW)
    assert isinstance(result, MappedGame), result
    return result


def test_evals_are_stored_from_the_movers_side():
    game = mapped(lichess_game(entries={
        0: {"eval": 30}, 1: {"eval": 45}, 2: {"mate": 3}, 3: {"mate": -2}, 4: {"eval": -1500},
    }))
    assert [
        (m.color, m.eval_cp, m.eval_mate, m.best_move_eval_cp, m.eval_delta)
        for m in game.moves[:6]
    ] == [
        ("white", 30, None, 15, 0),  # 15 is the starting position.
        ("black", -45, None, -30, 15),
        ("white", 9970, 3, 45, 0),
        ("black", 9980, 2, -9970, 0),
        ("white", -1500, None, -9980, 0),
        ("black", -20, None, 1500, 1000),  # The loss is capped.
    ]
    assert [m.move_number for m in game.moves[:4]] == [1, 1, 2, 2]


@pytest.mark.parametrize("color, plies", [("white", (4, 6)), ("black", (3, 5))])
def test_judged_moves_keep_the_best_move_and_the_first_is_the_target(color, plies):
    lines = {
        3: ("b8c6", "g8f6", "Nf6 d3"), 5: ("a7a6", "g8f6", "Nf6 d3"),
        4: ("h2h3", "f1b5", "Bb5 a6 Ba4"), 6: ("f1b5", "d2d4", "d4 exd4"),
    }
    names = dict(zip(plies, ("Mistake", "Blunder")))
    game = mapped(lichess_game(color=color, entries={
        ply: {"eval": 20, "best": lines[ply][1], "variation": lines[ply][2],
              "judgment": {"name": name}}
        for ply, name in names.items()
    }))
    assert game.player_color == color
    assert game.target_ply == plies[0]
    first = game.moves[plies[0]]
    assert first.classification == "mistake"
    assert first.best_move_uci == lines[plies[0]][1]
    assert first.best_move_san == lines[plies[0]][2].split()[0]
    assert game.moves[plies[1]].classification == "blunder"
    for ply, move in enumerate(game.moves):
        assert (move.best_move_uci is not None) == (ply in plies)


@pytest.mark.parametrize("ply", [2, 3])
def test_an_unjudged_move_is_never_worse_than_good_and_has_no_best_move(ply):
    # A loss of 80 cp is 0.15 of win chance, an inaccuracy on our own ladder.
    sign = 1 if ply % 2 == 0 else -1
    entry = {"eval": 20 - sign * 80, "best": "a2a3", "variation": "a3"}
    loss = mapped(lichess_game(entries={ply: entry})).moves[ply]
    assert (loss.classification, loss.eval_delta) == ("good", 80)
    assert (loss.best_move_uci, loss.best_move_san, loss.best_line_uci) == (None, None, None)
    gain = mapped(lichess_game(entries={ply: {"eval": 20 + sign * 80}})).moves[ply]
    assert (gain.classification, gain.eval_delta) == ("excellent", 0)


@pytest.mark.parametrize("name", ["Brilliant", "inaccuracy", None, 3, ["Blunder"], {}])
def test_an_unknown_judgment_is_no_judgment(name):
    entry = {**INACCURACY, "judgment": {"name": name}}
    game = mapped(lichess_game(entries={4: entry}))
    assert game.moves[4].classification in ("good", "excellent")
    assert game.moves[4].best_move_uci is None
    assert game.target_ply is None


@pytest.mark.parametrize("moves, best, variation, expected", [
    ("e4 e5 Nf3 Nc6 Bb5 a6 h3", "e1g1", "O-O Nf6 d4", "e1g1 g8f6 d2d4"),
    # Lichess can also write castling as the king taking the rook.
    ("e4 e5 Nf3 Nc6 Bb5 a6 h3", "e1h1", "O-O Nf6 d4", "e1g1 g8f6 d2d4"),
    ("a4 b5 axb5 a6 bxa6 h6 a7 h5 h3", "a7b8q", "axb8=Q Rxb8", "a7b8q a8b8"),
])
def test_the_best_line_is_stored_as_uci(moves, best, variation, expected):
    last = len(moves.split()) - 1
    entry = {**INACCURACY, "best": best, "variation": variation}
    move = mapped(lichess_game(moves, entries={last: entry})).moves[last]
    assert move.best_line_uci == expected
    assert move.best_move_uci == expected.split()[0]
    assert move.best_move_san == variation.split()[0]


@pytest.mark.parametrize("variation", [
    MISSING, None, "", 7, ["Bb5"], "Bb5 Qxh8", "Bb5 --", "Bb5 0000", "nonsense",
    "Bc4 a6",  # does not start with best
    "Bb5 " + "Nf6 Ng1 Ng8 Nf3 " * 16,
])
def test_an_unusable_line_keeps_the_best_move(variation):
    entry = {k: v for k, v in {**INACCURACY, "variation": variation}.items() if v is not MISSING}
    game = mapped(lichess_game(entries={4: entry}))
    assert game.moves[4].best_line_uci is None
    assert game.moves[4].best_move_uci == "f1b5"
    assert game.target_ply == 4


@pytest.mark.parametrize("best", [
    MISSING, None, 5, ["f1b5"], "", "0000", "Bb5", "f1b6", "a1a8",
    "h2h3",  # the move that was played
])
def test_without_a_usable_best_move_the_next_judged_move_is_the_target(best):
    entry = {k: v for k, v in {**INACCURACY, "best": best}.items() if v is not MISSING}
    later = {**INACCURACY, "best": "d2d4", "variation": "d4 exd4"}
    game = mapped(lichess_game(entries={4: entry, 6: later}))
    move = game.moves[4]
    assert move.classification == "inaccuracy"
    assert (move.best_move_uci, move.best_move_san, move.best_line_uci) == (None, None, None)
    assert game.target_ply == 6


def test_targets_lie_in_the_first_ten_moves_but_not_on_the_first():
    # Knights go back and forth: 24 plies in which a pawn move is always possible.
    moves = " ".join(["Nf3 Nf6 Ng1 Ng8"] * 6)

    def target(color, *plies):
        judged = {
            ply: {"eval": 20, "best": "a2a3" if ply % 2 == 0 else "a7a6",
                  "judgment": {"name": "Blunder"}}
            for ply in plies
        }
        return mapped(lichess_game(moves, color=color, entries=judged)).target_ply

    assert target("white", 0) is None
    assert target("white", 0, 18) == 18
    assert target("white", 20) is None
    assert target("black", 1) == 1
    assert target("black", 19) == 19
    assert target("black", 21) is None
    assert target("black", 4) is None  # the opponent's mistake


@pytest.mark.parametrize("moves, color, result", [
    (BLACK_MATES, "black", "checkmate_win"), (BLACK_MATES, "white", "checkmate_loss"),
    (WHITE_MATES, "white", "checkmate_win"), (WHITE_MATES, "black", "checkmate_loss"),
])
@pytest.mark.parametrize("last_entry", [
    None, {"mate": 0}, {"mate": 0, "judgment": {"name": "Blunder"}, "best": "a2a3"},
])
def test_a_mating_move_is_stored_as_a_win_for_the_mover(moves, color, result, last_entry):
    game = lichess_game(
        moves, color=color, status="mate", winner="white" if moves == WHITE_MATES else "black"
    )
    game["analysis"].pop()
    if last_entry is not None:
        game["analysis"].append(last_entry)
    done = mapped(game)
    last = done.moves[-1]
    assert (last.eval_cp, last.eval_mate, last.eval_delta) == (10_000, 0, 0)
    assert last.classification == "excellent"
    assert done.result == result
    assert done.termination == "mate"


def test_a_stalemate_is_a_draw_and_needs_every_entry():
    game = lichess_game(STALEMATE, status="stalemate", winner=MISSING)
    assert mapped(game).result == "draw"
    game["analysis"].pop()
    assert map_lichess_game(game, username="Player_1", now=NOW) is SkipReason.INVALID_ANALYSIS


@pytest.mark.parametrize("status, winner, color, result", [
    ("resign", "white", "white", "win"),
    ("resign", "white", "black", "resign"),
    ("outoftime", "black", "black", "win"),
    ("outoftime", "black", "white", "loss"),
    ("outoftime", None, "white", "draw"),
    ("timeout", "white", "white", "win"),
    ("timeout", MISSING, "white", "draw"),
    ("cheat", "white", "black", "loss"),
    ("draw", MISSING, "white", "draw"),
    ("insufficientMaterialClaim", MISSING, "black", "draw"),
])
def test_results(status, winner, color, result):
    game = mapped(lichess_game(color=color, status=status, winner=winner))
    assert (game.result, game.termination) == (result, status)


@pytest.mark.parametrize("side, name, rating", [
    ({"user": {"name": "Other-2", "id": "other-2"}, "rating": 1}, "Other-2", 1),
    ({"user": {"name": "Other-2", "id": "other-2"}, "rating": 4000}, "Other-2", 4000),
    ({"user": {"name": "Other-2", "id": "other-2"}}, "Other-2", None),
    ({"aiLevel": 5}, "Stockfish level 5", None),
    ({"aiLevel": 9}, "Anonymous", None),
    ({"aiLevel": True}, "Anonymous", None),
    ({}, "Anonymous", None),
    (None, "Anonymous", None),
    ({"user": {"name": "<b>x</b>"}, "rating": 0}, "Anonymous", None),
    ({"user": {"name": "Other-2\n"}, "rating": 4001}, "Anonymous", None),
    ({"user": {"name": ["x"]}, "rating": True}, "Anonymous", None),
    ({"user": "Other-2", "rating": 1500.5}, "Anonymous", None),
])
def test_the_opponent(side, name, rating):
    game = lichess_game()
    game["players"]["black"] = side
    done = mapped(game)
    assert (done.opponent_name, done.opponent_rating) == (name, rating)
    assert done.player_rating == 1650


def test_dates():
    past = mapped(lichess_game(createdAt=1_500_000_000_123, lastMoveAt=1_500_000_600_456))
    assert past.started_at == datetime(2017, 7, 14, 2, 40, 0, 123_000, tzinfo=timezone.utc)
    assert past.ended_at == datetime(2017, 7, 14, 2, 50, 0, 456_000, tzinfo=timezone.utc)
    unfinished = mapped(lichess_game(createdAt=1_500_000_000_123, lastMoveAt=MISSING))
    assert unfinished.ended_at == unfinished.started_at == past.started_at
    # A clock up to five minutes ahead is accepted, but no future date is stored.
    limit = millis(NOW) + 5 * 60 * 1000
    ahead = mapped(lichess_game(createdAt=limit - 1000, lastMoveAt=limit))
    assert ahead.started_at == ahead.ended_at == NOW


@pytest.mark.parametrize("plies, entries, reason", [
    (302, 300, SkipReason.PARTLY_ANALYSED),
    (400, 300, SkipReason.PARTLY_ANALYSED),
    (301, 300, SkipReason.PARTLY_ANALYSED),
    (400, 299, SkipReason.INVALID_ANALYSIS),
    (400, 301, SkipReason.INVALID_ANALYSIS),
    (298, 300, SkipReason.INVALID_ANALYSIS),
])
def test_a_game_longer_than_lichess_analyses_has_its_own_reason(plies, entries, reason):
    moves = " ".join((["Nf3", "Nf6", "Ng1", "Ng8"] * 100)[:plies])
    game = lichess_game(moves, analysis=[{"eval": 20}] * entries)
    assert map_lichess_game(game, username="Player_1", now=NOW) is reason


def test_a_checkmate_just_past_the_analysis_limit_is_complete():
    # 301 plies with 300 entries: only the mating move has none, as in any checkmate.
    moves = " ".join(["Nf3 Nf6 Ng1 Ng8"] * 73 + ["a3 a6", WHITE_MATES])
    game = mapped(lichess_game(moves, status="mate", analysis=[{"eval": 20}] * 300))
    assert len(game.moves) == 301
    assert game.moves[-1].eval_mate == 0


def test_the_pgn_holds_the_moves_and_nothing_from_the_upload():
    # 600 plies, the longest game accepted.
    game = mapped(lichess_game(
        " ".join(["Nf3 Nf6 Ng1 Ng8"] * 150), pgn="[Event \"x\"]", clocks=[1], opening={"name": "x"}
    ))
    assert "[" not in game.pgn and "{" not in game.pgn
    assert game.pgn.endswith("1-0")
    assert len(game.pgn.encode()) < MAX_TERMINAL_PGN_BYTES
    assert expected_total_moves_from_pgn(game.pgn) == len(game.moves) == 600
    replayed = bounded_replay_pgn_mainline(game.pgn)
    assert [(r.move_number, r.color, r.san, r.fen_before, r.fen_after) for r in replayed] == [
        (m.move_number, m.color, m.move_san, m.fen_before, m.fen_after) for m in game.moves
    ]


def _with(**changes):
    return lambda: lichess_game(**changes)


def _with_entry(entry, ply=4):
    return lambda: lichess_game(entries={ply: entry})


def _with_players(change):
    def build():
        game = lichess_game()
        change(game["players"])
        return game
    return build


def _with_analysis(change):
    def build():
        game = lichess_game()
        game["analysis"] = change(game["analysis"])
        return game
    return build


def _mate(**changes):
    return lambda: lichess_game(
        **{"moves": BLACK_MATES, "status": "mate", "winner": "black", **changes}
    )


def _early_mate_zero():
    game = _mate()()
    game["analysis"][1] = {"mate": 0}
    return game


BAD_GAMES = [
    ("a number", lambda: 7, SkipReason.NOT_A_GAME),
    ("null", lambda: None, SkipReason.NOT_A_GAME),
    ("a list", lambda: [lichess_game()], SkipReason.NOT_A_GAME),
    ("no id", _with(id=MISSING), SkipReason.INVALID_ID),
    ("a list as id", _with(id=["abcd1234"]), SkipReason.INVALID_ID),
    ("a short id", _with(id="abcd123"), SkipReason.INVALID_ID),
    ("a long id", _with(id="abcd12345"), SkipReason.INVALID_ID),
    ("an id with a newline", _with(id="abcd1234\n"), SkipReason.INVALID_ID),
    ("an id with a slash", _with(id="abcd/234"), SkipReason.INVALID_ID),
    ("a variant", _with(variant="chess960"), SkipReason.NOT_STANDARD),
    ("no variant", _with(variant=MISSING), SkipReason.NOT_STANDARD),
    ("a custom start", _with(initialFen=chess.STARTING_FEN), SkipReason.NOT_STANDARD),
    ("bullet", _with(speed="bullet"), SkipReason.UNSUPPORTED_SPEED),
    ("a list as speed", _with(speed=["blitz"]), SkipReason.UNSUPPORTED_SPEED),
    *((status, _with(status=status), SkipReason.NOT_FINISHED) for status in (
        "created", "started", "aborted", "noStart", "unknownFinish", "variantEnd", None,
    )),
    ("no winner of a resignation", _with(status="resign", winner=MISSING),
     SkipReason.INVALID_RESULT),
    ("a winner of a draw", _with(status="draw"), SkipReason.INVALID_RESULT),
    ("an unknown winner", _with(winner="green"), SkipReason.INVALID_RESULT),
    ("a dict as winner", _with(winner={}), SkipReason.INVALID_RESULT),
    ("mate without checkmate", _with(status="mate"), SkipReason.INVALID_RESULT),
    ("checkmate without mate", _mate(status="resign"), SkipReason.INVALID_RESULT),
    ("mate by the loser", _mate(winner="white"), SkipReason.INVALID_RESULT),
    ("someone else's game", _with_players(lambda p: p["white"]["user"].update(id="else")),
     SkipReason.NOT_A_PLAYER),
    ("the user on both sides", _with_players(lambda p: p.update(black=p["white"])),
     SkipReason.NOT_A_PLAYER),
    ("no players", _with(players=MISSING), SkipReason.NOT_A_PLAYER),
    ("a number as user id", _with_players(lambda p: p["white"]["user"].update(id=5)),
     SkipReason.NOT_A_PLAYER),
    ("no start", _with(createdAt=MISSING), SkipReason.INVALID_DATE),
    ("a negative start", _with(createdAt=-1), SkipReason.INVALID_DATE),
    ("a decimal start", _with(createdAt=1.5e12), SkipReason.INVALID_DATE),
    ("a text date", _with(lastMoveAt="1500000000000"), SkipReason.INVALID_DATE),
    ("an end before the start", _with(lastMoveAt=1), SkipReason.INVALID_DATE),
    ("a future end", _with(lastMoveAt=millis(NOW) + 5 * 60 * 1000 + 1), SkipReason.INVALID_DATE),
    ("a huge date", _with(lastMoveAt=10**400), SkipReason.INVALID_DATE),
    ("no moves", _with(moves=""), SkipReason.INVALID_MOVES),
    ("only spaces", _with(moves="   "), SkipReason.INVALID_MOVES),
    ("a list of moves", lambda: {**lichess_game(), "moves": ["e4"]}, SkipReason.INVALID_MOVES),
    ("601 plies", _with(moves=" ".join(["Nf3 Nf6 Ng1 Ng8"] * 150 + ["e4"])),
     SkipReason.INVALID_MOVES),
    ("too much text", _with(moves="e4" + " " * 8192), SkipReason.INVALID_MOVES),
    ("an illegal move", _with(moves="e4 e5 Ke3"), SkipReason.INVALID_MOVES),
    ("nonsense", _with(moves="e4 e5 hello"), SkipReason.INVALID_MOVES),
    ("a null move", _with(moves="e4 -- d4 d5"), SkipReason.INVALID_MOVES),
    ("a move after mate", _mate(moves=BLACK_MATES + " a3"), SkipReason.INVALID_MOVES),
    ("no analysis", _with(analysis=MISSING), SkipReason.NO_ANALYSIS),
    ("an empty analysis", _with(analysis=[]), SkipReason.NO_ANALYSIS),
    ("a dict as analysis", _with(analysis={"eval": 1}), SkipReason.NO_ANALYSIS),
    ("one entry short", _with_analysis(lambda a: a[:-1]), SkipReason.INVALID_ANALYSIS),
    ("one entry more", _with_analysis(lambda a: a + a[:1]), SkipReason.INVALID_ANALYSIS),
    ("mate, two entries short", lambda: {**_mate()(), "analysis": [{"eval": 1}] * 2},
     SkipReason.INVALID_ANALYSIS),
    *((f"the entry {entry}", _with_entry(entry), SkipReason.INVALID_ANALYSIS) for entry in (
        {}, None, 5, {"eval": 20, "mate": 3}, {"eval": True}, {"mate": True}, {"eval": 1.5},
        {"eval": "20"}, {"eval": 100_001}, {"eval": -100_001}, {"mate": 501}, {"mate": -501},
        {"mate": 0},
    )),
    ("mate 0 on the last ply without checkmate", _with_entry({"mate": 0}, ply=9),
     SkipReason.INVALID_ANALYSIS),
    ("mate 0 before a checkmate", _early_mate_zero, SkipReason.INVALID_ANALYSIS),
]


@pytest.mark.parametrize("build, reason", [
    pytest.param(build, reason, id=name) for name, build, reason in BAD_GAMES
])
def test_a_bad_game_is_skipped_with_a_reason(build, reason):
    assert map_lichess_game(build(), username="Player_1", now=NOW) is reason


@pytest.mark.parametrize("change", [
    {"eval": 100_000}, {"eval": -100_000}, {"mate": 500}, {"mate": -500},
])
def test_evals_at_the_limits_are_accepted(change):
    assert mapped(lichess_game(entries={4: change})).moves[4].move_san == "h3"


def test_no_damaged_game_raises():
    """Any value may be replaced by any other JSON value."""
    junk = [None, True, -1, 0, 1.5, 10**30, float("nan"), "", "x", "0000", "--", [], [[]], {}]
    base = lichess_game(entries={4: INACCURACY})
    rng = random.Random(1)

    def paths(node, prefix=()):
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in items:
            yield (*prefix, key)
            if isinstance(value, (dict, list)):
                yield from paths(value, (*prefix, key))

    outcomes = set()
    for path in paths(base):
        for value in [*junk, rng.choice(junk)]:
            game = copy.deepcopy(base)
            parent = game
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = value
            outcomes.add(type(map_lichess_game(game, username="Player_1", now=NOW)))
    assert outcomes == {MappedGame, SkipReason}
