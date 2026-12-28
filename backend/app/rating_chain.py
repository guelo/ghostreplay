"""Recalculate a player's rating history from their games, in date order.

Imported games are older than games already rated, so rating them changes every later
row. Nothing here starts from a stored rating: the chain is always replayed from the
defaults.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
import math
import uuid

from sqlalchemy import case, exists
from sqlalchemy.orm import Session

from app.models import GameSession, ImportedGame, RatingHistory
from app.rating import RESULT_SCORES
from app.rating_scores import RatingState, compute_rating_tracks
from app.session_contracts import played_session_filter
from app.srs_math import as_utc

# Needs an outer join to imported_games.
_OPPONENT_RATING = case(
    (ImportedGame.session_id.is_(None), GameSession.engine_elo),
    else_=ImportedGame.opponent_rating,
)
_NOT_RATED = ~exists().where(RatingHistory.game_session_id == GameSession.id)


@dataclass(frozen=True, slots=True)
class ChainGame:
    session_id: uuid.UUID
    date: datetime
    opponent_rating: int
    result: str
    row: RatingHistory | None

    @property
    def order(self) -> tuple[datetime, float, uuid.UUID]:
        """By date and not by the stored number, because old chains can have resets.

        On a tie the stored number keeps the order in which the games were rated.
        """
        number = math.inf if self.row is None else self.row.games_played
        return (self.date, number, self.session_id)


def replay(games: Iterable[tuple[int, str]]) -> list[RatingState]:
    """The state after each (opponent rating, result), starting from the defaults."""
    states: list[RatingState] = []
    latest: RatingState | None = None
    for opponent_rating, result in games:
        rating, is_provisional, chesscom, lichess = compute_rating_tracks(
            latest, opponent_rating, result
        )
        latest = RatingState(
            rating=rating,
            is_provisional=is_provisional,
            games_played=len(states) + 1,
            chesscom_rating=chesscom.rating,
            chesscom_rd=chesscom.rd,
            lichess_rating=lichess.rating,
            lichess_rd=lichess.rd,
            lichess_volatility=lichess.volatility,
        )
        states.append(latest)
    return states


def replay_chain(chain: list[ChainGame]) -> list[RatingState]:
    return replay((game.opponent_rating, game.result) for game in chain)


def _unrated_games(db: Session):
    return (
        db.query(
            GameSession.id,
            GameSession.ended_at,
            GameSession.started_at,
            _OPPONENT_RATING,
            GameSession.result,
        )
        .outerjoin(ImportedGame, ImportedGame.session_id == GameSession.id)
        .filter(_NOT_RATED)
    )


def pending_imports_query(db: Session, user_id: int):
    """Imports that count toward the Elo and have no rating row yet.

    Derived from the data, so there is no flag that can get out of step with it.
    """
    return _unrated_games(db).filter(
        ImportedGame.user_id == user_id, ImportedGame.opponent_rating.is_not(None)
    )


def missing_played_query(db: Session, user_id: int):
    """Rated games played here that ended without a rating row."""
    return _unrated_games(db).filter(
        GameSession.user_id == user_id,
        GameSession.status == "ended",
        GameSession.is_rated.is_(True),
        GameSession.result.in_(tuple(RESULT_SCORES)),
        played_session_filter(),
    )


def load_chain(
    db: Session,
    user_id: int,
    *,
    pending_imports: bool = True,
    missing_played: bool = False,
) -> list[ChainGame]:
    """The user's rated games in date order. Reads only.

    A caller that writes from the result must hold the users-row lock, and must not
    have unflushed rating rows: they would not be found, or would be overwritten.
    """
    chain = [
        ChainGame(row.game_session_id, as_utc(row.recorded_at), opponent_rating, result, row)
        for row, opponent_rating, result in db.query(
            RatingHistory, _OPPONENT_RATING, GameSession.result
        )
        .join(GameSession, GameSession.id == RatingHistory.game_session_id)
        .outerjoin(ImportedGame, ImportedGame.session_id == GameSession.id)
        .filter(RatingHistory.user_id == user_id)
        .populate_existing()
    ]
    queries = []
    if pending_imports:
        queries.append(pending_imports_query(db, user_id))
    if missing_played:
        queries.append(missing_played_query(db, user_id))
    for query in queries:
        chain.extend(
            ChainGame(session_id, as_utc(ended_at or started_at), opponent_rating, result, None)
            for session_id, ended_at, started_at, opponent_rating, result in query
        )
    return sorted(chain, key=lambda game: game.order)


def rebuild_rating_chain(
    db: Session, user_id: int, *, missing_played: bool = False
) -> tuple[int, int]:
    """Replay all the user's rated games and store the result.

    The caller holds the users-row lock and commits. Returns the number of rows
    created and the number that existed.
    """
    chain = load_chain(db, user_id, missing_played=missing_played)
    created = 0
    for game, state in zip(chain, replay_chain(chain), strict=True):
        if game.row is None:
            db.add(RatingHistory(
                user_id=user_id,
                game_session_id=game.session_id,
                recorded_at=game.date,
                **asdict(state),
            ))
            created += 1
        else:
            for column, value in asdict(state).items():
                setattr(game.row, column, value)
    db.flush()
    return created, len(chain) - created


def rate_pending_imports(db: Session, user_id: int) -> bool:
    """Rebuild the chain if an import still has to be rated.

    The caller holds the users-row lock and commits.
    """
    if pending_imports_query(db, user_id).first() is None:
        return False
    rebuild_rating_chain(db, user_id)
    return True
