"""Two scheduled drills started at once, on PostgreSQL (g-acsr)."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.api import drills
from app.drill_scheduler import ASSIGNMENT_LOCK_CLASSID, build_reply_pool
from app.fen import active_color
from app.opening_densify import routing_view
from app.opening_graph import get_opening_graph
from app.opening_roots import get_opening_roots
from pg_gate_plugin import pg_gate

USER = 9612


def _anchor_with_replies(count: int) -> tuple[str, str]:
    """An opening with the opponent to move and exactly ``count`` replies in reach."""
    routing = routing_view(get_opening_graph())
    for fen in sorted(get_opening_roots()._roots):
        color = "black" if active_color(fen) == "white" else "white"
        if len(build_reply_pool(routing, fen, color).candidates) == count and len(
            build_reply_pool(routing, fen, color, set()).candidates
        ) == count:
            return fen, color
    raise AssertionError("no such opening")


@pg_gate
@pytest.mark.parametrize(
    "replies,distinct,practised", [(2, 2, False), (2, 2, True), (1, 1, False)]
)
def test_pg_starts_at_once_get_different_targets(
    pg_client, pg_session_factory, auth_headers, replies, distinct, practised
):
    anchor, color = _anchor_with_replies(replies)
    first_is_planned = threading.Event()
    real_history = drills.load_drill_history

    def second_waits_for_the_lock() -> bool:
        with pg_session_factory() as db:
            return bool(db.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND classid = :classid AND NOT granted"
                ),
                {"classid": ASSIGNMENT_LOCK_CLASSID},
            ).scalar_one())

    def history(*args, **kwargs):
        # Runs after the target is chosen and before the commit.
        if not first_is_planned.is_set():
            first_is_planned.set()
            deadline = time.monotonic() + 20
            while not second_waits_for_the_lock():
                assert time.monotonic() < deadline, "the second start never waited"
                time.sleep(0.02)
        return real_history(*args, **kwargs)

    def start():
        return pg_client.post(
            "/api/drills/start",
            headers=auth_headers(user_id=USER),
            json={
                "opening_key": anchor, "player_color": color, "engine_elo": 1500,
                "strictness": "standard", "schedule": {"kind": "next"},
            },
        )

    if practised:
        earlier = start()
        assert earlier.status_code == 201
        with pg_session_factory() as db:
            db.execute(
                text(
                    "UPDATE game_sessions SET drill_state = 'root_reached', "
                    "drill_root_reached_ply = :ply WHERE id = :sid"
                ),
                {
                    "ply": len(earlier.json()["assignment"]["route"]),
                    "sid": earlier.json()["session_id"],
                },
            )
            db.commit()

    with patch("app.api.drills.load_drill_history", history), ThreadPoolExecutor(2) as threads:
        first = threads.submit(start)
        assert first_is_planned.wait(30)
        second = threads.submit(start)
        responses = [first.result(60), second.result(60)]
    assert [r.status_code for r in responses] == [201, 201]
    targets = {r.json()["assignment"]["target"]["position_fen"] for r in responses}
    assert len(targets) == distinct
