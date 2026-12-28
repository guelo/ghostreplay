"""Repair rating_history from the rated games. Rerunnable.

Every mode replays each user's games in the order and with the opponents that the app's
own rebuild uses (app.rating_chain). Users are locked, repaired and committed one by one,
so a rated game or an import that finishes meanwhile is neither lost nor overwritten.

Default: recalculate the Glicko columns and keep the Elo of every stored row. Imports
without a row are left alone: the next import or rated game rates them. Rated games
played here without a row get one, and that can change a player's CURRENT Elo. Later rows
keep their numbers and an Elo that does not include the added game, and two or more games
added just before the latest one get higher numbers than it, so the last of them becomes
the current rating. If --dry-run reports rated played games without a row, use only
--recompute-elo.

--recompute-elo: rebuild Elo, games_played and Glicko from all rated games, including
played games without a row and imports not yet rated.

--dry-run: write nothing and lock nothing. Report counts only, for the stored rows alone
(what a first import would change besides adding its games) and with the unrated games
added (what --recompute-elo would do). Neither case shows what the default mode would do
to the current Elo.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import SessionLocal
from app.glicko import GlickoState, limit_state  # noqa: E402
from app.models import GameSession, RatingHistory, User  # noqa: E402
from app.rating import (  # noqa: E402
    DEFAULT_RATING,
    MAX_OPPONENT_RATING,
    MIN_OPPONENT_RATING,
    compute_new_rating,
)
from app.rating_chain import (  # noqa: E402
    ChainGame,
    load_chain,
    missing_played_query,
    pending_imports_query,
    rebuild_rating_chain,
    replay_chain,
)
from app.row_locks import for_no_key_update  # noqa: E402
from app.session_contracts import PLAYED_SESSION_SOURCE  # noqa: E402
from sqlalchemy import select  # noqa: E402

GLICKO_COLUMNS = (
    "chesscom_rating", "chesscom_rd", "lichess_rating", "lichess_rd", "lichess_volatility",
)


def _user_ids(db) -> list[int]:
    rated = select(RatingHistory.user_id)
    ended = select(GameSession.user_id).where(
        GameSession.status == "ended", GameSession.is_rated.is_(True)
    )
    return sorted(db.scalars(rated.union(ended)))


def _fill_glicko(db, user_id: int) -> tuple[int, int]:
    chain = load_chain(db, user_id, pending_imports=False, missing_played=True)
    rating, games_played, created = DEFAULT_RATING, 0, 0
    for game, state in zip(chain, replay_chain(chain), strict=True):
        row = game.row
        if row is None:
            new_rating, is_provisional = compute_new_rating(
                rating, game.opponent_rating, game.result, games_played
            )
            row = RatingHistory(
                user_id=user_id,
                game_session_id=game.session_id,
                rating=new_rating,
                is_provisional=is_provisional,
                games_played=games_played + 1,
                recorded_at=game.date,
            )
            db.add(row)
            created += 1
        for column in GLICKO_COLUMNS:
            setattr(row, column, getattr(state, column))
        rating, games_played = row.rating, row.games_played
    return created, len(chain) - created


def backfill_glicko_ratings(db, *, recompute_elo: bool = False) -> tuple[int, int]:
    """Repair every user. Returns the number of rows created and updated."""
    created = updated = 0
    for user_id in _user_ids(db):
        # The lock every writer of the rating chain takes. Read nothing before it.
        locked = for_no_key_update(
            db.query(User.id).filter(User.id == user_id)
        ).one_or_none()
        if locked is not None:  # None: the account was deleted since the list was read.
            added, existing = (
                rebuild_rating_chain(db, user_id, missing_played=True)
                if recompute_elo
                else _fill_glicko(db, user_id)
            )
            created += added
            updated += existing
        db.commit()
    return created, updated


@dataclass
class ChainChanges:
    """How a replay of some chains differs from what is stored. Users, not rows."""

    current_elo: int = 0
    largest_elo_change: int = 0
    any_row: int = 0
    current_chesscom: int = 0
    current_lichess: int = 0

    def add(self, chain: list[ChainGame]) -> None:
        if not chain:
            return
        states = replay_chain(chain)
        rows = [game.row for game in chain if game.row is not None]
        # The order of latest_rating_order.
        head = max(rows, key=lambda r: (r.games_played, r.recorded_at, r.id), default=None)
        change = abs(states[-1].rating - (head.rating if head else DEFAULT_RATING))
        self.current_elo += change > 0
        self.largest_elo_change = max(self.largest_elo_change, change)
        self.any_row += any(
            game.row is not None
            and (game.row.rating, game.row.games_played) != (state.rating, state.games_played)
            for game, state in zip(chain, states, strict=True)
        )
        for track in ("chesscom", "lichess"):
            stored = getattr(head, f"{track}_rating", None)
            replayed = getattr(states[-1], f"{track}_rating")
            if stored is None or abs(stored - replayed) >= 1:
                name = f"current_{track}"
                setattr(self, name, getattr(self, name) + 1)


@dataclass
class DryRun:
    users: int = 0
    existing_rows: ChainChanges = field(default_factory=ChainChanges)
    with_unrated_games: ChainChanges = field(default_factory=ChainChanges)
    missing_played_games: int = 0
    missing_played_users: int = 0
    pending_imports: int = 0
    pending_import_users: int = 0
    glicko_outside_limits: int = 0
    engine_elo_outside_limits: int = 0


def _glicko_outside_limits(row: RatingHistory) -> bool:
    states = (
        (row.chesscom_rating, row.chesscom_rd, None),
        (row.lichess_rating, row.lichess_rd, row.lichess_volatility),
    )
    return any(
        limit_state(state) != state
        for state in (GlickoState(*values) for values in states if None not in values[:2])
    )


def dry_run(db) -> DryRun:
    report = DryRun()
    for user_id in _user_ids(db):
        report.users += 1
        stored = load_chain(db, user_id, pending_imports=False)
        report.existing_rows.add(stored)
        report.with_unrated_games.add(load_chain(db, user_id, missing_played=True))
        report.glicko_outside_limits += sum(_glicko_outside_limits(g.row) for g in stored)
        missing = missing_played_query(db, user_id).count()
        report.missing_played_games += missing
        report.missing_played_users += missing > 0
        pending = pending_imports_query(db, user_id).count()
        report.pending_imports += pending
        report.pending_import_users += pending > 0
    report.engine_elo_outside_limits = (
        db.query(GameSession)
        .filter(
            GameSession.source == PLAYED_SESSION_SOURCE,
            GameSession.is_rated.is_(True),
            ~GameSession.engine_elo.between(MIN_OPPONENT_RATING, MAX_OPPONENT_RATING),
        )
        .count()
    )
    return report


def render(report: DryRun) -> str:
    def changes(title: str, found: ChainChanges) -> list[str]:
        return [
            title,
            f"  Users whose current Elo changes: {found.current_elo} "
            f"(largest change {found.largest_elo_change})",
            f"  Users with a changed Elo or number on any stored row: {found.any_row}",
            "  Users whose current rating changes by a point or more, or is filled in: "
            f"Chess.com {found.current_chesscom}, Lichess {found.current_lichess}",
        ]

    return "\n".join([
        "Dry run. Nothing was written.",
        f"Users with rated games: {report.users}",
        *changes("1. Stored rows only:", report.existing_rows),
        *changes("2. With unrated games added (--recompute-elo):", report.with_unrated_games),
        f"Rated played games without a row: {report.missing_played_games} "
        f"(users: {report.missing_played_users})",
        f"Imports not yet rated: {report.pending_imports} "
        f"(users: {report.pending_import_users})",
        f"Rows with Glicko values outside the limits: {report.glicko_outside_limits}",
        "Rated sessions with an engine_elo outside "
        f"{MIN_OPPONENT_RATING} to {MAX_OPPONENT_RATING}: {report.engine_elo_outside_limits}",
    ])


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--recompute-elo",
        action="store_true",
        help="also rebuild Elo and games_played, with every unrated game included",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="write nothing; report what would change"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db = SessionLocal()
    try:
        if args.dry_run:
            if db.get_bind().dialect.name == "postgresql":
                db.connection(execution_options={
                    "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
                })
            print(render(dry_run(db)))
            return 0
        created, updated = backfill_glicko_ratings(db, recompute_elo=args.recompute_elo)
        print(f"Backfilled Glicko ratings: created={created} updated={updated}")
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
