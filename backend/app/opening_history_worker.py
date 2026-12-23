"""Background upkeep for the in-memory opening history (g-6qwoj).

Two best-effort jobs, neither of which anything waits for:

* WARM: load a (user, colour)'s history when a game or drill starts. The first build in a
  process costs as much as a full rebuild, and this moves that cost off the player's wait
  at the end. A lane run that arrives mid-load waits for it instead of starting again.
* CHECK: after a whole-graph recompute, compare the held history with the overlay that
  recompute built from the database. A confirmed difference switches the history off for
  that user and colour. The recompute has already replaced the scoped scores by then.

After its jobs, if any history was loaded since the last time, the worker exempts it from
garbage collection (``app.gc_pauses``). That stops the process for one full collection, so
it waits for a moment when the score-delta lane has nothing to do.

Own daemon thread, because neither job may delay the lane, the recompute or the baseline
capture. Jobs coalesce per (user, colour) and are never retried: a missed warm-up costs one
slow run, and the next recompute brings the next check.

Single-process assumption: same as the other in-process schedulers.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable

from app.db import SessionLocal
from app.gc_pauses import freeze_long_lived
from app.opening_cache import current_cache_epoch, current_evidence_seq
from app.opening_evidence import EvidenceOverlay
from app.opening_graph import get_opening_graph
from app.opening_history import OpeningHistoryStore, get_history_store

logger = logging.getLogger(__name__)

Key = tuple[int, str]

# Each pending check holds a whole overlay, so the queue stays short. New work beyond the
# bound is dropped rather than queued.
HISTORY_WORKER_MAX_PENDING_KEYS = 16


@dataclass(frozen=True, slots=True)
class _Check:
    overlay: EvidenceOverlay
    evidence_seq: int
    cache_epoch: int


@dataclass(slots=True)
class _Jobs:
    warm: bool = False
    check: _Check | None = None  # latest wins


def _lane_is_busy() -> bool:
    from app.opening_score_delta_lane import get_delta_lane

    return get_delta_lane().has_work()


@dataclass
class OpeningHistoryWorker:
    """Keyed, single-threaded history upkeep. Dependency-injected for tests."""

    session_factory: Callable = SessionLocal
    store: OpeningHistoryStore = field(default_factory=get_history_store)
    load_graph: Callable = get_opening_graph
    lane_is_busy: Callable[[], bool] = _lane_is_busy
    freeze: Callable[[str], None] = freeze_long_lived
    auto_start: bool = True
    max_pending_keys: int = HISTORY_WORKER_MAX_PENDING_KEYS

    _pending: OrderedDict[Key, _Jobs] = field(default_factory=OrderedDict, init=False)
    _inflight: set[Key] = field(default_factory=set, init=False)
    _frozen_load_count: int = field(default=0, init=False)
    _shutdown: bool = field(default=False, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    # ------------------------------------------------------------------
    # Enqueue
    # ------------------------------------------------------------------
    def enqueue_warm(self, user_id: int, player_color: str) -> None:
        if not self.store.is_enabled(user_id, player_color) or self.store.is_loaded(
            user_id, player_color
        ):
            return

        def request(jobs: _Jobs) -> None:
            jobs.warm = True

        self._enqueue((user_id, player_color), request)

    def enqueue_check(
        self,
        user_id: int,
        player_color: str,
        overlay: EvidenceOverlay,
        *,
        evidence_seq: int,
        cache_epoch: int | None,
    ) -> None:
        # Without an epoch the check could not tell a fault from a concurrent change.
        if cache_epoch is None or not self.store.is_loaded(user_id, player_color):
            return

        def request(jobs: _Jobs) -> None:
            jobs.check = _Check(overlay, evidence_seq, cache_epoch)

        self._enqueue((user_id, player_color), request)

    def _enqueue(self, key: Key, request: Callable[[_Jobs], None]) -> None:
        with self._cond:
            if self._shutdown:
                return
            jobs = self._pending.get(key)
            if jobs is None:
                if len(self._pending) >= self.max_pending_keys:
                    logger.warning("opening history worker queue is full; job dropped")
                    return
                jobs = self._pending[key] = _Jobs()
            request(jobs)
            # Under the same lock as the test above, so a job accepted just before
            # ``shutdown`` cannot start a thread after it.
            if self.auto_start:
                self._start_locked()
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------
    def _start_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._worker_loop, name="opening-history-worker", daemon=True
        )
        thread.start()
        self._thread = thread

    def shutdown(self, drain: bool = False, timeout: float = 30.0) -> None:
        """Stop for good, and wait boundedly for a running job. Queued jobs are normally
        dropped: an exiting process has no use for either kind."""
        with self._cond:
            self._shutdown = True
            if not drain:
                self._pending.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            if thread.is_alive():
                raise TimeoutError("opening history worker did not stop before timeout")
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    if self._shutdown:
                        return
                    self._cond.wait()
            self.run_pending()

    def run_pending(self) -> None:
        """Run everything queued, on the caller's thread. Also the test surface."""
        while self._run_next():
            pass
        self._freeze_new_histories()

    def _run_next(self) -> bool:
        with self._lock:
            if not self._pending:
                return False
            key, jobs = self._pending.popitem(last=False)
            self._inflight.add(key)
        try:
            self._run_one(key, jobs)
        finally:
            with self._cond:
                self._inflight.discard(key)
                self._cond.notify_all()
        return True

    def _freeze_new_histories(self) -> None:
        with self._lock:
            if self._shutdown:
                return
        # Read before freezing, so a history loaded meanwhile still gets its own freeze.
        load_count = self.store.load_count
        if load_count == self._frozen_load_count:
            return
        try:
            # Skipping while the lane is busy only delays this: a recompute follows every
            # lane run, and the check it queues comes back here. So does a failure.
            if self.lane_is_busy():
                return
            self.freeze("history")
        except Exception:
            logger.exception("opening history freeze failed")
            return
        self._frozen_load_count = load_count

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def _run_one(self, key: Key, jobs: _Jobs) -> None:
        db = None
        try:
            db = self.session_factory()
            if jobs.warm:
                self._warm(db, *key)
            if jobs.check is not None:
                self._check(db, *key, jobs.check)
        except Exception:
            logger.exception(
                "opening history job failed",
                extra={"user_id": key[0], "player_color": key[1]},
            )
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    logger.exception("opening history worker failed to close session")

    def _warm(self, db, user_id: int, player_color: str) -> None:
        started = time.perf_counter()
        loaded = self.store.warm(db, user_id, player_color, self.load_graph())
        db.rollback()
        logger.info(
            "opening_history_warm user_id=%s color=%s loaded=%s total_ms=%.3f",
            user_id,
            player_color,
            loaded,
            (time.perf_counter() - started) * 1000.0,
        )

    def _check(self, db, user_id: int, player_color: str, check: _Check) -> None:
        started = time.perf_counter()
        result, fields = self.store.check_against_full(
            db,
            user_id,
            player_color,
            self.load_graph(),
            check.overlay,
            counters_unmoved=lambda: (
                current_evidence_seq(db, user_id, player_color) == check.evidence_seq
                and current_cache_epoch(db) == check.cache_epoch
            ),
            lane_is_busy=self.lane_is_busy,
        )
        outcome = result.value
        db.rollback()
        # Field names only: this line must never carry a position, score or session id.
        logger.log(
            logging.ERROR
            if outcome == "mismatch"
            else logging.WARNING
            if outcome == "mismatch_unconfirmed"
            else logging.INFO,
            "opening_history_check outcome=%s user_id=%s color=%s fields=%s "
            "total_ms=%.3f",
            outcome,
            user_id,
            player_color,
            ",".join(fields) or "none",
            (time.perf_counter() - started) * 1000.0,
        )


_worker = OpeningHistoryWorker()


def get_history_worker() -> OpeningHistoryWorker:
    return _worker


def enqueue_history_warm(user_id: int, player_color: str) -> None:
    """Best-effort: a failure here must never reach the ``/start`` handler."""
    try:
        _worker.enqueue_warm(user_id, player_color)
    except Exception:
        logger.exception(
            "opening history warm enqueue failed",
            extra={"user_id": user_id, "player_color": player_color},
        )


def enqueue_history_check(
    user_id: int,
    player_color: str,
    overlay: EvidenceOverlay,
    *,
    evidence_seq: int,
    cache_epoch: int | None,
) -> None:
    """Best-effort: a failure here must never fail the recompute that calls it."""
    try:
        _worker.enqueue_check(
            user_id,
            player_color,
            overlay,
            evidence_seq=evidence_seq,
            cache_epoch=cache_epoch,
        )
    except Exception:
        logger.exception(
            "opening history check enqueue failed",
            extra={"user_id": user_id, "player_color": player_color},
        )
