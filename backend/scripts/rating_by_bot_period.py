"""How players scored against each bot level before and after the bots changed.

Read-only. Prints aggregate counts only, no names or IDs, and hides any cell with
fewer than MIN_PLAYERS players. The rating formula treats the bot's label as its true
strength, so "scored minus predicted" shows where the label is off for that player's
app rating. Players choose their level and improve over time: association, not cause.

Imported Lichess games are steps in the rating and are never counted. An import
recalculates the rating after every later game, so "predicted" changes for games that
were already played, and an earlier report cannot be reproduced for those players.

    set -a; . ~/.ghostreplay-scorecard.env; set +a
    railway run --service Postgres -- \
      sh -c 'DATABASE_URL="$DATABASE_PUBLIC_URL" exec python scripts/rating_by_bot_period.py'

With --account it reports only the account named in GHOSTREPLAY_RATING_ACCOUNT, and hides
nothing. That output is one person's record: run it only for that person, on their own
machine, and do not commit it.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import case, func, select, text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.models import GameSession, ImportedGame, RatingHistory, SessionMove  # noqa: E402
from app.rating import (  # noqa: E402
    DEFAULT_RATING,
    RESULT_SCORES,
    compute_new_rating,
    expected_score,
)
from app.session_contracts import PLAYED_SESSION_SOURCE  # noqa: E402
from app.srs_math import as_utc  # noqa: E402
from scripts.cohort_scorecard import (  # noqa: E402
    EXCLUDE_ENV,
    ScorecardError,
    _excluded_ids,
)

ACCOUNT_ENV = "GHOSTREPLAY_RATING_ACCOUNT"
MIN_PLAYERS = 5
RESAMPLES = 4000
SEED = 20261227

# Railway deployment times (UTC). Each window runs from the creation of the first
# deployment carrying the change to a time by which it was serving. A game that
# overlaps a window may have met both bots, so it is left out and counted.
LOCAL_ENGINE = (  # 1ff928ae to 69ffa93e, temperature 1
    datetime(2026, 11, 18, 12, 18, 4, tzinfo=timezone.utc),
    datetime(2026, 11, 18, 12, 40, tzinfo=timezone.utc),
)
CURVE = (  # 260ee80b, engine ready 01:00:00
    datetime(2026, 11, 24, 0, 56, 20, tzinfo=timezone.utc),
    datetime(2026, 11, 24, 1, 1, tzinfo=timezone.utc),
)

REMOTE = "remote Maia"
FALLBACK = "browser Stockfish"
FLAT = "local Maia, T=1"
CURRENT = "local Maia, curve"
UNKNOWN = "source not recorded"
PERIODS = (REMOTE, FALLBACK, FLAT, CURRENT, UNKNOWN)
SPANS = "spans a deployment"
IMPORTED = "imported"  # not played against a bot, so not one of PERIODS

# Elo by which top-move play beat the current bot in full games
# (docs/analysis/bot-strength-full-games-2026-12-27.md; 1800 from the pilot).
MEASURED_GAP = {600: 170, 1100: 237, 1300: 268, 1500: 246, 1800: 268, 2000: 273, 2600: 97}


@dataclass(frozen=True)
class Game:
    user_id: int
    level: int
    period: str
    converted: bool
    result: str
    before: int
    after: int
    played: int  # rated games before this one
    started_at: datetime
    fallback: bool
    ghost_moves: int
    opponent_moves: int

    @property
    def score(self) -> float:
        return RESULT_SCORES[self.result]

    @property
    def surprise(self) -> float:
        return self.score - expected_score(self.before, self.level)


def period_of(
    started: datetime, ended: datetime, *, fallback: int, unknown: int, moves: int
) -> str:
    """Which opponent the game was played against."""
    if fallback:
        return FALLBACK
    for opened, closed in (LOCAL_ENGINE, CURVE):
        if started < closed and ended >= opened:
            return SPANS
    if unknown or not moves:
        return UNKNOWN
    if started >= CURVE[1]:
        return CURRENT
    return FLAT if started >= LOCAL_ENGINE[1] else REMOTE


def load_games(
    db: Session, names: set[str], *, only: bool = False
) -> tuple[list[Game], Counter[str]]:
    """Rated games of everyone except the named accounts, or of only those accounts.

    Each player's games are in the order they were rated, with imports (IMPORTED) between.
    """
    named = _excluded_ids(db, names)

    def wanted(column):
        return column.in_(named) if only else column.not_in(named)

    source = SessionMove.decision_source
    moves: dict[uuid.UUID, tuple[int, int, int, int]] = {
        row[0]: tuple(int(value or 0) for value in row[1:])
        for row in db.execute(
            select(
                SessionMove.session_id,
                func.count(),
                func.sum(case((source == "local_fallback", 1), else_=0)),
                func.sum(case((source == "ghost_path", 1), else_=0)),
                func.sum(case((source.is_(None), 1), else_=0)),
            )
            .join(GameSession, GameSession.id == SessionMove.session_id)
            .join(RatingHistory, RatingHistory.game_session_id == GameSession.id)
            .where(
                SessionMove.color != GameSession.player_color,
                GameSession.source == PLAYED_SESSION_SOURCE,
                wanted(GameSession.user_id),
            )
            .group_by(SessionMove.session_id)
        )
    }
    games: list[Game] = []
    notes: Counter[str] = Counter()
    heads: dict[int, tuple[int, int]] = {}
    for row in db.execute(
        select(
            RatingHistory.user_id, RatingHistory.rating, RatingHistory.games_played,
            GameSession.id, GameSession.engine_elo, GameSession.result,
            GameSession.session_mode, GameSession.started_at, GameSession.ended_at,
            RatingHistory.recorded_at,
            ImportedGame.session_id.label("import_id"), ImportedGame.opponent_rating,
        )
        .join(GameSession, GameSession.id == RatingHistory.game_session_id)
        .outerjoin(ImportedGame, ImportedGame.session_id == GameSession.id)
        .where(wanted(RatingHistory.user_id))
        .order_by(
            RatingHistory.user_id, RatingHistory.games_played,
            RatingHistory.recorded_at, RatingHistory.id,
        )
    ):
        before, played = heads.get(row.user_id, (DEFAULT_RATING, 0))
        heads[row.user_id] = (row.rating, row.games_played)
        if row.result not in RESULT_SCORES:
            notes["rated row without a rated result"] += 1
            continue
        started = as_utc(row.started_at)
        if row.import_id is not None:
            games.append(Game(
                user_id=row.user_id, level=row.opponent_rating, period=IMPORTED,
                converted=False, result=row.result, before=before, after=row.rating,
                played=played, started_at=started, fallback=False, ghost_moves=0,
                opponent_moves=0,
            ))
            continue
        if compute_new_rating(before, row.engine_elo, row.result, played)[0] != row.rating:
            notes["stored rating differs from today's formula"] += 1
        total, fallback, ghost, unknown = moves.get(row.id, (0, 0, 0, 0))
        games.append(Game(
            user_id=row.user_id, level=row.engine_elo,
            period=period_of(
                started, as_utc(row.ended_at or row.recorded_at),
                fallback=fallback, unknown=unknown, moves=total,
            ),
            converted=row.session_mode == "drill", result=row.result,
            before=before, after=row.rating, played=played, started_at=started,
            fallback=bool(fallback), ghost_moves=ghost, opponent_moves=total,
        ))
    return games, notes


def players(games: Iterable[Game]) -> int:
    return len({game.user_id for game in games})


def interval(games: list[Game]) -> tuple[float, float]:
    """95% interval of the mean surprise, resampling players, or games if there is one player."""
    alone = players(games) == 1
    totals: dict[int, list[float]] = defaultdict(lambda: [0.0, 0])
    for number, game in enumerate(games):
        unit = totals[number if alone else game.user_id]
        unit[0] += game.surprise
        unit[1] += 1
    people = list(totals.values())
    rng = random.Random(SEED)
    means = []
    for _ in range(RESAMPLES):
        drawn = rng.choices(people, k=len(people))
        means.append(sum(p[0] for p in drawn) / sum(p[1] for p in drawn))
    means.sort()
    return means[int(0.025 * RESAMPLES)], means[int(0.975 * RESAMPLES) - 1]


HEADER = (
    f"  {'':<22}{'games':>6}{'players':>9}{'busiest':>9}{'scored':>8}{'predicted':>11}"
    f"{'difference (95%)':>24}{'Elo/game':>10}{'resigned':>10}{'ghost':>7}"
)


def line(label: str, games: list[Game], least: int = MIN_PLAYERS) -> str:
    people = players(games)
    if not games or people < least:
        return f"  {label:<22}too few players" if games else f"  {label:<22}none"
    count = len(games)
    scored = sum(game.score for game in games) / count
    surprise = sum(game.surprise for game in games) / count
    low, high = interval(games)
    busiest = max(Counter(game.user_id for game in games).values()) / count
    resigned = sum(game.result == "resign" for game in games) / count
    ghost = sum(g.ghost_moves for g in games) / max(1, sum(g.opponent_moves for g in games))
    change = sum(game.after - game.before for game in games) / count
    spread = f"{100 * surprise:+.1f} [{100 * low:+.1f}, {100 * high:+.1f}]"
    return (
        f"  {label:<22}{count:>6}{people:>9}{busiest:>9.0%}{scored:>8.1%}"
        f"{scored - surprise:>11.1%}{spread:>24}{change:>+10.1f}{resigned:>10.0%}{ghost:>7.0%}"
    )


def gap_at(level: int) -> float:
    """Measured gap, on a straight line between the levels that were played."""
    known = sorted(MEASURED_GAP)
    if level <= known[0]:
        return MEASURED_GAP[known[0]]
    for low, high in zip(known, known[1:]):
        if level <= high:
            share = (level - low) / (high - low)
            return MEASURED_GAP[low] + share * (MEASURED_GAP[high] - MEASURED_GAP[low])
    return MEASURED_GAP[known[-1]]


def what_if(games: list[Game]) -> list[int]:
    """Per player: final rating as scored, minus final rating had the current bots been
    credited at label minus measured gap. Starts at the first game on the curve.

    ``games`` must include the imports: they move the rating in both versions."""
    chains: dict[int, list[Game]] = defaultdict(list)
    for game in games:
        if game.period == CURRENT or chains.get(game.user_id):
            chains[game.user_id].append(game)
    extra = []
    for chain in chains.values():
        if not chain:
            continue
        label = adjusted = chain[0].before
        for game in chain:
            weaker = round(game.level - gap_at(game.level)) if game.period == CURRENT else game.level
            label = compute_new_rating(label, game.level, game.result, game.played)[0]
            adjusted = compute_new_rating(adjusted, weaker, game.result, game.played)[0]
        extra.append(label - adjusted)
    return extra


def played_here(chain: list[Game]) -> list[Game]:
    return [game for game in chain if game.period != IMPORTED]


def render(chain: list[Game], notes: Counter[str], excluded: int) -> str:
    games = played_here(chain)
    importers = {g.user_id for g in chain if g.period == IMPORTED} & {g.user_id for g in games}
    if not importers:
        with_imports = "none"
    elif len(importers) < MIN_PLAYERS:
        with_imports = f"fewer than {MIN_PLAYERS}"
    else:
        with_imports = str(len(importers))
    out = [
        "Scores against each bot, by period",
        f"Rated games: {len(games)}, players: {players(games)}, accounts left out by name: {excluded}",
        "'Difference' is scored minus predicted from the bot's label, in points per 100 games.",
        f"Rows with fewer than {MIN_PLAYERS} players are hidden.",
        f"Players with imported games in their rating (never counted as games): {with_imports}",
        "",
        f"Left out, {SPANS}: {sum(g.period == SPANS for g in games)}",
        *(f"Check, {name}: {count}" for name, count in sorted(notes.items())),
    ]
    normal = [game for game in games if not game.converted]
    out += ["", "Normal games, all levels", HEADER]
    out += [line(period, [g for g in normal if g.period == period]) for period in PERIODS]
    out += ["", "Converted drills, all levels", HEADER]
    drills = [game for game in games if game.converted]
    out += [line(period, [g for g in drills if g.period == period]) for period in PERIODS]
    for period in PERIODS:
        chosen = [game for game in normal if game.period == period]
        if players(chosen) < MIN_PLAYERS:
            continue
        out += ["", f"Normal games, {period}, by level", HEADER]
        out += [
            line(str(level), [g for g in chosen if g.level == level])
            for level in sorted({g.level for g in chosen})
        ]

    months: dict[str, list[Game]] = defaultdict(list)
    for game in games:
        months[game.started_at.strftime("%Y-%m")].append(game)
    out += ["", "Share of rated games with any browser Stockfish move, by month (UTC)"]
    for month, chosen in sorted(months.items()):
        share = (
            f"{sum(g.fallback for g in chosen)} of {len(chosen)}"
            if players(chosen) >= MIN_PLAYERS else "too few players"
        )
        out.append(f"  {month}  {share}")

    extra = what_if(chain)
    out += ["", "What if the current bots were credited at label minus the measured gap?"]
    if len(extra) < MIN_PLAYERS:
        out.append("  too few players")
    else:
        out.append(
            f"  {len(extra)} players: current Elo rating is higher than that by "
            f"{median(extra):.0f} in the median (mean {sum(extra) / len(extra):.0f})."
        )
    return "\n".join(out)


def render_account(chain: list[Game], notes: Counter[str]) -> str:
    """One account, nothing hidden. ``chain`` is in the order it was rated."""
    games = played_here(chain)
    out = [
        "One account: scores against each bot, by period",
        f"Rated games: {len(games)}. Left out, {SPANS}: {sum(g.period == SPANS for g in games)}",
        f"Imported games in the rating (never counted as games): {len(chain) - len(games)}",
        *(f"Check, {name}: {count}" for name, count in sorted(notes.items())),
    ]
    for title, converted in (("Normal games", False), ("Converted drills", True)):
        kind = [game for game in games if game.converted == converted]
        out += ["", f"{title}, all levels", HEADER]
        out += [line(period, [g for g in kind if g.period == period], 1) for period in PERIODS]
    out += ["", "All rated games by period: dates (UTC), rating before the first and after the last,"
            " mean rating, mean bot level"]
    for period in PERIODS:
        chosen = [game for game in games if game.period == period]
        if chosen:
            out.append(
                f"  {period:<22}{chosen[0].started_at:%Y-%m-%d} to {chosen[-1].started_at:%Y-%m-%d}"
                f"  {chosen[0].before} to {chosen[-1].after}"
                f"  {sum(g.before for g in chosen) / len(chosen):.0f}"
                f"  {sum(g.level for g in chosen) / len(chosen):.0f}"
            )
    for period in PERIODS:
        chosen = [game for game in games if game.period == period and not game.converted]
        if chosen:
            out += ["", f"Normal games, {period}, by level", HEADER]
            out += [
                line(str(level), [g for g in chosen if g.level == level], 1)
                for level in sorted({g.level for g in chosen})
            ]
    months: dict[str, list[Game]] = defaultdict(list)
    for game in games:
        months[game.started_at.strftime("%Y-%m")].append(game)
    out += ["", "By month (UTC): games, with a browser Stockfish move, rating after the last one"]
    for month, chosen in sorted(months.items()):
        out.append(
            f"  {month}{len(chosen):>6}{sum(g.fallback for g in chosen):>6}{chosen[-1].after:>7}"
        )
    for extra in what_if(chain):
        out += ["", "What if the current bots were credited at label minus the measured gap?",
                f"  The Elo rating now is {extra:+d} compared with that."]
    return "\n".join(out)


def _run(account: bool = False) -> str:
    env = ACCOUNT_ENV if account else EXCLUDE_ENV
    names = {name.strip() for name in os.getenv(env, "").split(",") if name.strip()}
    if account and len(names) != 1:
        raise ScorecardError(f"{ACCOUNT_ENV} must name exactly one account.")
    if not names:
        raise ScorecardError(f"{EXCLUDE_ENV} is not set, so founder and test accounts would count.")

    from app.db import SessionLocal

    with SessionLocal() as db:
        if db.get_bind().dialect.name == "postgresql":
            db.connection(execution_options={
                "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
            })
            db.execute(text("SET LOCAL statement_timeout = '60s'"))
        games, notes = load_games(db, names, only=account)
    return render_account(games, notes) if account else render(games, notes, len(names))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scores against each bot level, by bot period")
    parser.add_argument(
        "--account", action="store_true", help=f"report only the account named in {ACCOUNT_ENV}"
    )
    args = parser.parse_args(argv)
    try:
        print(_run(args.account))
        return 0
    except ScorecardError as error:
        reason = str(error)
    except SQLAlchemyError as error:
        # The message can contain connection details or row values.
        reason = f"database error ({type(error).__name__})."
    print(f"No report: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
