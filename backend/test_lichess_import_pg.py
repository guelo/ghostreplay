"""Importing Lichess games on PostgreSQL: a real race for the unique key, and the purge.

SQLite tests run on one connection, so two imports can never overlap there.
"""

from __future__ import annotations

import concurrent.futures
import threading
from unittest.mock import patch

import app.api.imports as imports_api
from app.models import Blunder, GameSession, ImportedGame, Position, SessionMove
from app.opening_cache import current_evidence_seq
from app.opportunity_purge import purge_user_training_history
from conftest import pg_required
from test_lichess_import import QUIET
from test_lichess_import_api import URL, recent_game
from test_rating_serialize import _seed_pg_user

pytestmark = pg_required


def test_pg_two_imports_of_one_game_store_it_once(pg_client, pg_session_factory, auth_headers):
    user_id = 7301
    _seed_pg_user(pg_session_factory, user_id)
    headers = auth_headers(user_id=user_id)
    game = recent_game(1)
    # Both requests have looked up the known ids before either of them writes.
    both_looked = threading.Barrier(2)
    real_map = imports_api.map_lichess_game

    def map_together(*args, **kwargs):
        both_looked.wait(timeout=30)
        return real_map(*args, **kwargs)

    def post():
        response = pg_client.post(
            URL, json={"username": "Player_1", "games": [game]}, headers=headers
        )
        assert response.status_code == 200, response.text
        return response.json()["results"][0]

    with patch.object(imports_api, "map_lichess_game", map_together):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [f.result(timeout=60) for f in [pool.submit(post), pool.submit(post)]]

    assert sorted(result["status"] for result in results) == ["duplicate", "imported"]
    with pg_session_factory() as db:
        for model, count in ((GameSession, 1), (ImportedGame, 1), (Blunder, 1), (Position, 11)):
            assert db.query(model).filter_by(user_id=user_id).count() == count, model
        assert db.query(SessionMove).count() == len(QUIET.split())
        assert current_evidence_seq(db, user_id, "white") == 1


def test_pg_games_can_be_imported_again_after_a_purge(
    pg_client, pg_session_factory, auth_headers
):
    user_id = 7302
    _seed_pg_user(pg_session_factory, user_id)
    headers = auth_headers(user_id=user_id)

    def run():
        body = pg_client.post(URL, headers=headers, json={
            "username": "Player_1", "final": True,
            "games": [recent_game(1, hours_ago=30), recent_game(2, hours_ago=20, color="black",
                                                               entries={})],
        }).json()
        outcomes = [(result["status"], result["target"]) for result in body["results"]]
        return outcomes, body["rating"]["games_played"]

    first = run()
    assert first == ([("imported", "new"), ("imported", "none")], 2)
    assert run() == ([("duplicate", "none")] * 2, 2)
    with pg_session_factory() as db:
        purge_user_training_history(db, user_id=user_id)
        db.commit()
    assert run() == first
