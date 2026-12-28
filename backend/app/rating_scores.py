from __future__ import annotations

from dataclasses import dataclass

from app.glicko import (
    CHESSCOM_INITIAL_RATING,
    INITIAL_RD,
    INITIAL_VOLATILITY,
    LICHESS_INITIAL_RATING,
    GlickoState,
    compute_chesscom_glicko,
    compute_lichess_glicko2,
)
from app.models import RatingHistory
from app.rating import DEFAULT_RATING, PROVISIONAL_THRESHOLD, compute_new_rating


@dataclass(frozen=True, slots=True)
class RatingState:
    """The rating columns of one ``rating_history`` row, under the same names."""

    rating: int
    is_provisional: bool
    games_played: int
    chesscom_rating: float | None
    chesscom_rd: float | None
    lichess_rating: float | None
    lichess_rd: float | None
    lichess_volatility: float | None


def latest_rating_order(model=RatingHistory):
    """Order columns that select a user's durable rating head.

    ``games_played`` first (g-rating-serial): the serialized games-played chain is
    strictly monotone because each rated end reads the head under the users-row
    lock and inserts ``head + 1``. ``recorded_at DESC, id DESC`` only break ties.
    A new row is never dated before the head, and a rebuild (app.rating_chain)
    numbers the games in date order. So a higher ``games_played`` with an earlier
    ``recorded_at`` exists only in rows written before g-import-rating (application
    clock skew), and wins only until that user's next rebuild.
    This matches ``idx_rating_history_user_chain (user_id, games_played DESC,
    recorded_at DESC, id DESC)`` so a head read is an index-order LIMIT 1 with no
    Sort node. The chronological history time series keeps its own recorded_at ASC
    order and does not use this helper.
    """
    return (model.games_played.desc(), model.recorded_at.desc(), model.id.desc())


def rating_score(rating: int, is_provisional: bool, rd: float | None = None, volatility: float | None = None) -> dict:
    data: dict[str, int | float | bool] = {
        "rating": rating,
        "is_provisional": is_provisional,
    }
    if rd is not None:
        data["rd"] = rd
    if volatility is not None:
        data["volatility"] = volatility
    return data


def scores_for_row(row: RatingHistory | None) -> dict:
    # ``is_provisional`` says how the row's own game was rated. The stakes of the next
    # game differ from it after exactly PROVISIONAL_THRESHOLD games.
    if row is None:
        return {
            "elo": {**rating_score(DEFAULT_RATING, True), "next_is_provisional": True},
            "chesscom": None,
            "lichess": None,
        }
    return {
        "elo": {
            **rating_score(row.rating, row.is_provisional),
            "next_is_provisional": row.games_played < PROVISIONAL_THRESHOLD,
        },
        "chesscom": None
        if row.chesscom_rating is None
        else rating_score(round(row.chesscom_rating), row.is_provisional, row.chesscom_rd),
        "lichess": None
        if row.lichess_rating is None
        else rating_score(round(row.lichess_rating), row.is_provisional, row.lichess_rd, row.lichess_volatility),
    }


def compute_rating_tracks(
    latest: RatingHistory | RatingState | None,
    opponent_rating: int,
    result: str,
) -> tuple[int, bool, GlickoState | None, GlickoState | None]:
    current_elo = latest.rating if latest else DEFAULT_RATING
    games_played = latest.games_played if latest else 0
    new_elo, is_provisional = compute_new_rating(current_elo, opponent_rating, result, games_played)

    chesscom = None
    if latest is None or latest.chesscom_rating is not None:
        chesscom_current = GlickoState(
            rating=latest.chesscom_rating if latest and latest.chesscom_rating is not None else CHESSCOM_INITIAL_RATING,
            rd=latest.chesscom_rd if latest and latest.chesscom_rd is not None else INITIAL_RD,
        )
        chesscom = compute_chesscom_glicko(chesscom_current, opponent_rating, result)

    lichess = None
    if latest is None or latest.lichess_rating is not None:
        lichess_current = GlickoState(
            rating=latest.lichess_rating if latest and latest.lichess_rating is not None else LICHESS_INITIAL_RATING,
            rd=latest.lichess_rd if latest and latest.lichess_rd is not None else INITIAL_RD,
            volatility=latest.lichess_volatility if latest and latest.lichess_volatility is not None else INITIAL_VOLATILITY,
        )
        lichess = compute_lichess_glicko2(lichess_current, opponent_rating, result)

    return (
        new_elo,
        is_provisional,
        chesscom,
        lichess,
    )
