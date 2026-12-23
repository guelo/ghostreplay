"""Exempting long-lived data from garbage collection, and timing what is left (g-6qwoj)."""

from __future__ import annotations

import gc
import logging
import weakref

from app.gc_pauses import freeze_long_lived, gc_pauses


class _Node:
    """Refers to itself, so only a collection can free it."""

    def __init__(self) -> None:
        self.me = self


def test_pauses_count_collections_between_two_readings():
    before = gc_pauses()
    gc.collect(0)
    young = gc_pauses().since(before)
    gc.collect()
    both = gc_pauses().since(before)

    # An automatic collection may join in at any allocation, so these are lower bounds.
    assert young.total_ms > 0
    assert both.total_ms > young.total_ms
    assert both.full_collections >= 1


def test_freeze_exempts_live_objects_from_collection(caplog):
    kept = _Node()
    with caplog.at_level(logging.INFO, logger="app.gc_pauses"):
        freeze_long_lived("startup")

    assert not any(obj is kept for obj in gc.get_objects())
    (record,) = caplog.records
    assert record.getMessage().startswith("gc_freeze reason=startup frozen_objects=")


def test_freeze_first_frees_what_was_already_garbage():
    gone = weakref.ref(_Node())
    freeze_long_lived("startup")
    assert gone() is None


def test_a_frozen_cycle_is_freed_by_the_next_freeze():
    """Requests in progress are frozen too, and theirs may be unreachable cycles later."""
    in_progress = _Node()
    gone = weakref.ref(in_progress)
    freeze_long_lived("startup")
    del in_progress
    gc.collect()
    assert gone() is not None

    freeze_long_lived("history")
    assert gone() is None
