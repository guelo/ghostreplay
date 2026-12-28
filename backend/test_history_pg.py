"""History paging on PostgreSQL.

SQLite sorts NULLs, timestamps and ids by other rules, so test_imported_sessions.py
passing there does not show that no game is skipped or repeated here.
"""

import pytest

from conftest import pg_required
from test_imported_sessions import USER_ID, history_pages, seed_paging_games

pytestmark = pg_required


@pytest.mark.parametrize("limit", [1, 2, 100])
def test_pg_history_pages_return_every_game_once(
    pg_client, pg_session_factory, auth_headers, limit
):
    with pg_session_factory() as db:
        expected = seed_paging_games(db)
    pages = history_pages(pg_client, auth_headers(user_id=USER_ID), limit=limit)
    assert [g["session_id"] for page in pages for g in page["games"]] == expected
