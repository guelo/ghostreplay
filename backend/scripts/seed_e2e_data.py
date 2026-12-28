#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import chess
import chess.pgn
from sqlalchemy import create_engine, func, inspect
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.fen import active_color, fen_hash
from app.models import (
    Base,
    Blunder,
    BlunderReview,
    GameSession,
    ImportedGame,
    Move,
    Position,
    SessionMove,
    User,
    ensure_evidence_epoch_infrastructure,
)
from app.opportunity_retention import ensure_retention_policy_row
from app.security import hash_password

DEFAULT_DATABASE_URL = "sqlite:///./.tmp/e2e.sqlite3"

# Accounts for browser tests that play a real game into the seeded review
# position. Playing there spends the target: grading it resets its due date, and
# merely uploading a game that passes through its line can drop its priority to
# "exactly due", which the ghost does not steer to. So every such test owns its
# accounts, one per attempt, and a CI retry starts from an unspent target
# (g-e2e-seed-isolation). Nine covers --repeat-each=3 under CI's three attempts
# per repeat. Keep names and count in step with e2e/fixtures/accounts.ts.
REVIEW_ACCOUNT_PREFIXES = ("e2e_srs_review", "e2e_mobile_review")
REVIEW_ATTEMPTS = 9
REVIEW_PASSWORD = "e2e-pass-123"


@dataclass(frozen=True)
class SeedUser:
    username: str
    password: str


@dataclass(frozen=True)
class MoveSnapshot:
    move_number: int
    color: str
    move_san: str
    fen_before: str
    fen_after: str


def _arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Seed deterministic E2E fixtures.")
    parser.add_argument(
        "--database-url",
        default=DEFAULT_DATABASE_URL,
        help=f"SQLAlchemy database URL (default: {DEFAULT_DATABASE_URL})",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Drop and recreate all schema tables before seeding.",
    )
    return parser


def _load_seed_users() -> dict[str, SeedUser]:
    return {
        "due": SeedUser(
            username=os.getenv("E2E_DUE_USERNAME", "e2e_due_user"),
            password=os.getenv("E2E_DUE_PASSWORD", "e2e-pass-123"),
        ),
        "stable": SeedUser(
            username=os.getenv("E2E_STABLE_USERNAME", "e2e_stable_user"),
            password=os.getenv("E2E_STABLE_PASSWORD", "e2e-pass-123"),
        ),
        "empty": SeedUser(
            username=os.getenv("E2E_EMPTY_USERNAME", "e2e_empty_user"),
            password=os.getenv("E2E_EMPTY_PASSWORD", "e2e-pass-123"),
        ),
        "imported": SeedUser(
            username=os.getenv("E2E_IMPORTED_USERNAME", "e2e_imported_user"),
            password=os.getenv("E2E_IMPORTED_PASSWORD", "e2e-pass-123"),
        ),
    }


def _review_users() -> list[SeedUser]:
    return [
        SeedUser(username=f"{prefix}_{attempt}", password=REVIEW_PASSWORD)
        for prefix in REVIEW_ACCOUNT_PREFIXES
        for attempt in range(1, REVIEW_ATTEMPTS + 1)
    ]


@lru_cache
def _password_hash(password: str) -> str:
    """bcrypt is slow by design, and the fixture accounts share one password."""
    return hash_password(password)


def _build_pgn_and_line(moves_san: list[str]) -> tuple[str, list[MoveSnapshot], list[str]]:
    game = chess.pgn.Game()
    game.headers.pop("Event", None)
    game.headers.pop("Site", None)
    game.headers.pop("Date", None)
    game.headers.pop("Round", None)
    game.headers.pop("White", None)
    game.headers.pop("Black", None)
    game.headers.pop("Result", None)

    board = chess.Board()
    node = game
    snapshots: list[MoveSnapshot] = []
    positions: list[str] = [board.fen()]

    for index, san in enumerate(moves_san):
        move = board.parse_san(san)
        fen_before = board.fen()
        color = "white" if board.turn == chess.WHITE else "black"
        board.push(move)
        fen_after = board.fen()
        node = node.add_variation(move)
        snapshots.append(
            MoveSnapshot(
                move_number=(index // 2) + 1,
                color=color,
                move_san=san,
                fen_before=fen_before,
                fen_after=fen_after,
            )
        )
        positions.append(fen_after)

    exporter = chess.pgn.StringExporter(headers=False, variations=False, comments=False)
    pgn = game.accept(exporter).strip()
    return pgn, snapshots, positions


def _get_or_create_user(db: Session, seed_user: SeedUser) -> User:
    user = db.query(User).filter(User.username == seed_user.username).first()
    if user:
        user.password_hash = _password_hash(seed_user.password)
        user.is_anonymous = False
        db.flush()
        return user

    user = User(
        id=_next_id(db, User),
        username=seed_user.username,
        password_hash=_password_hash(seed_user.password),
        is_anonymous=False,
    )
    db.add(user)
    db.flush()
    return user


def _upsert_position(db: Session, *, user_id: int, fen: str) -> Position:
    hash_value = fen_hash(fen)
    existing = (
        db.query(Position)
        .filter(Position.user_id == user_id, Position.fen_hash == hash_value)
        .first()
    )
    if existing:
        return existing

    position = Position(
        id=_next_id(db, Position),
        user_id=user_id,
        fen_hash=hash_value,
        fen_raw=fen,
        active_color=active_color(fen),
    )
    db.add(position)
    db.flush()
    return position


def _upsert_move(
    db: Session,
    *,
    from_position_id: int,
    move_san: str,
    to_position_id: int,
) -> None:
    existing = (
        db.query(Move)
        .filter(Move.from_position_id == from_position_id, Move.move_san == move_san)
        .first()
    )
    if existing:
        return

    db.add(
        Move(
            from_position_id=from_position_id,
            move_san=move_san,
            to_position_id=to_position_id,
        )
    )


def _next_id(db: Session, model) -> int:
    primary_key = model.__mapper__.primary_key[0]
    current = db.query(func.max(primary_key)).scalar()
    return int(current or 0) + 1


def _seed_blunder_user(
    db: Session,
    *,
    user: User,
    moves_san: list[str],
    blunder_index: int,
    best_move_san: str,
    eval_loss_cp: int,
    pass_streak: int,
    review_days_ago: int,
    review_passed: bool,
    result: str,
) -> None:
    now = datetime.now(timezone.utc)
    reviewed_at = now - timedelta(days=review_days_ago)
    started_at = reviewed_at - timedelta(minutes=8)
    ended_at = reviewed_at - timedelta(minutes=1)

    pgn, snapshots, positions = _build_pgn_and_line(moves_san)
    session_id = uuid.uuid4()

    game_session = GameSession(
        id=session_id,
        user_id=user.id,
        started_at=started_at,
        ended_at=ended_at,
        # "ended" is the status the app's history/stats queries filter on
        # (history.py, stats.py); "completed" makes seeded games invisible.
        status="ended",
        result=result,
        engine_elo=1500,
        blunder_recorded=True,
        is_rated=True,
        player_color="white",
        pgn=pgn,
    )
    db.add(game_session)
    db.flush()

    position_rows = [_upsert_position(db, user_id=user.id, fen=fen) for fen in positions]
    for idx, move in enumerate(snapshots):
        _upsert_move(
            db,
            from_position_id=position_rows[idx].id,
            move_san=move.move_san,
            to_position_id=position_rows[idx + 1].id,
        )

    blunder_snapshot = snapshots[blunder_index]
    blunder_position = position_rows[blunder_index]

    blunder = Blunder(
        id=_next_id(db, Blunder),
        user_id=user.id,
        position_id=blunder_position.id,
        bad_move_san=blunder_snapshot.move_san,
        best_move_san=best_move_san,
        eval_loss_cp=eval_loss_cp,
        pass_streak=pass_streak,
        last_reviewed_at=reviewed_at,
        source_session_id=session_id,
        created_at=started_at,
    )
    db.add(blunder)
    db.flush()

    db.add(
        BlunderReview(
            id=_next_id(db, BlunderReview),
            blunder_id=blunder.id,
            session_id=session_id,
            reviewed_at=reviewed_at,
            passed=review_passed,
            move_played_san=blunder_snapshot.move_san,
            eval_delta_cp=eval_loss_cp,
        )
    )

    _add_session_moves(
        db,
        session_id=session_id,
        snapshots=snapshots,
        blunder_index=blunder_index,
        best_move_san=best_move_san,
        eval_loss_cp=eval_loss_cp,
    )


def _add_session_moves(
    db: Session,
    *,
    session_id: uuid.UUID,
    snapshots: list[MoveSnapshot],
    blunder_index: int,
    best_move_san: str,
    eval_loss_cp: int,
) -> None:
    for idx, snapshot in enumerate(snapshots):
        classification = "blunder" if idx == blunder_index else "good"
        eval_delta = eval_loss_cp if idx == blunder_index else 15
        db.add(
            SessionMove(
                id=_next_id(db, SessionMove),
                session_id=session_id,
                move_number=snapshot.move_number,
                color=snapshot.color,
                move_san=snapshot.move_san,
                fen_after=snapshot.fen_after,
                eval_cp=20 - (idx * 5),
                eval_mate=None,
                best_move_san=best_move_san if idx == blunder_index else snapshot.move_san,
                best_move_eval_cp=20,
                eval_delta=eval_delta,
                classification=classification,
            )
        )


def _seed_imported_game(db: Session, user: User) -> None:
    """One game imported from Lichess, with an opponent name long enough to need cutting."""
    ended_at = datetime.now(timezone.utc) - timedelta(days=1)
    pgn, snapshots, _positions = _build_pgn_and_line([
        "d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7",
        "Bxf6", "Bxf6", "e3", "c5", "dxc5", "O-O", "Nf3",
    ])
    session = GameSession(
        id=uuid.uuid4(),
        user_id=user.id,
        source="lichess",
        started_at=ended_at - timedelta(minutes=10),
        ended_at=ended_at,
        status="ended",
        result="loss",
        engine_elo=None,
        is_rated=True,
        player_color="white",
        pgn=pgn,
    )
    db.add(session)
    db.flush()
    db.add(
        ImportedGame(
            session_id=session.id,
            user_id=user.id,
            source="lichess",
            external_id="e2eGame1",
            source_username="e2e_player",
            opponent_name="an_opponent_with_a_long_name_",
            opponent_rating=1834,
            player_rating=1790,
            speed="blitz",
            termination="resign",
        )
    )
    _add_session_moves(
        db,
        session_id=session.id,
        snapshots=snapshots,
        blunder_index=6,
        best_move_san="Nf3",
        eval_loss_cp=70,
    )


def _seed_due_review(db: Session, user: User) -> None:
    """One overdue blunder (4.Nxe5) at the end of a line the ghost can replay."""
    _seed_blunder_user(
        db,
        user=user,
        moves_san=["e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "Nxe5", "Nxe5", "d4"],
        blunder_index=6,
        best_move_san="d4",
        eval_loss_cp=180,
        pass_streak=0,
        review_days_ago=14,
        review_passed=False,
        result="checkmate_loss",
    )


def seed_database(database_url: str, *, reset: bool) -> dict[str, SeedUser]:
    engine = create_engine(database_url)
    schema_was_empty = not inspect(engine).get_table_names()
    if reset:
        Base.metadata.drop_all(engine)
        schema_was_empty = True
    Base.metadata.create_all(engine)
    # create_all builds tables only: the evidence_epoch singleton row and the
    # shared-table triggers (g-jact) come from the migration on alembic-managed
    # DBs, so a metadata-created DB must install them explicitly or no opening
    # score batch can ever be proven fresh.
    ensure_evidence_epoch_infrastructure(
        engine,
        assume_new_schema=schema_was_empty,
    )
    # The same gap, a second singleton (g-srs-target-publish): with no policy
    # row the SRS interlock refuses to publish any target, so every seeded due
    # blunder serves an ordinary untargeted move and no review position is ever
    # offered. That is a seeded-database defect, not a retention decision.
    ensure_retention_policy_row(engine)

    users = _load_seed_users()
    with Session(engine) as db:
        due_user = _get_or_create_user(db, users["due"])
        stable_user = _get_or_create_user(db, users["stable"])
        _get_or_create_user(db, users["empty"])

        # First, so the due user keeps blunder id 1, which the gallery scripts.
        _seed_due_review(db, due_user)
        for review_user in _review_users():
            _seed_due_review(db, _get_or_create_user(db, review_user))
        # Queen's Gambit Declined, kept on the d4 prefix (play-2col-graph and
        # mobile-game-layout rely on this user having NO ghost line for e4, so
        # their mid-game moves raise no review/rehook notices). The trade on f6
        # plus the c5 pawn grab give BOTH sides a net material surplus in a
        # DIFFERENT piece type, which is what MaterialDisplay needs to render an
        # icon for each: it shows per-type net surpluses, so an even swap of the
        # same piece cancels out and draws nothing. Here White nets a knight +
        # pawn and Black nets a bishop, so /game and /history populated shots
        # show captured pieces on both sides.
        _seed_blunder_user(
            db,
            user=stable_user,
            moves_san=[
                "d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7",
                "Bxf6", "Bxf6", "e3", "c5", "dxc5", "O-O", "Nf3",
            ],
            blunder_index=6,
            best_move_san="Nf3",
            eval_loss_cp=70,
            pass_streak=3,
            review_days_ago=1,
            review_passed=True,
            result="draw",
        )
        _seed_imported_game(db, _get_or_create_user(db, users["imported"]))

        db.commit()

    return users


def main() -> None:
    args = _arg_parser().parse_args()
    users = seed_database(args.database_url, reset=args.reset)

    print(f"Seeded E2E data at: {args.database_url}")
    for key, user in users.items():
        print(f"- {key}: {user.username} / {user.password}")


if __name__ == "__main__":
    main()
