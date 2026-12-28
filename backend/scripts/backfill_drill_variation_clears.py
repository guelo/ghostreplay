"""Write ``drill_variation_clears`` rows for drills that predate them (g-6sdva).

The history shown to players is reconstructed from saved moves when it is read, so this
is not needed for correctness. It gives indexed lookups the same rows.

A clear is taken from the drill's confirmed target and its last accepted ply, or for
older drills from the player moves the opponent answered. ``cleared_at`` stays NULL,
because when those clears happened is unknown. Existing rows are left alone, so running
it again adds nothing.

Nothing is written without ``--apply``. ``--started-before`` keeps drills in play out.

Example::

    python scripts/backfill_drill_variation_clears.py --started-before 2026-12-28T00:00:00Z
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.drill_variations import add_missing_clears  # noqa: E402
from app.models import GameSession  # noqa: E402
from app.opening_densify import routing_view  # noqa: E402
from app.opening_graph import get_opening_graph  # noqa: E402
from app.row_locks import for_no_key_update  # noqa: E402
from app.session_contracts import DRILL_SESSION_MODE, VISIBLE_DRILL_STATE  # noqa: E402


def _utc_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def run_backfill(db, *, started_before: datetime, apply: bool) -> tuple[int, int, int]:
    """Returns (drills read, drills with a missing row, rows added or due)."""
    session_ids = db.scalars(
        select(GameSession.id)
        .where(
            GameSession.session_mode == DRILL_SESSION_MODE,
            GameSession.drill_state != VISIBLE_DRILL_STATE,
            GameSession.drill_root_reached_ply.is_not(None),
            GameSession.started_at < started_before,
        )
        .order_by(GameSession.started_at, GameSession.id)
    ).all()
    db.rollback()
    routing = routing_view(get_opening_graph())
    affected = rows = 0
    for session_id in session_ids:
        # One drill per transaction, so a live request never waits behind the whole run.
        query = db.query(GameSession).filter(GameSession.id == session_id)
        session = (for_no_key_update(query) if apply else query).first()
        added = add_missing_clears(db, routing, session) if session is not None else 0
        if apply:
            db.commit()
        else:
            db.rollback()
        affected += bool(added)
        rows += added
    return len(session_ids), affected, rows


def main(argv: list[str] | None = None, *, session_factory=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--started-before", type=_utc_datetime, required=True)
    parser.add_argument("--apply", action="store_true", help="Write the rows.")
    args = parser.parse_args(argv)
    db = (session_factory or SessionLocal)()
    try:
        drills, affected, rows = run_backfill(
            db, started_before=args.started_before, apply=args.apply
        )
    finally:
        db.close()
    verb = "added" if args.apply else "would add (dry run)"
    print(f"drills_read={drills} drills_missing_rows={affected} rows {verb}: {rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
