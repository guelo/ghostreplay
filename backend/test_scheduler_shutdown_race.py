"""A ``shutdown()`` that lands during an enqueue must win (g-shutdown-restart).

The four background schedulers start their worker from the call that accepts work.
When the accept and the start were separate steps, a ``shutdown()`` that finished
between them was undone: the start cleared the latch and left a live worker, which
could then run while the app was disposing the database engine.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.opening_baseline_scheduler import OpeningBaselineScheduler
from app.opening_cache import OpeningScoreRecomputeResult, RecomputeDisposition
from app.opening_score_delta import BaselineSnapshotSource
from app.opening_score_delta_lane import OpeningScoreDeltaLane
from app.opening_score_scheduler import OpeningScoreScheduler, OpeningScoreTrigger
from app.session_evidence_scheduler import SessionEvidenceScheduler

TRIGGER = OpeningScoreTrigger.CACHED_SCORE_READER_WARM


# Each builder returns a scheduler that appends the user id of every job it runs.
def _delta_lane(ran: list[int]) -> OpeningScoreDeltaLane:
    def publish(db, user_id, player_color, requests, *, on_complete):
        ran.append(user_id)
        return len(requests)

    return OpeningScoreDeltaLane(session_factory=MagicMock, publish=publish)


def _baseline(ran: list[int]) -> OpeningBaselineScheduler:
    def run_job(db, *, session_id, user_id, player_color):
        ran.append(user_id)
        return BaselineSnapshotSource.CACHED_FRESH.value

    return OpeningBaselineScheduler(session_factory=MagicMock, run_job=run_job)


def _recompute(ran: list[int]) -> OpeningScoreScheduler:
    def recompute(db, user_id, player_color):
        ran.append(user_id)
        return OpeningScoreRecomputeResult(
            disposition=RecomputeDisposition.NO_EVIDENCE, batch=None
        )

    return OpeningScoreScheduler(session_factory=MagicMock, recompute=recompute)


def _evidence(ran: list[int]) -> SessionEvidenceScheduler:
    def run_side_effects(db, *, user_id, **kwargs):
        ran.append(user_id)

    return SessionEvidenceScheduler(
        session_factory=MagicMock, run_side_effects=run_side_effects
    )


@dataclass(frozen=True)
class _EntryPoint:
    build: Callable
    submit: Callable


ENTRY_POINTS = {
    "delta_lane.enqueue": _EntryPoint(
        _delta_lane, lambda s, user_id: s.enqueue(user_id, "white", uuid.uuid4())
    ),
    "baseline.enqueue": _EntryPoint(
        _baseline, lambda s, user_id: s.enqueue(uuid.uuid4(), user_id, "white")
    ),
    "recompute.request_recompute": _EntryPoint(
        _recompute,
        lambda s, user_id: s.request_recompute(user_id, "white", source=TRIGGER),
    ),
    "recompute.refresh_now": _EntryPoint(
        _recompute, lambda s, user_id: s.refresh_now(user_id, "white", source=TRIGGER)
    ),
    "evidence.enqueue": _EntryPoint(
        _evidence,
        lambda s, user_id: s.enqueue(
            uuid.uuid4(),
            user_id,
            "white",
            [SimpleNamespace(move_number=1, color="white")],
        ),
    ),
}


def _shut_down_at_next_lock_release(scheduler) -> None:
    """Run a whole ``shutdown()`` the moment the next caller lets go of the lock."""
    real = scheduler._cond

    class ShutDownOnRelease:
        def __enter__(self):
            scheduler._cond = real  # once only: the worker must use the real one
            return real.__enter__()

        def __exit__(self, *exc):
            real.__exit__(*exc)
            scheduler.shutdown(drain=True, timeout=5.0)

    scheduler._cond = ShutDownOnRelease()


@pytest.mark.parametrize("entry_point", ENTRY_POINTS.values(), ids=ENTRY_POINTS.keys())
def test_shutdown_during_an_enqueue_stays_shut(entry_point):
    ran: list[int] = []
    scheduler = entry_point.build(ran)
    try:
        _shut_down_at_next_lock_release(scheduler)
        entry_point.submit(scheduler, 1)

        assert scheduler._shutdown is True
        assert scheduler._thread is None
        assert ran == [1], "work accepted before the shutdown must still be drained"

        entry_point.submit(scheduler, 2)
        assert scheduler._thread is None

        # Only an explicit start(), as at app boot, brings the scheduler back.
        scheduler.start()
        entry_point.submit(scheduler, 3)
        scheduler.shutdown(drain=True, timeout=5.0)
        assert ran == [1, 3]
    finally:
        scheduler.shutdown(drain=False, timeout=5.0)


@pytest.mark.parametrize("build", [_delta_lane, _recompute, _evidence])
def test_flush_pending_does_not_restart_a_stopped_scheduler(build):
    scheduler = build([])
    try:
        scheduler.shutdown(drain=True, timeout=5.0)
        scheduler.flush_pending(timeout=5.0)

        assert scheduler._shutdown is True
        assert scheduler._thread is None
    finally:
        scheduler.shutdown(drain=False, timeout=5.0)


def _stop_with_work_stranded(entry_point: _EntryPoint, ran: list[int]):
    """Return a stopped scheduler still holding a job, its worker never started."""
    scheduler = entry_point.build(ran)
    with patch.object(
        threading.Thread, "start", side_effect=RuntimeError("thread start failed")
    ):
        entry_point.submit(scheduler, 1)
        scheduler.shutdown(drain=True, timeout=5.0)
    return scheduler


@pytest.mark.parametrize("entry_point", ENTRY_POINTS.values(), ids=ENTRY_POINTS.keys())
def test_shutdown_stays_shut_when_the_worker_cannot_start(entry_point):
    ran: list[int] = []
    scheduler = _stop_with_work_stranded(entry_point, ran)
    try:
        assert scheduler._shutdown is True

        entry_point.submit(scheduler, 2)
        assert scheduler._thread is None

        scheduler.start()
        scheduler.shutdown(drain=True, timeout=5.0)
        assert ran == [1]
    finally:
        scheduler.shutdown(drain=False, timeout=5.0)


@pytest.mark.parametrize(
    "name", ["delta_lane.enqueue", "recompute.request_recompute", "evidence.enqueue"]
)
def test_flush_pending_rejects_a_stopped_scheduler_with_work_queued(name):
    scheduler = _stop_with_work_stranded(ENTRY_POINTS[name], [])
    try:
        # TimeoutError is not a RuntimeError, so waiting out the bound fails this.
        with pytest.raises(RuntimeError, match="stopped with work still queued"):
            scheduler.flush_pending(timeout=5.0)
    finally:
        scheduler.shutdown(drain=False, timeout=5.0)
