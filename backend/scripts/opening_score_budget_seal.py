"""What the budget reports' recorded source digests are for.

A digest records which source produced a measurement. Whether a later change to
that source matters depends on what the caller is about to do with the report:

* Summarizing reads measurements that were already taken. No later edit can
  alter them, so drift is reported as provenance and never refuses.
* Remeasuring sets new measurements beside the recorded ones, so it refuses when
  a source that runs inside the measured window changed. Sources that only build
  the synthetic fixture are judged by the fixture they build: the regenerated
  timeline must equal the recorded one.

Digests cover whole files. A comment-only edit to a measured source is still
refused, because a digest cannot show that it was harmless.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MEASURED = "measured"
FIXTURE = "fixture"
REPORTING = "reporting"

SOURCE_ROLES = {
    "backend/app/models.py": (
        MEASURED,
        "defines layout A's tables and the columns copied into B50",
    ),
    "backend/app/opening_cache.py": (
        MEASURED,
        "layout A's timed publication runs its writer",
    ),
    "backend/app/opening_score_storage.py": (
        MEASURED,
        "layout A's timed publication writes its rows through it",
    ),
    "backend/scripts/bench_opening_score_storage.py": (
        MEASURED,
        "reads WAL, footprint, protocol bytes and memory",
    ),
    "backend/scripts/opening_score_storage_adapters.py": (
        MEASURED,
        "holds the timed publish and read calls and B50's DDL",
    ),
    "backend/scripts/opening_score_storage_workload.py": (
        MEASURED,
        "builds and scales the rows that every publication writes",
    ),
    "backend/scripts/remeasure_opening_score_budgets.py": (
        MEASURED,
        "schedules the paired blocks, checkpoints and vacuums",
    ),
    "backend/app/opening_aggregate.py": (
        FIXTURE,
        "reaches the measurement only through the fixture's rows",
    ),
    "backend/app/opening_evidence.py": (
        FIXTURE,
        "reaches the measurement only through the fixture's rows",
    ),
    "backend/app/opening_graph.py": (
        FIXTURE,
        "reaches the measurement only through the fixture's rows",
    ),
    "backend/app/opening_rootcalc.py": (
        FIXTURE,
        "reaches the measurement only through the fixture's rows",
    ),
    "backend/scripts/probe_opening_score_storage_sql.py": (
        REPORTING,
        "separate SQL probe; no budget measurement runs it",
    ),
    "backend/scripts/summarize_opening_score_budgets.py": (
        REPORTING,
        "evaluates measurements after they are taken",
    ),
}
# A source nobody has classified may feed the measurement, so it counts as if it does.
UNCLASSIFIED = (MEASURED, "has no recorded role, so it is assumed to be measured")

# Everything in a timeline except elapsed scorer time and process RSS.
TIMELINE_FIELDS = (
    "actual_sizes",
    "start",
    "end",
    "events",
    "periods",
    "provenance",
    "quantized_control",
    "seed",
)


def repo_path(path, root=ROOT):
    """The selection benchmark records absolute and backend-relative paths."""
    path = Path(path)
    if path.is_absolute():
        return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
    return str(path if path.parts[0] == "backend" else Path("backend") / path)


def source_digest(path, root=ROOT):
    try:
        return hashlib.sha256((root / path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def source_drift(recorded, root=ROOT):
    """Every recorded source whose bytes differ now, with its role and why."""
    drift = {}
    for recorded_path, expected in sorted(recorded.items()):
        path = repo_path(recorded_path, root)
        current = source_digest(path, root)
        if current != expected:
            role, reason = SOURCE_ROLES.get(path, UNCLASSIFIED)
            drift[path] = {
                "recorded_sha256": expected,
                "current_sha256": current,
                "role": role,
                "reason": reason,
            }
    return drift


def describe(drift):
    return "\n".join(
        f"  {path} ({entry['role']}): {entry['reason']}"
        + ("; file is missing" if entry["current_sha256"] is None else "")
        for path, entry in drift.items()
    )


def require_measured_sources(drift):
    """Refuse a remeasurement whose measured code is not the recorded code."""
    measured = {p: e for p, e in drift.items() if e["role"] == MEASURED}
    if not measured:
        return
    message = (
        "new measurements would not be comparable with the recorded ones; "
        f"measured sources changed:\n{describe(measured)}"
    )
    others = [p for p in drift if p not in measured]
    if others:
        message += "\nalso changed, but not a reason to refuse here: " + ", ".join(
            others
        )
    message += (
        "\nRemeasure from a revision whose files match the recorded digests, or "
        "run a new selection benchmark and use its report as --original."
    )
    raise ValueError(message)


def require_same_timeline(regenerated, recorded, drift=None):
    """Refuse a fixture that differs, naming the drifted sources that build it."""
    differing = [f for f in TIMELINE_FIELDS if regenerated[f] != recorded[f]]
    if not differing:
        return
    message = "deterministic timeline changed: " + ", ".join(differing)
    fixture = {p: e for p, e in (drift or {}).items() if e["role"] == FIXTURE}
    if fixture:
        message += f"\nchanged sources that build the fixture:\n{describe(fixture)}"
    raise ValueError(message)
