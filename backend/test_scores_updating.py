"""``scores_updating``: the opening-score endpoints say when a rebuild is still due.

The state is created the way a saved game creates it: new session rows and the
evidence counter in one transaction, with the background recompute held back.
"""
from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

import pytest

from app.models import OpeningScoreBatch
from app.opening_cache import (
    RecomputeDisposition,
    batch_misses_evidence,
    bump_evidence_seq,
    get_latest_opening_score_batch,
    recompute_opening_scores,
    recompute_opening_scores_if_needed,
)
from app.opening_score_scheduler import OpeningScoreTrigger
from test_opening_cache import (  # noqa: F401 - the singletons fixture is autouse
    _make_graph,
    _make_roots,
    _mock_opening_cache_singletons,
    _seed_black_opening_session,
)

USER = 123


@pytest.fixture
def scheduler():
    """The scheduler facades, held back: requests are recorded and nothing runs."""
    base = "app.opening_score_scheduler."
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.api.openings.get_opening_graph", return_value=_make_graph())
        )
        for module in ("openings", "session"):
            stack.enter_context(
                patch(f"app.api.{module}.get_opening_roots", return_value=_make_roots())
            )
        stack.enter_context(patch(base + "refresh_now", return_value=False))
        stack.enter_context(patch(base + "is_recompute_scheduled", return_value=False))
        yield stack.enter_context(patch(base + "request_recompute"))


def _save_game(db_session):
    session = _seed_black_opening_session(db_session, user_id=USER)
    bump_evidence_seq(db_session, USER, "black")
    db_session.commit()
    return session


def _rebuild(db_session):
    result = recompute_opening_scores_if_needed(db_session, USER, "black")
    assert result.disposition is RecomputeDisposition.REBUILT


def _reader(client, auth_headers):
    headers = auth_headers(user_id=USER)

    def get(path, **params):
        response = client.get(path, params=params, headers=headers)
        assert response.status_code == 200
        return response.json()

    return get


def _tree(get, color="black"):
    return get("/api/openings/tree", player_color=color)


def _status(get, color="black"):
    return get("/api/openings/tree/status", player_color=color)


def test_old_scores_are_marked_until_the_rebuild(
    client, auth_headers, db_session, scheduler
):
    get = _reader(client, auth_headers)
    session = _save_game(db_session)
    _rebuild(db_session)
    recompute_opening_scores(db_session, USER, "white")

    def read():
        openings = get(f"/api/session/{session.id}/openings")
        assert openings["score_status"] == "ready"
        tree, status = _tree(get), _status(get)
        assert tree["cache_state"] == "warm_fresh"
        assert status["state"] == "warm"
        assert status["batch_computed_at"] == tree["batch_computed_at"] is not None
        return (
            [r["scores_updating"] for r in (openings, tree, status)],
            openings["lineage"][-1]["game_count"],
            tree["columns"][0]["nodes"][0]["game_count"],
            status["batch_computed_at"],
        )

    flags, lineage_games, tree_games, first_batch = read()
    assert (flags, lineage_games, tree_games) == ([False] * 3, 1, 1)

    _save_game(db_session)
    assert read() == ([True] * 3, 1, 1, first_batch)
    # Only the color of the saved game is behind.
    assert _tree(get, "white")["scores_updating"] is False
    assert _status(get, "white")["scores_updating"] is False

    _rebuild(db_session)
    flags, lineage_games, tree_games, second_batch = read()
    assert (flags, lineage_games, tree_games) == ([False] * 3, 2, 2)
    assert second_batch != first_batch


def test_a_color_without_a_batch_is_not_updating(
    client, auth_headers, db_session, scheduler
):
    get = _reader(client, auth_headers)
    session = _save_game(db_session)

    openings = get(f"/api/session/{session.id}/openings")
    assert (openings["score_status"], openings["scores_updating"]) == ("pending", False)

    status = _status(get)
    assert status["state"] == "cold"
    assert status["scores_updating"] is False
    assert status["batch_computed_at"] is None
    assert _tree(get)["scores_updating"] is False


@pytest.mark.parametrize("scheduled", [False, True])
def test_status_requests_a_lost_recompute_only(
    client, auth_headers, db_session, scheduler, scheduled
):
    get = _reader(client, auth_headers)
    _save_game(db_session)
    _rebuild(db_session)
    _status(get)
    scheduler.assert_not_called()

    _save_game(db_session)
    with patch(
        "app.opening_score_scheduler.is_recompute_scheduled", return_value=scheduled
    ):
        assert _status(get)["scores_updating"] is True
    if scheduled:
        scheduler.assert_not_called()
    else:
        scheduler.assert_called_once_with(
            USER, "black", source=OpeningScoreTrigger.TREE_STATUS_WARM
        )


def test_a_batch_without_a_recorded_counter_misses_evidence(db_session):
    """Batches from before the counter existed prove nothing about their evidence."""
    _save_game(db_session)
    _rebuild(db_session)
    view = get_latest_opening_score_batch(db_session, USER, "black")
    assert batch_misses_evidence(db_session, view) is False

    db_session.get(OpeningScoreBatch, view.id).evidence_seq = None
    db_session.commit()
    view = get_latest_opening_score_batch(db_session, USER, "black")
    assert batch_misses_evidence(db_session, view) is True
