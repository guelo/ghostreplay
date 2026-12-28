"""Opt-in hourly maintenance on the API service's recovery-export volume."""
from __future__ import annotations

import logging
import os
import threading
import time

import requests

from app.opportunity_cleanup import CleanupReport, scheduled_sweep
from app.opportunity_fold_recovery import ExpiryReport, expire_fold_artifacts

logger = logging.getLogger(__name__)
PING_URL_ENV = "GHOSTREPLAY_SRS_CLEANUP_PING_URL"
# Whole-ping budget. Below shutdown's 5s join, so a ping in flight when the
# process stops cannot be what makes the job overrun it.
PING_SECONDS = 4.0
# Per connect/read. Shorter, so an ordinary timeout logs its own reason first.
PING_IO_SECONDS = 3.0


def _send_ping(url: str, body: str) -> None:
    # The URL is a secret and requests puts it in its exception messages, so
    # only the exception's type is ever logged.
    try:
        with requests.post(url, data=body.encode(), timeout=PING_IO_SECONDS,
                           stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                logger.warning("srs_cleanup_ping_failed status=%s", response.status_code)
    except Exception as err:
        logger.warning("srs_cleanup_ping_failed error=%s", type(err).__name__)


def _ping(sweep: CleanupReport | None, expiry: ExpiryReport | None, *,
          raised: bool, interrupted: bool) -> None:
    """Tell the external check how this run went. Counts only, never a user ID.

    A run cut short by shutdown did not do all its work, so it never claims
    success; the next process runs at startup and reports then. A failure it
    already saw is still sent.
    """
    url = os.environ.get(PING_URL_ENV, "").strip().rstrip("/")
    if not url:
        return
    # A half that raised has no report; its zeros below are covered by job_failed.
    sweep = sweep or CleanupReport()
    expiry = expiry or ExpiryReport()
    failures = {
        "job_failed": int(raised),
        "export_unavailable": int(sweep.export_unavailable is not None),
        "alerts": len(sweep.alert_users),
        "errors": len(sweep.sweep.errors),
        "orphan_sweep_skipped": int(expiry.orphan_sweep_skipped is not None),
        "undeletable": expiry.undeletable,
    }
    counts = {
        "disabled": int(sweep.disabled),
        "candidates": sweep.sweep.candidates,
        "batches": sweep.sweep.batches,
        "rows_deleted": sweep.sweep.rows_deleted,
        "capped": len(sweep.capped),
        "deferred": len(sweep.deferred),
        "manifests_deleted": expiry.manifests_deleted,
        "artifacts_deleted": expiry.artifacts_deleted,
        "orphans_deleted": expiry.orphans_deleted,
    }
    body = "\n".join(f"{name}={value}" for name, value in (failures | counts).items())
    if any(failures.values()):
        url += "/fail"
    elif interrupted:
        return
    # requests' timeout covers neither DNS nor a server that trickles bytes, so
    # the deadline is this join. An abandoned sender is a daemon thread.
    sender = threading.Thread(target=_send_ping, args=(url, body),
                              name="srs-cleanup-ping", daemon=True)
    sender.start()
    sender.join(PING_SECONDS)
    if sender.is_alive():
        logger.warning("srs_cleanup_ping_failed error=deadline")


def run_once(engine, *, stopped=lambda: False, sleep=time.sleep):
    report = expiry = None
    raised = True
    try:
        # Expiry remains necessary after cleanup is disabled. A failed sweep must
        # not turn finite recovery exports into an unbounded archive.
        try:
            report = scheduled_sweep(engine, stopped=stopped, sleep=sleep)
            logger.info(
                "srs_cleanup_sweep disabled=%s export_unavailable=%s candidates=%s "
                "batches=%s rows_deleted=%s capped=%s deferred=%s alerts=%s errors=%s",
                report.disabled, report.export_unavailable is not None,
                report.sweep.candidates, report.sweep.batches,
                report.sweep.rows_deleted, len(report.capped), len(report.deferred),
                len(report.alert_users), len(report.sweep.errors),
            )
        finally:
            if not stopped():
                expiry = expire_fold_artifacts(engine)
        raised = False
        return report
    finally:
        try:
            _ping(report, expiry, raised=raised, interrupted=stopped())
        except Exception as err:
            logger.warning("srs_cleanup_ping_failed error=%s", type(err).__name__)


class CleanupJob:
    def __init__(self, engine):
        self.engine = engine
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="srs-cleanup", daemon=True)

    def _run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                run_once(self.engine, stopped=self.stop.is_set, sleep=self.stop.wait)
            except Exception:
                logger.exception("srs_cleanup_job_failed")
            # Fixed hourly cadence, no overlapping sweeps or catch-up burst.
            self.stop.wait(max(1, 3600 - (time.monotonic() - started)))

    def shutdown(self):
        self.stop.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            logger.error("srs_cleanup_shutdown_timeout")


def start_cleanup_job(engine):
    if os.environ.get("GHOSTREPLAY_SRS_CLEANUP_JOB_ENABLED", "false").lower() != "true":
        return None
    job = CleanupJob(engine)
    job.thread.start()
    return job
