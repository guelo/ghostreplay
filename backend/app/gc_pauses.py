"""Keep Python's full garbage collections from stalling a score run (g-6qwoj).

A full collection visits every tracked container in the process and stops every thread
while it does. The opening graph and the in-memory opening histories are hundreds of
thousands of containers that live as long as the process, so each visit is wasted, and a
score run allocates enough to trigger one.

``freeze_long_lived`` moves everything alive to CPython's permanent generation, which
collections skip. ``gc_pauses`` measures what collections still cost, for the score run's
log line.
"""

from __future__ import annotations

import gc
import logging
import threading
import time
from typing import NamedTuple

logger = logging.getLogger(__name__)


class GcPauses(NamedTuple):
    """Time this process has spent in garbage collection, whichever thread set it off."""

    total_ms: float = 0.0
    full_collections: int = 0

    def since(self, earlier: GcPauses) -> GcPauses:
        return GcPauses(
            round(self.total_ms - earlier.total_ms, 3),
            self.full_collections - earlier.full_collections,
        )


_pauses = GcPauses()
_collection_started: float | None = None


def _on_collection(phase: str, info: dict[str, int]) -> None:
    """CPython never runs two collections at once, so this needs no lock."""
    global _pauses, _collection_started
    if phase == "start":
        _collection_started = time.perf_counter()
        return
    if _collection_started is None:  # registered partway through this collection
        return
    _pauses = GcPauses(
        _pauses.total_ms + (time.perf_counter() - _collection_started) * 1000.0,
        _pauses.full_collections + (info["generation"] == 2),
    )


gc.callbacks.append(_on_collection)


def gc_pauses() -> GcPauses:
    """Totals since the process started. Compare two readings with ``since``."""
    return _pauses


_freeze_lock = threading.Lock()


def freeze_long_lived(reason: str) -> None:
    """Exempt every object now alive from later collections.

    Costs one full collection, so call it when nobody is waiting. Frozen objects are
    still freed when their last reference goes; only an unreachable cycle would stay.
    Unfreezing first lets this collection free any such cycle left by the previous
    freeze, so calling this repeatedly does not accumulate them.
    """
    with _freeze_lock:
        started = time.perf_counter()
        gc.unfreeze()
        gc.collect()
        gc.freeze()
        pause_ms = (time.perf_counter() - started) * 1000.0
        frozen = gc.get_freeze_count()
    # A count that keeps growing from one line to the next means something is leaking.
    logger.info(
        "gc_freeze reason=%s frozen_objects=%s pause_ms=%.1f", reason, frozen, pause_ms
    )
