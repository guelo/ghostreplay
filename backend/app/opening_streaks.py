"""Best streak per opening: engine-best moves in a row, counted from the opening.

A run opens when the board reaches a registered opening position, grows with each
later player move classified "best", and ends at the first classified player move
that is not. The record for an opening is the longest run over a player's normal
games. See docs/features/stats-metrics.md for the player-facing rule.

Records are derived from saved moves on every request; nothing is stored.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from functools import lru_cache
from typing import Literal

from sqlalchemy import String, cast, func, select
from sqlalchemy.orm import Session

from app.fen import normalize_fen
from app.models import GameSession, SessionMove
from app.opening_roots import OpeningRoots
from app.session_contracts import ply_after_expr, visible_session_filter

PlayerColor = Literal["white", "black"]

# (color, fen_after, classification)
StreakMove = tuple[str, str | None, str | None]


def _without_en_passant(fen: str) -> str:
    """Placement, side to move and castling: the FEN fields that need no parsing."""
    return " ".join(fen.split(" ", 3)[:3])


@lru_cache(maxsize=1)
def _opening_prefixes(roots: OpeningRoots) -> frozenset[str]:
    """Every registered opening key without its en passant field.

    Cached for the process's one registry, which is immutable and compared by
    identity.
    """
    return frozenset(
        _without_en_passant(root.opening_key)
        for family in roots.get_families()
        for root in roots.get_family(family)
    )


def _opening_key_at(
    fen: str | None, roots: OpeningRoots, prefixes: frozenset[str]
) -> str | None:
    """The registered opening at this position, or None.

    Normalizing parses a board, and most positions are not openings, so positions
    that cannot match on the plain fields are rejected first.
    """
    if not fen or _without_en_passant(fen) not in prefixes:
        return None
    try:
        key = normalize_fen(fen)
    except (ValueError, IndexError):
        return None
    return key if roots.get_root(key) is not None else None


def opening_streaks_for_line(
    moves: Iterable[StreakMove], player_color: str, roots: OpeningRoots
) -> dict[str, int]:
    """Longest run per opening in one game, whose moves are given in played order.

    An opening followed by no classified player move is omitted. One whose first
    classified player move was not best gets 0.
    """
    prefixes = _opening_prefixes(roots)
    longest: dict[str, int] = {}
    live: dict[str, int] = {}

    for color, fen_after, classification in moves:
        # Score before opening a run: the move that reaches an opening never
        # counts for or against that opening.
        if live and color == player_color and classification is not None:
            is_best = classification == "best"
            for key, run in live.items():
                run += is_best
                live[key] = run
                longest[key] = max(longest.get(key, 0), run)
            if not is_best:
                live.clear()

        reached = _opening_key_at(fen_after, roots, prefixes)
        if reached is not None:
            live.setdefault(reached, 0)

    return longest


# Fixed-width when added to a ply, so that text order is played order.
_PLY_BASE = 1_000_000


def load_opening_streak_records(
    db: Session, user_id: int, player_color: PlayerColor, roots: OpeningRoots
) -> dict[str, int]:
    """Best run per opening over every normal game the player had with this colour."""
    records: dict[str, int] = {}
    for game in _load_games(db, user_id, player_color):
        line = _parse_game(game)
        for key, run in opening_streaks_for_line(line, player_color, roots).items():
            records[key] = max(records.get(key, 0), run)
    return records


def _load_games(db: Session, user_id: int, player_color: PlayerColor) -> list[str]:
    """One string per game: a "<ply> <classification> <fen>" line for each move.

    A long history is over 100,000 moves, and fetching those as separate rows costs
    far more than reading them, so the database joins each game's moves. Both
    players' moves are needed: an opponent move can also reach an opening.
    """
    ply = ply_after_expr(SessionMove.move_number, SessionMove.color) + _PLY_BASE
    move = (
        cast(ply, String)
        + " "
        + func.coalesce(SessionMove.classification, "")
        + " "
        + SessionMove.fen_after
    )
    return list(
        db.scalars(
            select(func.aggregate_strings(move, "\n"))
            .join(GameSession, GameSession.id == SessionMove.session_id)
            .where(
                GameSession.user_id == user_id,
                GameSession.player_color == player_color,
                visible_session_filter(),
            )
            .group_by(SessionMove.session_id)
        )
    )


def _parse_game(game: str) -> Iterator[StreakMove]:
    # Aggregation order is unspecified, so order the moves here.
    for move in sorted(game.split("\n")):
        ply, _, rest = move.partition(" ")
        classification, _, fen_after = rest.partition(" ")
        # Odd plies are White's: ply 1 is White's first move.
        color = "white" if ply[-1:] in "13579" else "black"
        yield color, fen_after, classification or None
