"""Browser tests that spend a seeded review target must not share it.

See g-e2e-seed-isolation.
"""

import uuid
from datetime import datetime, timezone

import chess
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.game import find_ghost_move
from app.api.session import _compute_blunder_opportunity_events
from app.models import Blunder, GameSession, SessionMove, User
from scripts import seed_e2e_data


def _fen_after(*moves: str) -> str:
    board = chess.Board()
    for san in moves:
        board.push_san(san)
    return board.fen()


# The opponent's reply here is what puts the player on the seeded blunder.
LINE_TO_REVIEW = ("e4", "e5", "Nf3", "Nc6", "Bc4")
BEFORE_REVIEW = _fen_after(*LINE_TO_REVIEW)


@pytest.fixture
def seeded(tmp_path):
    url = f"sqlite:///{tmp_path / 'e2e.sqlite3'}"
    seed_e2e_data.seed_database(url, reset=True)
    engine = create_engine(url)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _served_target(db: Session, user: User) -> int | None:
    return find_ghost_move(db, user.id, BEFORE_REVIEW, "white")[1]


def _grade(db: Session, user: User, blunder_id: int) -> None:
    db.get(Blunder, blunder_id).last_reviewed_at = datetime.now(timezone.utc)
    db.flush()


def _upload_game_through_line(db: Session, user: User, blunder_id: int) -> None:
    """What an attempt that dies before the review move leaves behind."""
    game = GameSession(
        id=uuid.uuid4(),
        user_id=user.id,
        started_at=datetime.now(timezone.utc),
        status="active",
        engine_elo=1500,
        player_color="white",
    )
    db.add(game)
    db.flush()
    for ply, san in enumerate(LINE_TO_REVIEW):
        db.add(
            SessionMove(
                id=seed_e2e_data._next_id(db, SessionMove),
                session_id=game.id,
                move_number=ply // 2 + 1,
                color="white" if ply % 2 == 0 else "black",
                move_san=san,
                fen_after=_fen_after(*LINE_TO_REVIEW[: ply + 1]),
            )
        )
        db.flush()
    assert _compute_blunder_opportunity_events(
        db, session_id=game.id, user_id=user.id, player_color="white"
    )


@pytest.mark.parametrize("spend", [_grade, _upload_game_through_line])
def test_spending_one_review_target_leaves_every_other_account_due(seeded, spend):
    usernames = [u.username for u in seed_e2e_data._review_users()] + ["e2e_due_user"]
    users = seeded.query(User).filter(User.username.in_(usernames)).all()
    assert len(users) == len(usernames)

    targets = {user.id: _served_target(seeded, user) for user in users}
    assert None not in targets.values()
    assert len(set(targets.values())) == len(users)

    spent = next(user for user in users if user.username == "e2e_srs_review_1")
    spend(seeded, spent, targets[spent.id])

    assert _served_target(seeded, spent) is None
    for user in users:
        if user is not spent:
            assert _served_target(seeded, user) == targets[user.id]


def test_due_user_keeps_the_blunder_id_the_gallery_scripts(seeded):
    due_user = seeded.query(User).filter(User.username == "e2e_due_user").one()

    assert _served_target(seeded, due_user) == 1
