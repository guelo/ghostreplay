"""Weekly cohort scorecard: who tried Chess Ghosts, who reviewed a mistake, who came back.

Read-only. Prints plain text with aggregate counts only, no names or IDs.
Definitions and the production command are in COHORT_SCORECARD.md.
"""
from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, inspect, select, text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.models import (  # noqa: E402
    Blunder,
    BlunderReview,
    GameSession,
    ImportedGame,
    SessionMove,
    User,
)
from app.opportunity_retention import RetentionInvariantError, database_clock  # noqa: E402
from app.session_contracts import PLAYED_SESSION_SOURCE  # noqa: E402
from app.srs_math import as_utc  # noqa: E402
from app.srs_opportunity import load_opportunity_counters  # noqa: E402

EXCLUDE_ENV = "GHOSTREPLAY_SCORECARD_EXCLUDE"
DEFAULT_TIMEZONE = "America/Los_Angeles"
WINDOWS = ((1, 3), (7, 14))
# An unended game with activity this recent may still be in progress.
ACTIVE_FOR = timedelta(hours=1)

# What a person did in a period. Drill-only practice is never mixed with playing games.
GAME_REVIEW = "reviewed in a game"
DRILL_REVIEW = "played, reviewed only in a drill"
PLAYED = "played, no review"
DRILLED_REVIEW = "drills only, reviewed"
DRILLED = "drills only, no review"
KINDS = (GAME_REVIEW, DRILL_REVIEW, PLAYED, DRILLED_REVIEW, DRILLED)

OUTCOMES = ("finished", "abandoned", "left open", "still active")


class ScorecardError(RuntimeError):
    """The scorecard would be wrong or misleading, so none is printed."""


@dataclass(frozen=True)
class Play:
    """One game or drill started here. An imported game is not one."""

    id: uuid.UUID
    user_id: int
    started_at: datetime
    drill: bool
    outcome: str  # one of OUTCOMES


@dataclass(frozen=True)
class Review:
    """A review that counts as activation."""

    at: datetime
    play: Play  # the session it happened in
    blunder_id: int
    imported: bool  # the target came from an import


@dataclass(frozen=True)
class Target:
    imported: bool
    stuck: bool
    reviewed: bool  # has at least one Review


@dataclass
class Person:
    # Oldest first. Empty for somebody who has only imported.
    plays: list[Play]
    first_import: datetime | None = None
    source: str | None = None
    targets: list[Target] = field(default_factory=list)
    # Oldest first.
    reviews: list[Review] = field(default_factory=list)
    # Highest move number saved for the first game or drill, None if none was saved.
    first_play_moves: int | None = None

    @property
    def entered_by_import(self) -> bool:
        return self.first_import is not None and (
            not self.plays or self.first_import < self.plays[0].started_at
        )

    @property
    def entered_at(self) -> datetime:
        return self.first_import if self.entered_by_import else self.plays[0].started_at


@dataclass
class Scorecard:
    as_of: datetime
    timezone: ZoneInfo
    people: list[Person]
    never_played: int
    excluded: int
    unproven_reviews: int
    has_sources: bool

    def day(self, moment: datetime) -> date:
        return moment.astimezone(self.timezone).date()

    def entry_day(self, person: Person) -> date:
        return self.day(person.entered_at)

    def activity(self, person: Person, first: date, last: date) -> str | None:
        """What the person did between two days, or None if they did not come back."""
        plays = [p for p in person.plays if first <= self.day(p.started_at) <= last]
        if not plays:
            return None
        reviewed_ids = {review.play.id for review in person.reviews}
        reviewed = [play for play in plays if play.id in reviewed_ids]
        if all(play.drill for play in plays):
            return DRILLED_REVIEW if reviewed else DRILLED
        if any(not play.drill for play in reviewed):
            return GAME_REVIEW
        return DRILL_REVIEW if reviewed else PLAYED

    def window(self, people: Iterable[Person], low: int, high: int) -> Counter[str | None]:
        """Activity of everyone whose window is over, plus the key ``open`` for the rest."""
        result: Counter[str | None] = Counter()
        for person in people:
            entry = self.entry_day(person)
            last = entry + timedelta(days=high)
            if self.day(self.as_of) <= last:
                result["open"] += 1
            else:
                result[self.activity(person, entry + timedelta(days=low), last)] += 1
        return result

    def after_review(self) -> Counter[str | None]:
        """The same for any later day after a person's first review, up to today."""
        today = self.day(self.as_of)
        result: Counter[str | None] = Counter()
        for person in self.people:
            if person.reviews:
                reviewed_on = self.day(person.reviews[0].at)
                if today <= reviewed_on:
                    result["open"] += 1
                else:
                    result[self.activity(person, reviewed_on + timedelta(days=1), today)] += 1
        return result


def _outcome(
    status: str, result: str | None, drill_state: str | None, idle: timedelta
) -> str:
    # A failed drill reached its outcome, even when leaving it wrote 'drill_abandon'.
    if drill_state == "failed":
        return "finished"
    if status != "ended":
        return "still active" if idle < ACTIVE_FOR else "left open"
    return "abandoned" if result in ("abandon", "drill_abandon") else "finished"


def _excluded_ids(db: Session, usernames: set[str]) -> set[int]:
    found = dict(
        db.execute(select(User.username, User.id).where(User.username.in_(usernames))).all()
    )
    if len(found) != len(usernames):
        raise ScorecardError(
            f"{len(usernames) - len(found)} username(s) in {EXCLUDE_ENV} do not exist."
        )
    return set(found.values())


def build_scorecard(db: Session, *, exclude: set[str], timezone: ZoneInfo) -> Scorecard:
    as_of = as_utc(db.execute(select(database_clock(db))).scalar_one())
    excluded = _excluded_ids(db, exclude)

    plays = {
        row.id: Play(
            id=row.id,
            user_id=row.user_id,
            started_at=as_utc(row.started_at),
            # A converted drill went on as a normal game.
            drill=row.session_mode == "drill" and row.drill_state != "converted",
            outcome=_outcome(
                row.status, row.result, row.drill_state,
                # Sessions older than the activity column only have a start time.
                as_of - as_utc(row.last_activity_at or row.started_at),
            ),
        )
        for row in db.execute(
            select(
                GameSession.id, GameSession.user_id, GameSession.started_at,
                GameSession.session_mode, GameSession.drill_state,
                GameSession.status, GameSession.result, GameSession.last_activity_at,
            ).where(
                GameSession.source == PLAYED_SESSION_SOURCE,
                GameSession.user_id.not_in(excluded),
            )
        )
    }
    by_user: dict[int, list[Play]] = defaultdict(list)
    for play in sorted(plays.values(), key=lambda p: (p.started_at, p.id)):
        by_user[play.user_id].append(play)
    people = {user_id: Person(user_plays) for user_id, user_plays in by_user.items()}

    # An imported session is dated when the game was played, so only imported_at says
    # when the person was here.
    imports: dict[uuid.UUID, datetime] = {}
    for session_id, user_id, imported_at in db.execute(
        select(ImportedGame.session_id, ImportedGame.user_id, ImportedGame.imported_at)
        .where(ImportedGame.user_id.not_in(excluded))
        .order_by(ImportedGame.imported_at, ImportedGame.session_id)
    ):
        imports[session_id] = as_utc(imported_at)
        person = people.setdefault(user_id, Person([]))
        person.first_import = person.first_import or imports[session_id]

    first_plays = {person.plays[0].id: person for person in people.values() if person.plays}
    for session_id, last_move in db.execute(
        select(SessionMove.session_id, func.max(SessionMove.move_number))
        .where(SessionMove.session_id.in_(list(first_plays)))
        .group_by(SessionMove.session_id)
    ):
        first_plays[session_id].first_play_moves = last_move

    # The column arrives with g-first-touch-source; a database without it still reports totals.
    has_sources = any(
        column["name"] == "first_touch_source"
        for column in inspect(db.connection()).get_columns("users")
    )
    if has_sources:
        for user_id, source in db.execute(text("SELECT id, first_touch_source FROM users")):
            if user_id in people:
                people[user_id].source = source

    unproven = 0
    for row in db.execute(
        select(
            Blunder.id, Blunder.user_id, Blunder.source_session_id,
            BlunderReview.session_id, BlunderReview.reviewed_at,
        )
        .join(Blunder, Blunder.id == BlunderReview.blunder_id)
        .where(Blunder.user_id.not_in(excluded))
        .order_by(BlunderReview.reviewed_at, BlunderReview.id)
    ):
        source, reviewing = plays.get(row.source_session_id), plays.get(row.session_id)
        imported_at = imports.get(row.source_session_id)
        reviewed_at = as_utc(row.reviewed_at)
        if reviewing is None or (source is None and imported_at is None):
            unproven += 1
            continue
        # An imported target exists from the import on, possibly in the middle of a game.
        later = (
            reviewing.started_at > source.started_at if imported_at is None
            else reviewed_at > imported_at
        )
        if later and reviewing.user_id == row.user_id:
            people[row.user_id].reviews.append(Review(
                at=reviewed_at, play=reviewing, blunder_id=row.id,
                imported=imported_at is not None,
            ))

    targets: dict[int, dict[int, tuple[int, bool]]] = defaultdict(dict)
    for blunder_id, user_id, pass_streak, source_id in db.execute(
        select(Blunder.id, Blunder.user_id, Blunder.pass_streak, Blunder.source_session_id)
    ):
        if user_id in people:
            targets[user_id][blunder_id] = (pass_streak, source_id in imports)
    for user_id, saved in targets.items():
        person = people[user_id]
        counters = load_opportunity_counters(db, list(saved), user_id=user_id, now=as_of)
        reviewed_ids = {review.blunder_id for review in person.reviews}
        person.targets = [
            Target(
                imported=imported,
                # Priority is exactly 1.0 here and the Ghost needs more than 1.0.
                stuck=streak == 0 and counters[blunder_id].opportunities_since_review == 1,
                reviewed=blunder_id in reviewed_ids,
            )
            for blunder_id, (streak, imported) in saved.items()
        ]

    accounts = set(db.scalars(select(User.id)))
    return Scorecard(
        as_of=as_of,
        timezone=timezone,
        people=list(people.values()),
        never_played=len(accounts - people.keys() - excluded),
        excluded=len(excluded),
        unproven_reviews=unproven,
        has_sources=has_sources,
    )


def _came_back(counts: Counter[str | None]) -> tuple[int, int]:
    finished = counts.total() - counts["open"]
    return finished - counts[None], finished


def _duration(seconds: float) -> str:
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h" if seconds < 172800 else f"{seconds / 86400:.1f} days"


def _spread(values: list[float], show: Callable[[float], str] = "{:g}".format) -> str:
    if not values:
        return "-"
    return f"median {show(median(values))}, range {show(min(values))} to {show(max(values))}"


def _with_drills(people: int, only_in_drills: int) -> str:
    return f"{people} ({only_in_drills} in drills)" if only_in_drills else str(people)


def _group_table(
    card: Scorecard, title: str, groups: dict[str, list[Person]]
) -> list[str]:
    width = max(16, *(len(name) + 2 for name in groups))
    lines = [
        f"{title:<{width}}{'People':>8}{'Has target':>12}{'Reviewed':>18}"
        f"{'Back day 1-3':>20}{'Back day 7-14':>20}"
    ]
    for name, people in groups.items():
        cells = []
        for low, high in WINDOWS:
            counts = card.window(people, low, high)
            back, finished = _came_back(counts)
            waiting = f" ({counts['open']} open)" if counts["open"] else ""
            cells.append(f"{back}/{finished}{waiting}")
        reviewers = [p for p in people if p.reviews]
        reviewed = _with_drills(
            len(reviewers), sum(all(r.play.drill for r in p.reviews) for p in reviewers)
        )
        lines.append(
            f"{name:<{width}}{len(people):>8}{sum(bool(p.targets) for p in people):>12}"
            f"{reviewed:>18}{cells[0]:>20}{cells[1]:>20}"
        )
    return lines


def _import_table(people: list[Person]) -> list[str]:
    """What became of the people who imported. Each is in one row, the first that fits."""
    importers = [p for p in people if p.first_import]
    reviewed, played, idle = [], 0, 0
    for person in importers:
        reviews = [review for review in person.reviews if review.imported]
        if reviews:
            reviewed.append(all(review.play.drill for review in reviews))
        elif any(play.started_at > person.first_import for play in person.plays):
            played += 1
        else:
            idle += 1
    return [
        f"{'People who imported':<46}{len(importers)}",
        f"{'  Reviewed a target from Lichess':<46}{_with_drills(len(reviewed), sum(reviewed))}",
        f"{'  Played since the import, no such review':<46}{played}",
        f"{'  No game or drill since the import':<46}{idle}",
    ]


def _target_table(people: list[Person]) -> list[str]:
    lines = [
        f"{'Targets':<16}{'Saved':>8}{'People':>9}{'Targets reviewed':>19}"
        "   Stuck at one opportunity"
    ]
    for name, kinds in (
        ("Saved here", (False,)), ("From Lichess", (True,)), ("All", (False, True))
    ):
        groups = [[t for t in p.targets if t.imported in kinds] for p in people]
        lines.append(
            f"{name:<16}{sum(map(len, groups)):>8}{sum(map(bool, groups)):>9}"
            f"{sum(t.reviewed for group in groups for t in group):>19}"
            f"   {sum(t.stuck for group in groups for t in group)} for "
            f"{sum(any(t.stuck for t in group) for group in groups)} people"
        )
    return lines


def _first_reviews(label: str, people: list[Person]) -> list[str]:
    """How much people did, and how long it took, before their first review."""
    in_drills, games, drills, waits = 0, [], [], []
    for person in people:
        if person.reviews:
            first = person.reviews[0]
            in_drills += first.play.drill
            earlier = [p for p in person.plays if p.started_at < first.play.started_at]
            games.append(sum(not p.drill for p in earlier))
            drills.append(sum(p.drill for p in earlier))
            waits.append((first.at - person.entered_at).total_seconds())
    return [
        f"  {label} ({len(waits)} people)",
        f"    First review was in a drill:    {in_drills} of {len(waits)}",
        f"    Games before the first review:  {_spread(games)}",
        f"    Drills before the first review: {_spread(drills)}",
        f"    Time from entry to it:          {_spread(waits, _duration)}",
    ]


def render(card: Scorecard) -> str:
    people = card.people
    lines = [
        "CHESS GHOSTS COHORT SCORECARD",
        f"As of {card.as_of.astimezone(card.timezone):%Y-%m-%d %H:%M}. "
        f"Days are calendar days in {card.timezone.key}.",
        "",
        f"People (accounts that started a game or drill, or imported games): {len(people)}",
        f"Accounts that did neither, not counted: {card.never_played}",
        "Founder/demo accounts left out: "
        f"{card.excluded or '0, EVERY ACCOUNT IS COUNTED'}",
    ]
    if not people:
        return "\n".join([*lines, "", "Nobody to report on."])
    total_plays = sum(len(p.plays) for p in people)
    if total_plays:
        busiest = max(len(p.plays) for p in people)
        lines.append(
            f"Busiest counted account: {busiest} of {total_plays} games and drills "
            f"({busiest / total_plays:.0%})"
        )

    weeks: dict[str, list[Person]] = defaultdict(list)
    for person in people:
        entry = card.entry_day(person)
        weeks[str(entry - timedelta(days=entry.weekday()))].append(person)
    lines += ["", *_group_table(
        card, "First week", {**dict(sorted(weeks.items())), "All": people}
    )]

    if card.has_sources:
        sources: dict[str, list[Person]] = defaultdict(list)
        for person in people:
            sources[person.source or "(unknown)"].append(person)
        lines += ["", *_group_table(card, "Source", dict(sorted(sources.items())))]
    else:
        lines += ["", "By source: not available, this database has no first-touch source yet."]

    entries = {
        "Import": [p for p in people if p.entered_by_import],
        "Game or drill": [p for p in people if not p.entered_by_import],
    }
    has_imports = any(p.first_import for p in people)
    if has_imports:
        lines += ["", *_group_table(card, "Entered by", entries), "", *_import_table(people)]

    columns = [card.window(people, low, high) for low, high in WINDOWS] + [card.after_review()]

    def row(label: str, values: Iterable[int]) -> str:
        return f"{label:<36}" + "".join(f"{value:>18}" for value in values)

    lines += [
        "",
        f"{'Coming back':<36}{'Day 1-3':>18}{'Day 7-14':>18}{'After 1st review':>18}",
        row("Period over", (_came_back(c)[1] for c in columns)),
        row("Came back", (_came_back(c)[0] for c in columns)),
        *(row(f"  {kind}", (c[kind] for c in columns)) for kind in KINDS),
        row("Period still open", (c["open"] for c in columns)),
    ]

    lines += [
        "",
        f"{'First game or drill':<20}{'People':>8}{'No moves saved':>16}{'Moves saved':>13}"
        "   Last saved move",
    ]
    for outcome in OUTCOMES:
        group = [p.first_play_moves for p in people if p.plays and p.plays[0].outcome == outcome]
        saved = [moves for moves in group if moves is not None]
        lines.append(
            f"{outcome:<20}{len(group):>8}{len(group) - len(saved):>16}{len(saved):>13}"
            f"   {_spread(saved)}"
        )

    lines += ["", *_target_table(people), "", "Friction"]
    if has_imports:
        for name, group in entries.items():
            lines += _first_reviews(f"Entered by {name.lower()}, reviewed", group)
    else:
        lines += _first_reviews("Reviewed", people)
    # Somebody who only imported has no games so far, which would pull the median down.
    waiting = [
        sum(not play.drill for play in p.plays) for p in people if p.plays and not p.reviews
    ]
    lines += [
        f"  Played, not reviewed yet ({len(waiting)} people)",
        f"    Games so far:                   {_spread(waiting)}",
        f"  Reviews without a known source game, not counted: {card.unproven_reviews}",
        "",
        "Counts do not show who was prompted or helped; use the participant records for that.",
    ]
    return "\n".join(lines)


def _run(args: argparse.Namespace) -> Scorecard:
    exclude = {name.strip() for name in os.getenv(EXCLUDE_ENV, "").split(",") if name.strip()}
    if args.include_everyone:
        exclude = set()
    elif not exclude:
        raise ScorecardError(
            f"{EXCLUDE_ENV} is not set, so founder and test accounts would be counted as "
            "players. Set it, or pass --include-everyone."
        )
    try:
        timezone = ZoneInfo(args.timezone)
    except (KeyError, ValueError, OSError):
        raise ScorecardError(f"unknown timezone {args.timezone!r}.") from None

    from app.db import SessionLocal

    with SessionLocal() as db:
        if db.get_bind().dialect.name == "postgresql":
            db.connection(execution_options={
                "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
            })
            db.execute(text("SET LOCAL statement_timeout = '60s'"))
        return build_scorecard(db, exclude=exclude, timezone=timezone)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="IANA name")
    parser.add_argument(
        "--include-everyone", action="store_true",
        help=f"count every account, founder and test ones too, ignoring {EXCLUDE_ENV}",
    )
    try:
        card = _run(parser.parse_args(argv))
    except ScorecardError as error:
        reason = str(error)
    except RetentionInvariantError:
        # The message names a target.
        reason = "the saved opportunity counts failed the app's own integrity check."
    except SQLAlchemyError as error:
        # The message can contain connection details or row values.
        reason = f"database error ({type(error).__name__})."
    else:
        print(render(card))
        return 0
    print(f"No scorecard: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
