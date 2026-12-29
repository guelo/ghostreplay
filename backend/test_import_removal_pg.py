"""Removing Lichess imports on PostgreSQL: the delete guard, and races with other writers.

What a removal takes and leaves is tested in test_import_removal.py.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import InternalError, ProgrammingError

import app.api.game as game_api
import app.api.srs as srs_api
from app.import_removal import Removal, remove_imported_games
from app.models import (
    Blunder,
    BlunderReview,
    GameSession,
    ImportedGame,
    OpponentDecision,
    OpponentTargetFact,
    OpportunityRetentionPolicy,
    RatingHistory,
    SessionMove,
    UserOpportunityRetentionState,
)
from app.srs_target_admission import REASON_TARGET_REMOVED, admit_target_publication
from conftest import await_pg_lock, pg_required
from test_import_removal import Player, game_of
from test_lichess_import_api import now
from test_rating_chain import assert_is_replay
from test_rating_serialize import _seed_pg_user

pytestmark = pg_required

USER_ID = 7401


@pytest.fixture
def player(pg_client, pg_session_factory, auth_headers):
    _seed_pg_user(pg_session_factory, USER_ID)
    headers = auth_headers(user_id=USER_ID)

    def start(*, user_id):
        response = pg_client.post(
            "/api/game/start", json={"engine_elo": 1500, "player_color": "white"}, headers=headers
        )
        assert response.status_code == 201
        return response.json()["session_id"]

    with pg_session_factory() as db:
        yield Player(pg_client, headers, db, start, USER_ID)


@pytest.fixture
def pool():
    with ThreadPoolExecutor(max_workers=2) as executor:
        yield executor


def pid_of(db) -> int:
    return db.scalar(text("SELECT pg_backend_pid()"))


def remove(db) -> Removal:
    return remove_imported_games(db, user_id=USER_ID, username="Player_1")


def blocked_by(factory, pid: int) -> bool:
    """Wait until some connection waits for ``pid``."""
    with factory() as observer:
        for _ in range(1000):
            waiting = observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
            if waiting:
                return True
            # A transaction sees one snapshot of pg_stat_activity.
            observer.rollback()
            Event().wait(0.01)
    return False


def test_pg_the_delete_guard_lets_only_imports_go(player, pg_session_factory):
    player.imports(game_of("Player_1", 1, hours_ago=24 * 90), final=True)
    played = uuid.UUID(player.play("e4 e5"))
    with pg_session_factory() as db:
        db.get(GameSession, played).started_at = now() - timedelta(days=80)
        db.query(OpportunityRetentionPolicy).update({"readiness": True, "freeze_enabled": True})
        db.merge(UserOpportunityRetentionState(
            user_id=USER_ID, folded_through_started_at=now() - timedelta(days=70)
        ))
        db.commit()

    for prefix in (True, False):
        with pg_session_factory() as db:
            if not prefix:  # The freeze alone.
                db.query(UserOpportunityRetentionState).update(
                    {"folded_through_started_at": None}
                )
            with pytest.raises((InternalError, ProgrammingError), match="session .* (prefix|boundary)"):
                db.execute(text("DELETE FROM game_sessions WHERE source = 'ghostreplay'"))
    assert player.remove()["removed_games"] == 1
    assert [row.id for row in player.db.query(GameSession)] == [played]


def test_pg_a_review_on_its_way_is_seen(player, pool, pg_session_factory):
    player.imports(game_of("Player_1", 1))
    target_id = player.target().id
    written, finish = Event(), Event()
    real = srs_api.record_review_basis

    def pause(*args, **kwargs):
        real(*args, **kwargs)
        written.set()
        assert finish.wait(30)

    with patch.object(srs_api, "record_review_basis", pause), pg_session_factory() as db:
        review = pool.submit(player.review, target_id, passed=False, move="a3", loss=70)
        assert written.wait(30)
        pid = pid_of(db)
        removal = pool.submit(remove, db)
        with pg_session_factory() as observer:
            assert await_pg_lock(observer, pid)
        finish.set()
        failed = review.result(timeout=30)
        assert removal.result(timeout=30) == Removal(games=1, targets_kept=1)
        db.commit()
    target = player.target()
    assert (str(target.source_session_id), target.bad_move_san) == (failed, "a3")
    assert player.db.query(BlunderReview).count() == 1


def publish(factory, session_id, target_id) -> str | None:
    """Publish a target as /next-opponent-move does. Returns why not, if it may not."""
    response = game_api.NextOpponentMoveResponse(
        mode="ghost", move={"uci": "e7e5", "san": "e5"}, target_blunder_id=target_id,
        decision_source="ghost_path",
    )
    with factory() as db:
        try:
            game_api._record_decision(
                db, session_id=uuid.UUID(session_id), request_fingerprint="f",
                request_fen_hash="h", uci_history="[]", ply_before=1, response=response,
                resulting_fen=None, user_id=USER_ID,
            )
        except game_api.TargetPublicationSuppressed as error:
            return error.reason
    return None


def test_pg_a_target_published_first_is_removed_with_its_facts(player, pool, pg_session_factory):
    player.imports(game_of("Player_1", 1))
    target_id, session_id = player.target().id, player.begin()
    admitted, finish = Event(), Event()

    def admit(db, **kwargs):
        reason = admit_target_publication(db, **kwargs)
        admitted.set()
        assert finish.wait(4)  # Less than the idle timeout of a publication.
        return reason

    with patch.object(game_api, "admit_target_publication", admit), pg_session_factory() as db:
        publication = pool.submit(publish, pg_session_factory, session_id, target_id)
        assert admitted.wait(30)
        pid = pid_of(db)
        removal = pool.submit(remove, db)
        with pg_session_factory() as observer:
            waited = await_pg_lock(observer, pid, timeout=3)
        finish.set()
        assert waited
        assert publication.result(timeout=30) is None
        assert removal.result(timeout=30) == Removal(games=1, targets_removed=1)
        db.commit()
    assert player.db.query(OpponentDecision).one().target_blunder_id is None
    assert player.db.query(OpponentTargetFact).count() == 0


def test_pg_writers_that_wait_for_a_removal_do_without_the_target(
    player, pool, pg_session_factory
):
    player.imports(game_of("Player_1", 1))
    target_id, steered, uploading = player.target().id, player.begin(), player.begin()
    # Long enough that the publication waits for the commit instead of giving up.
    with (
        patch("app.srs_target_admission.STATE_LOCK_WAIT", "20s"),
        patch("app.srs_target_admission.STATE_LOCK_STATEMENT_TIMEOUT", "30s"),
        pg_session_factory() as db,
    ):
        assert remove(db) == Removal(games=1, targets_removed=1)
        publication = pool.submit(publish, pg_session_factory, steered, target_id)
        assert blocked_by(pg_session_factory, pid_of(db))
        db.commit()
        assert publication.result(timeout=30) == REASON_TARGET_REMOVED

    player.imports(game_of("Player_1", 1))
    target_id = player.target().id
    with pg_session_factory() as db:
        assert remove(db) == Removal(games=1, targets_removed=1)
        upload = pool.submit(player.upload, uploading, "e4 e5 Nf3", target=target_id)
        assert blocked_by(pg_session_factory, pid_of(db))
        db.commit()
        upload.result(timeout=30)
    rows = player.db.query(SessionMove).filter_by(session_id=uuid.UUID(uploading)).all()
    assert (len(rows), {row.target_blunder_id for row in rows}) == (3, {None})
    assert player.db.query(Blunder).count() == 0


@pytest.mark.parametrize("first", ["removal", "game"])
def test_pg_a_game_that_ends_meanwhile_is_rated_from_the_remaining_games(
    player, pool, pg_session_factory, first
):
    earlier = player.play("e4 e5", rated=True)
    player.imports(game_of("Player_1", 1), final=True)
    session_id = player.begin()

    def end():
        player.end(session_id, "d4 d5", rated=True)

    with pg_session_factory() as db:
        if first == "removal":
            remove(db)
            ending = pool.submit(end)
            assert blocked_by(pg_session_factory, pid_of(db))
            db.commit()
            ending.result(timeout=30)
        else:
            locked, finish = Event(), Event()
            real = game_api.rate_pending_imports

            def pause(*args):
                locked.set()
                assert finish.wait(30)
                return real(*args)

            with patch.object(game_api, "rate_pending_imports", pause):
                ending = pool.submit(end)
                assert locked.wait(30)
                pid = pid_of(db)
                removal = pool.submit(remove, db)
                with pg_session_factory() as observer:
                    waited = await_pg_lock(observer, pid, timeout=4)
                finish.set()
                assert waited
                ending.result(timeout=30)
                assert removal.result(timeout=30).games == 1
                db.commit()

    player.db.expire_all()
    sessions = [player.db.get(GameSession, uuid.UUID(id_)) for id_ in (earlier, session_id)]
    assert_is_replay(player.db, sessions, [(1500, "resign")] * 2, user_id=USER_ID)
    assert player.db.query(RatingHistory).count() == 2
    assert player.db.query(ImportedGame).count() == 0
