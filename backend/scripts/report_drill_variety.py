"""How varied drills were, before and after two changes: replies were scheduled (g-acsr),
and Maia3 began to choose the first reply where the book has none (g-drill-offbook).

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
Drills the player narrowed to a focus are left out like their own picks, and counted
separately, because a repeat there is what they asked for.

The last section is about the second change. It takes the first opponent reply after the
chosen opening from every drill that is not a retry, book reply or not, and splits the
time at the first version 2 assignment. Openings with and without a book reply are never
pooled: Maia3 chooses only in the second kind, and the first shows whether scheduled
replies start to repeat. The book decides which kind an opening is, so drills from before
assignments were saved count too.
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
from app.drill_variations import START_POSITION_FEN, as_utc, position_key  # noqa: E402
from app.fen import active_color  # noqa: E402
from app.models import DrillAssignment, GameSession, SessionMove  # noqa: E402
from app.opening_densify import RoutingView, routing_view  # noqa: E402
from app.opening_graph import get_opening_graph  # noqa: E402
from app.ply_coordinates import ply_after  # noqa: E402
from app.session_contracts import DRILL_SESSION_MODE, VISIBLE_DRILL_STATE  # noqa: E402

# When Railway created each deployment (UTC). Leaving a drill began to save its whole line, and a retry
# became recognizable, with ccd099e; players saw variation progress from e249ae4.
LINE_CLEAR_LIVE = datetime(2026, 12, 28, 1, 58, 16, tzinfo=timezone.utc)
PROGRESS_LIVE = datetime(2026, 12, 28, 7, 11, 26, tzinfo=timezone.utc)

BEFORE = "before variation progress"
PROGRESS = "variation progress"
SCHEDULED = "scheduled replies"
PERIODS = (BEFORE, PROGRESS, SCHEDULED)

# The scheduler version from which Maia3 chose the first reply where the book has none.
MAIA_FIRST_REPLY_VERSION = 2
# New drills of one opening needed before the two periods are worth comparing.
ENOUGH_NEW_DRILLS = 20

WINDOW = 10
RECENT = 3

# Who chose a reply, as the browser saved it with the move.
GHOST = "Ghost target"
STEERED = "scheduled or steered"
MAIA = "Maia3"
LOCAL = "browser engine"
UNKNOWN = "not recorded"
SOURCES = (GHOST, STEERED, MAIA, LOCAL, UNKNOWN)
SOURCE_NAMES = {"ghost_path": STEERED, "backend_engine": MAIA, "local_fallback": LOCAL}

# Why a drill is left out of the variety measures, in the order it is decided.
RETRY = "retry"
EXPLICIT = "picked by the player"
FOCUSED = "focused practice"
UNREACHED = "never reached the target"
NOTHING = "no reply to choose"
SINGLE = "one reply to choose"
UNFACED = "no book reply played"
EXCLUSIONS = (RETRY, EXPLICIT, FOCUSED, UNREACHED, NOTHING, SINGLE, UNFACED)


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


@dataclass(frozen=True)
class FirstReply:
    """One drill that is not a retry, and the first reply after its chosen opening."""

    group: tuple[int, str, str]  # player, colour, opening
    in_book: bool  # The book has a reply below the opening.
    after: bool  # Started once Maia3 chose the first reply where it has none.
    # The position after the reply. None when the drill ended before one.
    reply: str | None
    source: str | None
    # Different Ghost targets first served after that reply.
    later_targets: int
    reached: bool
    # None for a drill that started before clears were saved.
    cleared: bool | None


def _assignment_rows(db: Session) -> list:
    if not inspect(db.connection()).has_table(DrillAssignment.__tablename__):
        return []
    return db.execute(
        select(
            DrillAssignment.session_id, DrillAssignment.anchor_fen, DrillAssignment.kind,
            DrillAssignment.draw, DrillAssignment.created_at,
            DrillAssignment.scheduler_version, DrillAssignment.focus_fen,
        )
    ).all()


def _drills_since(since: datetime) -> list:
    return [
        GameSession.session_mode == DRILL_SESSION_MODE,
        GameSession.drill_state != VISIBLE_DRILL_STATE,
        GameSession.drill_opening_key.is_not(None),
        GameSession.started_at >= since,
    ]


def _drill_rows(db: Session, since: datetime) -> list:
    return db.execute(
        select(
            GameSession.id, GameSession.user_id, GameSession.player_color,
            GameSession.started_at, GameSession.drill_opening_key,
            GameSession.drill_root_reached_ply, GameSession.drill_cleared_at,
            GameSession.drill_terminal_reason, GameSession.drill_replay_line,
        ).where(*_drills_since(since))
    ).all()


def load_drills(
    db: Session, routing: RoutingView, *, since: datetime, scheduler_live: datetime | None
) -> list[Drill]:
    """Every drill since ``since``, oldest first within each group."""
    assigned = _assignment_rows(db)
    assignments = {row.session_id: row for row in assigned}
    if scheduler_live is None and assigned:
        scheduler_live = min(as_utc(row.created_at) for row in assigned)

    by_player: defaultdict[tuple[int, str], list] = defaultdict(list)
    for row in _drill_rows(db, since):
        by_player[row.user_id, row.player_color].append(row)

    drills: list[Drill] = []
    for (user_id, color), rows in sorted(by_player.items()):
        rows.sort(key=lambda row: (as_utc(row.started_at), row.id))
        anchors = {
            row.id: (
                assignments[row.id].anchor_fen if row.id in assignments
                else row.drill_opening_key
            )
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
            choices = len(build_reply_pool(routing, anchor, color, known).candidates)
            drills.append(Drill(
                group=(user_id, color, anchor),
                period=_period(as_utc(row.started_at), scheduler_live),
                excluded=_exclusion(row, assignments.get(row.id), choices, faced),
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


def _is_retry(row, kind: str | None) -> bool:
    return kind == "retry" or row.drill_replay_line is not None


def _exclusion(row, assignment, choices: int, faced: Sequence[str]) -> str | None:
    """``assignment`` is None for a drill the server did not schedule."""
    kind = assignment.kind if assignment is not None else None
    if _is_retry(row, kind):
        return RETRY
    if kind == "explicit":
        return EXPLICIT
    if assignment is not None and assignment.focus_fen is not None:
        return FOCUSED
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


def load_first_replies(
    db: Session, routing: RoutingView, *, since: datetime
) -> list[FirstReply]:
    """Every drill since ``since`` that is not a retry, oldest first within each group."""
    assigned = _assignment_rows(db)
    assignments = {row.session_id: row for row in assigned}
    live = min(
        (
            as_utc(row.created_at) for row in assigned
            if row.scheduler_version >= MAIA_FIRST_REPLY_VERSION
        ),
        default=None,
    )
    lines: defaultdict[uuid.UUID, dict[int, tuple[str, str | None, int | None]]] = (
        defaultdict(dict)
    )
    for move in db.execute(
        select(
            SessionMove.session_id, SessionMove.move_number, SessionMove.color,
            SessionMove.fen_after, SessionMove.decision_source,
            SessionMove.target_blunder_id,
        )
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .where(*_drills_since(since), GameSession.drill_root_reached_ply.is_not(None))
    ):
        lines[move.session_id][ply_after(move.move_number, move.color)] = (
            move.fen_after, move.decision_source, move.target_blunder_id
        )

    in_book: dict[tuple[str, str], bool] = {}
    replies: list[FirstReply] = []
    for row in sorted(_drill_rows(db, since), key=lambda row: (as_utc(row.started_at), row.id)):
        assignment = assignments.get(row.id)
        if _is_retry(row, assignment.kind if assignment is not None else None):
            continue
        color = row.player_color
        anchor = assignment.anchor_fen if assignment is not None else row.drill_opening_key
        if (anchor, color) not in in_book:
            in_book[anchor, color] = bool(build_reply_pool(routing, anchor, color).candidates)
        line = lines.get(row.id, {})
        reply_ply = _first_reply_ply(row, anchor, line)
        reply = source = target = None
        later: set[int] = set()
        if reply_ply in line:
            fen, saved_source, target = line[reply_ply]
            reply = position_key(fen)
            source = (
                GHOST if target is not None
                else SOURCE_NAMES.get(saved_source or "", UNKNOWN)
            )
            later = {
                move[2] for ply, move in line.items() if ply > reply_ply and move[2] is not None
            }
        started = as_utc(row.started_at)
        replies.append(FirstReply(
            group=(row.user_id, color, anchor),
            in_book=in_book[anchor, color],
            after=live is not None and started >= live,
            reply=reply,
            source=source,
            later_targets=len(later - {target}),
            reached=row.drill_root_reached_ply is not None,
            cleared=row.drill_cleared_at is not None if started >= LINE_CLEAR_LIVE else None,
        ))
    return replies


def _first_reply_ply(row, anchor: str, line: dict[int, tuple]) -> int | None:
    """The ply of the opponent's first move after the chosen opening.

    A scheduled drill passes the opening on the way to its own target.
    """
    opening_ply = row.drill_root_reached_ply
    if opening_ply is None:
        return None
    if row.drill_opening_key != anchor:
        opening_ply = 0 if anchor == START_POSITION_FEN else next(
            (
                ply for ply in sorted(line)
                if ply < opening_ply and position_key(line[ply][0]) == anchor
            ),
            None,
        )
        if opening_ply is None:
            return None
    return opening_ply + (1 if active_color(anchor) != row.player_color else 2)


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


def _reply_figures(replies: list[FirstReply]) -> list[str]:
    """One column of the first-reply table, in the order of ``REPLY_FIGURES``."""
    faced = [drill for drill in replies if drill.reply is not None]
    groups: defaultdict[tuple[int, str, str], list[str]] = defaultdict(list)
    for drill in faced:
        groups[drill.group].append(drill.reply or "")
    windows = [
        len(set(group[start : start + WINDOW]))
        for group in groups.values()
        for start in range(len(group) - WINDOW + 1)
    ]
    pairs = [pair for group in groups.values() for pair in zip(group, group[1:])]
    sources = Counter(drill.source for drill in faced)
    graded = [drill.cleared for drill in replies if drill.cleared is not None]
    later = sum(drill.later_targets for drill in faced)
    return [
        str(len(replies)),
        str(len(faced)),
        f"{_number(mean(windows) if windows else None)} ({len(windows)} windows)",
        _share(sum(a == b for a, b in pairs), len(pairs)),
        *(_share(sources[name], len(faced)) for name in SOURCES),
        f"{later / len(faced):.2f}" if faced else "-",
        _share(sum(drill.reached for drill in replies), len(replies)),
        _share(sum(graded), len(graded)),
    ]


REPLY_FIGURES = (
    "drills", "with a first reply", f"different replies per {WINDOW}",
    "same reply as last drill", *(f"chosen by: {name}" for name in SOURCES),
    "later Ghost targets per drill", "reached the target", "cleared",
)


def render_first_replies(replies: list[FirstReply]) -> str:
    lines = [
        "First opponent reply after the chosen opening, whoever chose it. No retries.",
        "Before and after Maia3 began to choose it where the book has no reply.",
        f"Clears were first saved on {LINE_CLEAR_LIVE:%Y-%m-%d}, so the clear rate"
        " before covers few drills.",
        "Fewer Ghost targets after, on the first reply and later, are the lost reviews.",
    ]
    for in_book, title in (
        (False, "Openings with no book reply: Maia3 chooses"),
        (True, "Openings with book replies: scheduled as before"),
    ):
        mine = [drill for drill in replies if drill.in_book == in_book]
        new = Counter(drill.group for drill in mine if drill.after)
        both = {drill.group for drill in mine if not drill.after} & set(new)
        lines += [
            "", title,
            f"  most new drills of one opening drilled before too: "
            f"{max((new[group] for group in both), default=0)}"
            f" (compare from {ENOUGH_NEW_DRILLS})",
        ]
        for label, subset in (
            ("all openings", mine),
            (f"drilled in both periods ({len(both)})",
             [drill for drill in mine if drill.group in both]),
        ):
            if not subset:
                lines.append(f"  {label}: no drills")
                continue
            before, after = (
                _reply_figures([drill for drill in subset if drill.after == period])
                for period in (False, True)
            )
            lines.append(f"  {label:<34}{'before':<20}after")
            lines += [
                f"    {name:<32}{old:<20}{current}"
                for name, old, current in zip(REPLY_FIGURES, before, after, strict=True)
            ]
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
            routing = routing_view(get_opening_graph())
            drills = load_drills(
                db, routing, since=args.since, scheduler_live=args.scheduler_live
            )
            replies = load_first_replies(db, routing, since=args.since)
    except SQLAlchemyError as error:
        # The message can contain connection details or row values.
        print(f"No report: database error ({type(error).__name__}).", file=sys.stderr)
        return 1
    print(render(drills))
    print()
    print(render_first_replies(replies))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
