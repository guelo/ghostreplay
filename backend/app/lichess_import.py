"""Map one game exported by Lichess to the rows an import writes.

Pure: no database and no opening data. The browser uploads the games, so every field
is untrusted. A bad value must become a skipped game here, or it would surface later
as a 500 on the analysis page or as endless polling on History.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import chess
import chess.pgn

from app.centipawn_loss import centipawn_loss
from app.models import encode_uci_line
from app.move_classification import EngineScore, classify_root_alternative
from app.opening_quality import mate_to_cp
from app.rating import MAX_OPPONENT_RATING, MIN_OPPONENT_RATING
from app.terminal_pgn import MAX_DERIVABLE_PLIES

USERNAME_PATTERN = r"[A-Za-z0-9_-]{2,30}"
MAX_CLOCK_DIFFERENCE = timedelta(minutes=5)
MAX_MOVES_CHARS = 8 * 1024
MAX_EVAL_CP = 100_000
# mate_to_cp changes sign at 1000, so a larger count would turn a win into a loss.
MAX_MATE = 500
MAX_LINE_PLIES = 64
# Lichess analyses only the first 300 plies of a longer game (maxPlies in lila's Analyser).
LICHESS_ANALYSED_PLIES = 300
# Targets lie in the first ten full moves (AUTO_RECORDING_MAX_FULL_MOVES, and the part of
# an import the graph learns). The game's first move is never one: Ghost cannot steer to
# the starting position.
TARGET_PLIES = range(1, 20)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# White-relative, as accuracy_v1 scores the starting position.
_INITIAL_CP = 15
_CHECKMATE_CP = 10_000
_SPEEDS = ("blitz", "rapid", "classical", "correspondence")
_ALWAYS_WON = ("mate", "resign", "cheat")
_ALWAYS_DRAWN = ("stalemate", "draw", "insufficientMaterialClaim")
_WON_OR_DRAWN = ("timeout", "outoftime")
_JUDGMENTS = {"Inaccuracy": "inaccuracy", "Mistake": "mistake", "Blunder": "blunder"}


class SkipReason(str, Enum):
    NOT_A_GAME = "not_a_game"
    INVALID_ID = "invalid_id"
    NOT_STANDARD = "not_standard"
    UNSUPPORTED_SPEED = "unsupported_speed"
    NOT_FINISHED = "not_finished"
    INVALID_RESULT = "invalid_result"
    NOT_A_PLAYER = "not_a_player"
    INVALID_DATE = "invalid_date"
    INVALID_MOVES = "invalid_moves"
    NO_ANALYSIS = "no_analysis"
    PARTLY_ANALYSED = "partly_analysed"
    INVALID_ANALYSIS = "invalid_analysis"


@dataclass(frozen=True, slots=True)
class MappedMove:
    """The session_moves columns an import fills, under the same names."""

    move_number: int
    color: str
    move_san: str
    fen_before: str
    fen_after: str
    eval_cp: int
    eval_mate: int | None
    best_move_eval_cp: int
    eval_delta: int
    classification: str
    best_move_uci: str | None = None
    best_move_san: str | None = None
    best_line_uci: str | None = None


@dataclass(frozen=True, slots=True)
class MappedGame:
    external_id: str
    player_color: str
    result: str
    started_at: datetime
    ended_at: datetime
    pgn: str
    speed: str
    termination: str
    opponent_name: str
    opponent_rating: int | None
    player_rating: int | None
    moves: tuple[MappedMove, ...]
    # Index in ``moves`` of the player's move that becomes the Ghost target.
    target_ply: int | None


class _Skip(Exception):
    def __init__(self, reason: SkipReason) -> None:
        self.reason = reason


def external_id_of(item: Any) -> str | None:
    """The game's Lichess id, or None when it has no valid one."""
    value = item.get("id") if isinstance(item, dict) else None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]{8}", value):
        return value
    return None


def map_lichess_game(item: Any, *, username: str, now: datetime) -> MappedGame | SkipReason:
    """The rows for one exported game, or why it is skipped. Never raises on bad input."""
    try:
        return _map_game(item, username, now)
    except _Skip as skip:
        return skip.reason


def _require(condition: bool, reason: SkipReason) -> None:
    if not condition:
        raise _Skip(reason)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _map_game(item: Any, username: str, now: datetime) -> MappedGame:
    _require(isinstance(item, dict), SkipReason.NOT_A_GAME)
    external_id = external_id_of(item)
    if external_id is None:
        raise _Skip(SkipReason.INVALID_ID)
    _require(
        item.get("variant") == "standard" and item.get("initialFen") is None,
        SkipReason.NOT_STANDARD,
    )
    speed, status, winner = item.get("speed"), item.get("status"), item.get("winner")
    _require(speed in _SPEEDS, SkipReason.UNSUPPORTED_SPEED)
    _require(status in _ALWAYS_WON + _ALWAYS_DRAWN + _WON_OR_DRAWN, SkipReason.NOT_FINISHED)
    _require(winner in ("white", "black", None), SkipReason.INVALID_RESULT)
    _require(
        winner is None if status in _ALWAYS_DRAWN
        else winner is not None or status in _WON_OR_DRAWN,
        SkipReason.INVALID_RESULT,
    )
    player_color, player, opponent = _find_player(item.get("players"), username)
    started_at, ended_at = _dates(item, now)

    board, steps = _replay(item.get("moves"))
    is_checkmate = board.is_checkmate()
    _require(is_checkmate == (status == "mate"), SkipReason.INVALID_RESULT)
    if is_checkmate:
        # The side to move is the one that was mated.
        _require(winner == _color(not board.turn), SkipReason.INVALID_RESULT)
    moves = _map_moves(steps, item.get("analysis"), is_checkmate=is_checkmate)

    return MappedGame(
        external_id=external_id,
        player_color=player_color,
        result=_result(status, winner, player_color),
        started_at=started_at,
        ended_at=ended_at,
        pgn=_pgn(board, winner),
        speed=speed,
        termination=status,
        opponent_name=_opponent_name(opponent),
        opponent_rating=_rating(opponent),
        player_rating=_rating(player),
        moves=moves,
        target_ply=next(
            (
                ply for ply in TARGET_PLIES
                if ply < len(moves)
                and moves[ply].color == player_color
                and moves[ply].classification in _JUDGMENTS.values()
                and moves[ply].best_move_san is not None
            ),
            None,
        ),
    )


def _color(turn: chess.Color) -> str:
    return "white" if turn == chess.WHITE else "black"


def _find_player(players: Any, username: str) -> tuple[str, dict, dict]:
    sides = {color: _dict(_dict(players).get(color)) for color in ("white", "black")}
    matching = [
        color for color, side in sides.items()
        if isinstance(user_id := _dict(side.get("user")).get("id"), str)
        and user_id.lower() == username.lower()
    ]
    _require(len(matching) == 1, SkipReason.NOT_A_PLAYER)
    (color,) = matching
    return color, sides[color], sides["black" if color == "white" else "white"]


def _opponent_name(side: dict) -> str:
    name, level = _dict(side.get("user")).get("name"), side.get("aiLevel")
    if isinstance(name, str) and re.fullmatch(USERNAME_PATTERN, name):
        return name
    if _is_int(level) and 1 <= level <= 8:
        return f"Stockfish level {level}"
    return "Anonymous"


def _rating(side: dict) -> int | None:
    rating = side.get("rating")
    if _is_int(rating) and MIN_OPPONENT_RATING <= rating <= MAX_OPPONENT_RATING:
        return rating
    return None


def _dates(item: dict, now: datetime) -> tuple[datetime, datetime]:
    created = item.get("createdAt")
    last_move = item.get("lastMoveAt")
    if last_move is None:
        last_move = created
    _require(_is_int(created) and _is_int(last_move), SkipReason.INVALID_DATE)
    latest = (now + MAX_CLOCK_DIFFERENCE - _EPOCH) // timedelta(milliseconds=1)
    _require(0 <= created <= last_move <= latest, SkipReason.INVALID_DATE)
    # A stored future date would put the import after games that are rated later.
    started_at, ended_at = (
        min(_EPOCH + timedelta(milliseconds=value), now) for value in (created, last_move)
    )
    return started_at, ended_at


def _replay(value: Any) -> tuple[chess.Board, list[tuple[chess.Board, chess.Move]]]:
    """The final board, and each move with the board it was played on."""
    _require(isinstance(value, str) and len(value) <= MAX_MOVES_CHARS, SkipReason.INVALID_MOVES)
    sans = value.split()
    _require(1 <= len(sans) <= MAX_DERIVABLE_PLIES, SkipReason.INVALID_MOVES)
    board = chess.Board()
    steps = _push_sans(board, sans)
    if steps is None:
        raise _Skip(SkipReason.INVALID_MOVES)
    return board, steps


def _push_sans(
    board: chess.Board, sans: list[str]
) -> list[tuple[chess.Board, chess.Move]] | None:
    """Play the moves on ``board``. None when one of them is not legal."""
    steps = []
    for san in sans:
        try:
            move = board.parse_san(san)
        except ValueError:
            return None
        if not move:  # "--" parses as a null move.
            return None
        steps.append((board.copy(stack=False), move))
        board.push(move)
    return steps


def _map_moves(
    steps: list[tuple[chess.Board, chess.Move]], analysis: Any, *, is_checkmate: bool
) -> tuple[MappedMove, ...]:
    _require(isinstance(analysis, list) and bool(analysis), SkipReason.NO_ANALYSIS)
    # Lichess leaves out the entry of a mating move, or writes it as {"mate": 0}.
    if len(analysis) != len(steps) and not (is_checkmate and len(analysis) == len(steps) - 1):
        # The analysis of a long game is sound but stops early. Such a game cannot be
        # imported: History would keep polling for the missing evals.
        cut_off = len(analysis) == LICHESS_ANALYSED_PLIES < len(steps)
        raise _Skip(SkipReason.PARTLY_ANALYSED if cut_off else SkipReason.INVALID_ANALYSIS)
    moves = []
    before_cp = _INITIAL_CP  # White-relative, like every Lichess eval.
    for ply, (board, move) in enumerate(steps):
        mates = is_checkmate and ply == len(steps) - 1
        entry = analysis[ply] if ply < len(analysis) else {"mate": 0}
        after_cp, mate = _evaluation(entry, mate_zero_allowed=mates)
        sign = 1 if board.turn == chess.WHITE else -1
        if mates:
            # Mover-relative +10000 with mate 0 is how a delivered mate is stored
            # everywhere (checkmate_final_ply_backfill); mate_to_cp(0) means the opposite.
            after_cp, mate, entry = sign * _CHECKMATE_CP, 0, {}
        eval_cp, best_eval_cp = sign * after_cp, sign * before_cp
        judged = _judgment(entry)
        after = board.copy(stack=False)
        after.push(move)
        moves.append(MappedMove(
            move_number=board.fullmove_number,
            color=_color(board.turn),
            move_san=board.san(move),
            fen_before=board.fen(),
            fen_after=after.fen(),
            eval_cp=eval_cp,
            eval_mate=None if mate is None else sign * mate,
            best_move_eval_cp=best_eval_cp,
            eval_delta=0 if mates else centipawn_loss(best_eval_cp - eval_cp),
            classification=judged or _unjudged_classification(best_eval_cp, eval_cp, board.turn),
            **(_best_move(board, move, entry) if judged else {}),
        ))
        before_cp = after_cp
    return tuple(moves)


def _evaluation(entry: Any, *, mate_zero_allowed: bool) -> tuple[int, int | None]:
    """White-relative centipawns and mate count after the move."""
    cp, mate = _dict(entry).get("eval"), _dict(entry).get("mate")
    _require((cp is None) != (mate is None), SkipReason.INVALID_ANALYSIS)
    if mate is None:
        _require(_is_int(cp) and abs(cp) <= MAX_EVAL_CP, SkipReason.INVALID_ANALYSIS)
        return cp, None
    _require(_is_int(mate) and abs(mate) <= MAX_MATE, SkipReason.INVALID_ANALYSIS)
    _require(mate != 0 or mate_zero_allowed, SkipReason.INVALID_ANALYSIS)
    return mate_to_cp(mate), mate


def _judgment(entry: dict) -> str | None:
    name = _dict(entry.get("judgment")).get("name")
    return _JUDGMENTS.get(name) if isinstance(name, str) else None


def _unjudged_classification(best_cp: int, played_cp: int, turn: chess.Color) -> str:
    """Never worse than "good", because Lichess saw no mistake, and never "best", because
    it does not say what the best move was."""
    label = classify_root_alternative(
        EngineScore("cp", best_cp), EngineScore("cp", played_cp), _color(turn), False
    )
    return label if label == "excellent" else "good"


def _best_move(board: chess.Board, played: chess.Move, entry: dict) -> dict[str, str | None]:
    """The best-move columns of a judged move; empty when Lichess gave no usable one."""
    value = entry.get("best")
    if not isinstance(value, str):
        return {}
    try:
        best = board.parse_uci(value)
    except ValueError:
        return {}
    # Lichess omits "best" when it was the move played, so an equal one is not usable.
    if not best or best == played:
        return {}
    return {
        "best_move_uci": best.uci(),
        "best_move_san": board.san(best),
        "best_line_uci": _best_line(board, best, entry.get("variation")),
    }


def _best_line(board: chess.Board, best: chess.Move, variation: Any) -> str | None:
    """``variation`` is SAN although ``best`` is UCI."""
    if not isinstance(variation, str):
        return None
    sans = variation.split()
    if not 1 <= len(sans) <= MAX_LINE_PLIES:
        return None
    steps = _push_sans(board.copy(stack=False), sans)
    if steps is None or steps[0][1] != best:
        return None
    return encode_uci_line([move.uci() for _, move in steps])


def _result(status: str, winner: str | None, player_color: str) -> str:
    if winner is None:
        return "draw"
    won = winner == player_color
    if status == "mate":
        return "checkmate_win" if won else "checkmate_loss"
    if status == "resign" and not won:
        return "resign"
    return "win" if won else "loss"


def _pgn(board: chess.Board, winner: str | None) -> str:
    game = chess.pgn.Game.from_board(board)
    game.headers["Result"] = {"white": "1-0", "black": "0-1", None: "1/2-1/2"}[winner]
    return game.accept(chess.pgn.StringExporter(headers=False))
