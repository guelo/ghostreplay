"""Background warm-up and checking of the in-memory opening history (g-6qwoj)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from unittest.mock import patch

import pytest

import app.opening_history_worker as worker_module
from app.opening_cache import (
    RecomputeDisposition,
    bump_evidence_seq,
    current_cache_epoch,
    current_evidence_seq,
    recompute_opening_scores_if_needed,
)
from app.opening_history_worker import OpeningHistoryWorker
from app.opening_score_delta_lane import OpeningScoreDeltaLane
from conftest import TestingSessionLocal
from test_drill_api import ROOT_FEN as DRILL_ROOT_FEN, _roots
from test_opening_cache import _make_graph, _make_roots, _seed_black_opening_session
from test_opening_evidence import FEN_ROOT, branching_graph  # noqa: F401 - fixture
from test_opening_history import LINES, USER, HistoryWorld

# Bound at import, before the autouse fixture that stubs the module's own name.
_real_enqueue_check = worker_module.enqueue_history_check


@pytest.fixture
def world(db_session, branching_graph):  # noqa: F811
    return HistoryWorld(db_session, branching_graph)


def _worker(world: HistoryWorld, **overrides) -> OpeningHistoryWorker:
    settings = dict(
        session_factory=TestingSessionLocal,
        store=world.store,
        load_graph=lambda: world.graph,
        lane_is_busy=lambda: False,
        freeze=lambda _reason: None,
        auto_start=False,
    )
    return OpeningHistoryWorker(**{**settings, **overrides})


def _enqueue_check(worker, world, overlay=None) -> None:
    worker.enqueue_check(
        USER,
        "white",
        overlay or world.full("white"),
        evidence_seq=current_evidence_seq(world.db, USER, "white"),
        cache_epoch=current_cache_epoch(world.db),
    )


def _outcomes(caplog) -> list[str]:
    return [
        record.getMessage().split("outcome=")[1].split()[0]
        for record in caplog.records
        if record.getMessage().startswith("opening_history_check ")
    ]


def test_warm_loads_the_history_and_then_stops_asking(world):
    worker = _worker(world)
    worker.enqueue_warm(USER, "white")
    worker.enqueue_warm(USER, "white")
    assert len(worker._pending) == 1

    worker.run_pending()

    assert world.store.is_loaded(USER, "white")
    assert not world.store.is_loaded(USER, "black")
    worker.enqueue_warm(USER, "white")
    assert not worker._pending
    world.held("white")


def test_warm_is_not_queued_when_the_history_is_off(world):
    world.store.enabled = False
    worker = _worker(world)
    worker.enqueue_warm(USER, "white")
    assert not worker._pending


def test_new_histories_are_frozen_once_and_only_while_nobody_waits(world):
    """The freeze stops the process, so it must not land on a player's wait. A drill that
    ends while its history is loading leaves it to the check after the recompute."""
    frozen: list[str] = []
    busy = True
    worker = _worker(world, freeze=frozen.append, lane_is_busy=lambda: busy)
    worker.enqueue_warm(USER, "white")
    worker.enqueue_warm(USER, "black")
    worker.run_pending()
    assert world.store.is_loaded(USER, "white") and not frozen

    busy = False
    _enqueue_check(worker, world)
    worker.run_pending()
    assert frozen == ["history"]

    # An update to a held history is small, so it is not worth another stop.
    world.play("white", LINES[0])
    world.commit()
    world.held("white")
    _enqueue_check(worker, world)
    worker.run_pending()
    assert frozen == ["history"]


def test_a_history_the_lane_loaded_is_frozen_too(world):
    frozen: list[str] = []
    worker = _worker(world, freeze=frozen.append)
    world.held("white")
    _enqueue_check(worker, world)
    worker.run_pending()
    assert frozen == ["history"]


def test_a_failed_freeze_is_retried_and_leaves_the_worker_running(world, caplog):
    attempts: list[str] = []

    def freeze(reason: str) -> None:
        attempts.append(reason)
        if len(attempts) == 1:
            raise RuntimeError("freeze")

    worker = _worker(world, freeze=freeze)
    worker.enqueue_warm(USER, "white")
    worker.run_pending()  # must not raise: that would end the worker's thread
    assert attempts == ["history"]
    assert "opening history freeze failed" in caplog.text

    for _ in range(2):
        _enqueue_check(worker, world)
        worker.run_pending()
    assert attempts == ["history"] * 2


def test_a_history_loaded_during_a_freeze_gets_the_next_one(world):
    frozen: list[str] = []

    def freeze(reason: str) -> None:
        frozen.append(reason)
        if len(frozen) == 1:
            world.held("black")

    worker = _worker(world, freeze=freeze)
    worker.enqueue_warm(USER, "white")
    for _ in range(3):
        worker.run_pending()
    assert frozen == ["history"] * 2


def test_shutdown_during_a_load_skips_the_freeze(world):
    """An exiting process gains nothing from it, and shutdown would wait for it."""
    frozen: list[str] = []
    worker = _worker(world, freeze=frozen.append)

    def load_graph():
        worker.shutdown()
        return world.graph

    worker.load_graph = load_graph
    worker.enqueue_warm(USER, "white")
    worker.run_pending()
    assert world.store.is_loaded(USER, "white") and not frozen


def test_check_reports_a_match(world, caplog):
    world.assert_parity(mode="cold")
    worker = _worker(world)
    _enqueue_check(worker, world)
    with caplog.at_level(logging.INFO, logger="app.opening_history_worker"):
        worker.run_pending()
    assert _outcomes(caplog) == ["match"]


def test_check_reports_a_mismatch_without_leaking_evidence(world, caplog):
    world.assert_parity(mode="cold")
    world.history("white")._positions[FEN_ROOT].node.live_attempts += 1
    worker = _worker(world)
    _enqueue_check(worker, world)

    with caplog.at_level(logging.INFO, logger="app.opening_history_worker"):
        worker.run_pending()

    (record,) = [r for r in caplog.records if "opening_history_check" in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert "outcome=mismatch " in record.getMessage()
    assert "fields=nodes " in record.getMessage()
    assert FEN_ROOT not in record.getMessage()
    assert not any(sid in record.getMessage() for sid in world.games["white"])
    assert not world.store.is_enabled(USER, "white")


def test_check_is_skipped_when_the_evidence_moved_or_the_lane_is_busy(world, caplog):
    """Busy with anyone's scores: the lane has one thread and Python runs one at a time,
    so a check for this player would slow another player's wait."""
    world.assert_parity(mode="cold")
    lane = OpeningScoreDeltaLane(auto_start=False)
    lane.enqueue(USER + 1, "black", uuid.uuid4())
    worker = _worker(world)
    _enqueue_check(worker, world)
    world.play("white", LINES[0])
    bump_evidence_seq(world.db, USER, "white")
    world.commit()
    busy = _worker(world, lane_is_busy=worker_module._lane_is_busy)
    _enqueue_check(busy, world)

    with (
        caplog.at_level(logging.INFO, logger="app.opening_history_worker"),
        patch("app.opening_score_delta_lane._lane", lane),
    ):
        worker.run_pending()
        busy.run_pending()

    assert _outcomes(caplog) == ["skipped_drift", "skipped_busy"]
    assert world.store.is_enabled(USER, "white")


def test_check_keeps_no_overlay_it_cannot_use(world):
    """An overlay is large, so one that could never be compared is not queued."""
    worker = _worker(world)
    _enqueue_check(worker, world)  # nothing held yet
    world.assert_parity(mode="cold")
    worker.enqueue_check(
        USER, "white", world.full("white"), evidence_seq=0, cache_epoch=None
    )
    assert not worker._pending


def test_latest_check_replaces_an_earlier_one_and_the_queue_is_bounded(world, caplog):
    world.assert_parity(mode="cold")
    worker = _worker(world, max_pending_keys=1)
    first, second = world.full("white"), world.full("white")
    _enqueue_check(worker, world, first)
    _enqueue_check(worker, world, second)
    assert worker._pending[(USER, "white")].check.overlay is second
    with caplog.at_level(logging.WARNING, logger="app.opening_history_worker"):
        worker.enqueue_warm(USER + 1, "white")
    assert list(worker._pending) == [(USER, "white")]
    assert "queue is full" in caplog.text


def test_a_failing_job_is_logged_and_the_worker_goes_on(world, caplog):
    def broken_graph():
        raise RuntimeError("no graph")

    worker = _worker(world, load_graph=broken_graph)
    worker.enqueue_warm(USER, "white")
    worker.enqueue_warm(USER, "black")
    with caplog.at_level(logging.ERROR, logger="app.opening_history_worker"):
        worker.run_pending()
    assert caplog.text.count("opening history job failed") == 2
    assert not worker._pending and not worker._inflight


def test_thread_runs_jobs_and_shutdown_drops_queued_ones(world):
    started, release, ran = threading.Event(), threading.Event(), []
    worker = _worker(world, auto_start=True)

    def job(key, jobs):
        ran.append(key)
        started.set()
        assert release.wait(timeout=10)

    with patch.object(worker, "_run_one", job):
        worker.enqueue_warm(USER, "white")
        assert started.wait(timeout=10)
        worker.enqueue_warm(USER, "black")
        stopper = threading.Thread(target=worker.shutdown)
        stopper.start()
        while not worker._shutdown:
            time.sleep(0.001)
        release.set()
        stopper.join(timeout=10)
        assert not stopper.is_alive()
        worker.enqueue_warm(USER, "black")  # refused after shutdown

    assert ran == [(USER, "white")]
    assert worker._thread is None and not worker._pending


def test_shutdown_right_after_a_job_is_accepted_stays_shut(world):
    """The recompute can offer a check while the app is stopping. A thread started after
    ``shutdown`` returned would use an engine that is being disposed."""
    worker = _worker(world, auto_start=True)
    real = worker._cond

    class ShutdownOnRelease:
        def __enter__(self):
            worker._cond = real  # once only: the worker's own thread uses the real one
            return real.__enter__()

        def __exit__(self, *exc):
            real.__exit__(*exc)
            worker.shutdown()

    worker._cond = ShutdownOnRelease()
    with patch.object(worker, "_run_one", lambda *_: None):
        worker.enqueue_warm(USER, "white")

    assert worker._shutdown and worker._thread is None


def test_facades_never_raise():
    with patch.object(worker_module, "_worker", None):
        worker_module.enqueue_history_warm(1, "white")
        _real_enqueue_check(1, "white", None, evidence_seq=0, cache_epoch=1)


def test_every_rebuild_offers_its_overlay_for_checking(db_session, _no_op_history_worker):
    """Cache miss and evidence change both rebuild; a cached return does not."""
    check = _no_op_history_worker[2]
    _seed_black_opening_session(db_session)
    with (
        patch("app.opening_cache.get_opening_graph", return_value=_make_graph()),
        patch("app.opening_cache.get_opening_roots", return_value=_make_roots()),
    ):
        first = recompute_opening_scores_if_needed(db_session, 123, "black")
        assert first.disposition is RecomputeDisposition.REBUILT
        assert check.call_count == 1

        cached = recompute_opening_scores_if_needed(db_session, 123, "black")
        assert cached.disposition is RecomputeDisposition.CACHED
        assert check.call_count == 1

        bump_evidence_seq(db_session, 123, "black")
        db_session.commit()
        again = recompute_opening_scores_if_needed(db_session, 123, "black")
        assert again.disposition is RecomputeDisposition.REBUILT

    assert check.call_count == 2
    user_id, color, overlay = check.call_args.args
    assert (user_id, color) == (123, "black") and overlay.nodes
    assert check.call_args.kwargs == {
        "evidence_seq": current_evidence_seq(db_session, 123, "black"),
        "cache_epoch": current_cache_epoch(db_session),
    }


def test_start_routes_warm_the_colour_being_played(
    client, auth_headers, _no_op_history_worker
):
    game, drill, _ = _no_op_history_worker
    response = client.post(
        "/api/game/start",
        json={"engine_elo": 1500, "player_color": "black"},
        headers=auth_headers(user_id=123),
    )
    assert response.status_code == 201
    game.assert_called_once_with(123, "black")

    with patch("app.api.drills.get_opening_roots", return_value=_roots()):
        response = client.post(
            "/api/drills/start",
            json={
                "opening_key": DRILL_ROOT_FEN,
                "player_color": "white",
                "engine_elo": 1500,
                "strictness": "standard",
            },
            headers=auth_headers(user_id=123),
        )
    assert response.status_code == 201
    drill.assert_called_once_with(123, "white")
