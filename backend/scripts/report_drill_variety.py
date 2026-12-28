"""How varied drills were, before and after replies were scheduled (g-acsr).

Read-only. It compares the replies the opponent actually played, from saved rows, so both
periods are measured the same way and no assignment is needed for the first one. Prints
aggregate counts only: no names, IDs or positions. Almost all production drills are one
player's (census 2026-12-21), so read the result as that player's, not as an effect on
players in general.

    set -a; . ~/.ghostreplay-scorecard.env; set +a
    railway run --service Postgres -- \
      sh -c 'DATABASE_URL="$DATABASE_PUBLIC_URL" exec python scripts/report_drill_variety.py'

Drills are grouped by player, colour and the opening the player chose. A reply counts when
it is a book reply below that opening, played at or after the drill's target. Guided
replies never count. ``--scheduler-live`` defaults to the first saved assignment.
"""
from __future__ import annotations

import argparse
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import inspect, select, text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.drill_practice import Edge, load_session_practice  # noqa: E402
from app.drill_scheduler import build_reply_pool  # noqa: E402
from app.drill_variations import as_utc  # noqa: E402
from app.models import DrillAssignment, GameSession  # noqa: E402
from app.opening_densify import RoutingView, routing_view  # noqa: E402
from app.opening_graph import get_opening_graph  # noqa: E402
from app.session_contracts import DRILL_SESSION_MODE, VISIBLE_DRILL_STATE  # noqa: E402

# When Railway created each deployment (UTC). Leaving a drill began to save its whole line, and a retry
# became recognizable, with ccd099e; players saw variation progress from e249ae4.
LINE_CLEAR_LIVE = datetime(2026, 12, 28, 1, 58, 16, tzinfo=timezone.utc)
PROGRESS_LIVE = datetime(2026, 12, 28, 7, 11, 26, tzinfo=timezone.utc)

BEFORE = "before variation progress"
PROGRESS = "variation progress"
SCHEDULED = "scheduled replies"
PERIODS = (BEFORE, PROGRESS, SCHEDULED)

WINDOW = 10
RECENT = 3

# Why a drill is left out of the variety measures, in the order it is decided.
RETRY = "retry"
EXPLICIT = "picked by the player"
UNREACHED = "never reached the target"
NOTHING = "no reply to choose"
SINGLE = "one reply to choose"
UNFACED = "no book reply played"
EXCLUSIONS = (RETRY, EXPLICIT, UNREACHED, NOTHING, SINGLE, UNFACED)


@dataclass(frozen=True)
class Drill:
    group: tuple[int, str, str]  # player, colour, opening
    period: str
    excluded: str | None
    # Book replies the opponent played, in order, from the target on.
    faced: tuple[str, ...]
    reached: bool
    cleared: bool
    terminal_reason: str | None


@dataclass(frozen=True)
class Variety:
    drills: int
    windows: int
    first_per_window: float | None
    all_per_window: float | None
    faced_per_drill: float | None
    repeats_last: tuple[int, int]
    repeats_recent: tuple[int, int]


def load_drills(
    db: Session, routing: RoutingView, *, since: datetime, scheduler_live: datetime | None
) -> list[Drill]:
    """Every drill since ``since``, oldest first within each group."""
    assignments: dict[uuid.UUID, tuple[str, str, str | None]] = {}
    if inspect(db.connection()).has_table(DrillAssignment.__tablename__):
        rows = db.execute(
            select(
                DrillAssignment.session_id, DrillAssignment.anchor_fen, DrillAssignment.kind,
                DrillAssignment.draw, DrillAssignment.created_at,
            )
        ).all()
        assignments = {row.session_id: (row.anchor_fen, row.kind, row.draw) for row in rows}
        if scheduler_live is None and rows:
            scheduler_live = min(as_utc(row.created_at) for row in rows)

    by_player: defaultdict[tuple[int, str], list] = defaultdict(list)
    for row in db.execute(
        select(
            GameSession.id, GameSession.user_id, GameSession.player_color,
            GameSession.started_at, GameSession.drill_opening_key,
            GameSession.drill_root_reached_ply, GameSession.drill_cleared_at,
            GameSession.drill_terminal_reason, GameSession.drill_replay_line,
        ).where(
            GameSession.session_mode == DRILL_SESSION_MODE,
            GameSession.drill_state != VISIBLE_DRILL_STATE,
            GameSession.drill_opening_key.is_not(None),
            GameSession.started_at >= since,
        )
    ):
        by_player[row.user_id, row.player_color].append(row)

    drills: list[Drill] = []
    for (user_id, color), rows in sorted(by_player.items()):
        rows.sort(key=lambda row: (as_utc(row.started_at), row.id))
        anchors = {
            row.id: assignments[row.id][0] if row.id in assignments else row.drill_opening_key
            for row in rows
        }
        below = {fen: build_reply_pool(routing, fen, color) for fen in set(anchors.values())}
        edges: set[Edge] = set().union(*(pool.edges for pool in below.values()))
        practice = load_session_practice(db, user_id=user_id, player_color=color, edges=edges)
        faced_by_session = {session.session_id: session.faced for session in practice}

        # Replayed in order, so each drill's pool uses the moves known when it started.
        known: set[Edge] = set()
        waiting = iter(practice)
        upcoming = next(waiting, None)
        for row in rows:
            while upcoming is not None and upcoming.order < (as_utc(row.started_at), row.id):
                known |= upcoming.known
                upcoming = next(waiting, None)
            anchor = anchors[row.id]
            targets = below[anchor].candidates
            faced = tuple(
                edge[1]
                for _ply, edge in sorted(faced_by_session.get(row.id, {}).items())
                # The opening itself is not a reply below it.
                if edge[1] in targets and edge[1] != anchor
            )
            _anchor, kind, _draw = assignments.get(row.id, (anchor, None, None))
            choices = len(build_reply_pool(routing, anchor, color, known).candidates)
            drills.append(Drill(
                group=(user_id, color, anchor),
                period=_period(as_utc(row.started_at), scheduler_live),
                excluded=_exclusion(row, kind, choices, faced),
                faced=faced,
                reached=row.drill_root_reached_ply is not None,
                cleared=row.drill_cleared_at is not None,
                terminal_reason=row.drill_terminal_reason,
            ))
    return drills


def _period(started: datetime, scheduler_live: datetime | None) -> str:
    if scheduler_live is not None and started >= scheduler_live:
        return SCHEDULED
    return PROGRESS if started >= PROGRESS_LIVE else BEFORE


def _exclusion(row, kind: str | None, choices: int, faced: Sequence[str]) -> str | None:
    if kind == "retry" or row.drill_replay_line is not None:
        return RETRY
    if kind == "explicit":
        return EXPLICIT
    if row.drill_root_reached_ply is None:
        return UNREACHED
    if choices == 0:
        return NOTHING
    if choices == 1:
        return SINGLE
    return None if faced else UNFACED


def measure(drills: Iterable[Drill]) -> Variety:
    """Variety over drills of one period, never mixing two openings in one window."""
    groups: defaultdict[tuple[int, str, str], list[Drill]] = defaultdict(list)
    for drill in drills:
        if drill.excluded is None:
            groups[drill.group].append(drill)
    first_counts: list[int] = []
    all_counts: list[int] = []
    last = [0, 0]
    recent = [0, 0]
    for group in groups.values():
        firsts = [drill.faced[0] for drill in group]
        for start in range(len(group) - WINDOW + 1):
            window = group[start : start + WINDOW]
            first_counts.append(len({drill.faced[0] for drill in window}))
            all_counts.append(len({reply for drill in window for reply in drill.faced}))
        for index in range(1, len(firsts)):
            last[0] += firsts[index] == firsts[index - 1]
            last[1] += 1
            recent[0] += firsts[index] in firsts[max(0, index - RECENT) : index]
            recent[1] += 1
    counted = [drill for group in groups.values() for drill in group]
    return Variety(
        drills=len(counted),
        windows=len(first_counts),
        first_per_window=mean(first_counts) if first_counts else None,
        all_per_window=mean(all_counts) if all_counts else None,
        faced_per_drill=mean(len(drill.faced) for drill in counted) if counted else None,
        repeats_last=(last[0], last[1]),
        repeats_recent=(recent[0], recent[1]),
    )


def _outcomes(drills: list[Drill]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for drill in drills:
        counts["reached the target"] += drill.reached
        counts["cleared"] += drill.cleared
        if drill.terminal_reason == "accuracy":
            counts["missed after a clear" if drill.cleared else "missed before a clear"] += 1
        elif drill.terminal_reason == "off_route":
            counts["left the route"] += 1
        elif drill.terminal_reason is None and not drill.cleared:
            counts["left without a clear"] += 1
    return counts


OUTCOMES = (
    "reached the target", "cleared", "missed before a clear", "missed after a clear",
    "left the route", "left without a clear",
)


def _share(part: int, whole: int) -> str:
    return f"{part}/{whole} ({part / whole:.0%})" if whole else "-"


def _number(value: float | None) -> str:
    return f"{value:.1f}" if value is not None else "-"


def render(drills: list[Drill]) -> str:
    lines = [
        "Drill variety, by period. One player usually makes up almost all of it.",
        f"Windows are {WINDOW} drills in a row of one opening and colour.",
    ]
    for period in PERIODS:
        mine = [drill for drill in drills if drill.period == period]
        lines += ["", f"{period}: {len(mine)} drills, {len({d.group[0] for d in mine})} players"]
        if not mine:
            continue
        variety = measure(mine)
        lines += [
            f"  counted                          {variety.drills}",
            f"  different first replies per {WINDOW}   {_number(variety.first_per_window)}"
            f"   ({variety.windows} windows)",
            f"  different replies per {WINDOW}         {_number(variety.all_per_window)}"
            f"   ({_number(variety.faced_per_drill)} faced per drill)",
            f"  same first reply as last drill   {_share(*variety.repeats_last)}",
            f"  same as one of the last {RECENT}        {_share(*variety.repeats_recent)}",
        ]
        excluded = Counter(drill.excluded for drill in mine if drill.excluded)
        lines += [f"  left out: {name:<23}{excluded[name]}" for name in EXCLUSIONS if excluded[name]]
        for label, subset in (
            ("retries", [d for d in mine if d.excluded == RETRY]),
            ("other drills", [d for d in mine if d.excluded != RETRY]),
        ):
            if not subset:
                continue
            outcomes = _outcomes(subset)
            lines.append(f"  {label}: {len(subset)}")
            lines += [f"    {name:<24}{_share(outcomes[name], len(subset))}" for name in OUTCOMES]
    return "\n".join(lines)


def _moment(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("include a timezone, such as Z")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drill variety before and after scheduling")
    parser.add_argument("--since", type=_moment, default=LINE_CLEAR_LIVE)
    parser.add_argument("--scheduler-live", type=_moment, default=None)
    args = parser.parse_args(argv)
    try:
        from app.db import SessionLocal

        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.connection(execution_options={
                    "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
                })
                db.execute(text("SET LOCAL statement_timeout = '60s'"))
            drills = load_drills(
                db, routing_view(get_opening_graph()), since=args.since,
                scheduler_live=args.scheduler_live,
            )
    except SQLAlchemyError as error:
        # The message can contain connection details or row values.
        print(f"No report: database error ({type(error).__name__}).", file=sys.stderr)
        return 1
    print(render(drills))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
