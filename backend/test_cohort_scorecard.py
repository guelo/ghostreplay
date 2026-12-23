"""Definitions behind the weekly cohort scorecard (g-cohort-scorecard)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.models import (
    Blunder,
    BlunderOpportunityEvent,
    BlunderReview,
    GameSession,
    Position,
    SessionMove,
)
from app.opportunity_retention import RetentionInvariantError
from conftest import pg_gate
from scripts import cohort_scorecard
from scripts.cohort_scorecard import (
    DRILL_REVIEW,
    DRILLED,
    DRILLED_REVIEW,
    EXCLUDE_ENV,
    GAME_REVIEW,
    PLAYED,
    ScorecardError,
    build_scorecard,
    main,
    render,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
# Noon Pacific on a Monday; "now" is 30 days later unless a test says otherwise.
ENTRY = datetime(2026, 6, 1, 19, tzinfo=timezone.utc)


@pytest.fixture
def world(db_session, monkeypatch):
    return World(db_session, monkeypatch)


class World:
    def __init__(self, db, monkeypatch):
        self.db = db
        self.monkeypatch = monkeypatch

    def user(self, name: str, source: str | None = None) -> int:
        self.db.execute(text("INSERT INTO users (username) VALUES (:n)"), {"n": name})
        if source:
            self.add_source_column()
            self.db.execute(
                text("UPDATE users SET first_touch_source = :s WHERE username = :n"),
                {"n": name, "s": source},
            )
        return self.db.scalar(text("SELECT id FROM users WHERE username = :n"), {"n": name})

    def add_source_column(self) -> None:
        """The column belongs to g-first-touch-source, which may not be merged yet."""
        columns = inspect(self.db.connection()).get_columns("users")
        if "first_touch_source" not in {column["name"] for column in columns}:
            self.db.execute(text("ALTER TABLE users ADD COLUMN first_touch_source VARCHAR(64)"))

    def play(self, user: int, days: float = 0, *, drill: str | None = None, **values):
        session = GameSession(
            id=uuid.uuid4(), user_id=user, started_at=ENTRY + timedelta(days=days),
            engine_elo=1200, session_mode="drill" if drill else "normal", drill_state=drill,
            is_rated=not drill, **{"status": "ended", "result": "draw", **values},
        )
        self.db.add(session)
        self.db.flush()
        return session

    def target(self, user: int, source: GameSession | None, **values) -> Blunder:
        position = Position(
            user_id=user, fen_hash=uuid.uuid4().hex, fen_raw="fen", active_color="white"
        )
        self.db.add(position)
        self.db.flush()
        blunder = Blunder(
            user_id=user, position_id=position.id, bad_move_san="a3", best_move_san="e4",
            eval_loss_cp=80, source_session_id=source.id if source else None,
            created_at=source.started_at if source else ENTRY, **values,
        )
        self.db.add(blunder)
        self.db.flush()
        return blunder

    def review(self, blunder: Blunder, session: GameSession) -> None:
        self.db.add(BlunderReview(
            blunder_id=blunder.id, session_id=session.id, passed=True, move_played_san="e4",
            eval_delta_cp=0, reviewed_at=session.started_at + timedelta(minutes=5),
        ))
        self.db.flush()

    def moves(self, session: GameSession, last: int) -> None:
        for number in range(1, last + 1):
            self.db.add(SessionMove(
                session_id=session.id, move_number=number, color="white", move_san="e4",
                fen_after="fen",
            ))
        self.db.flush()

    def card(self, *, days: float = 30, exclude=()):
        self.monkeypatch.setattr(
            cohort_scorecard, "database_clock",
            lambda _db: text(f"'{(ENTRY + timedelta(days=days)).isoformat()}'"),
        )
        return build_scorecard(self.db, exclude=set(exclude), timezone=PACIFIC)


def test_only_a_review_in_a_later_session_than_the_source_activates(world):
    activated, same_session, target_only, no_source = map(world.user, "abcd")
    first = world.play(activated)
    later = world.play(activated, 0.1)
    world.review(world.target(activated, first), later)

    only = world.play(same_session, 0.01)
    world.review(world.target(same_session, only), only)

    world.target(target_only, world.play(target_only, 0.02))

    world.review(world.target(no_source, None), world.play(no_source, 0.03))

    card = world.card()
    assert [bool(p.reviews) for p in card.people] == [True, False, False, False]
    assert card.unproven_reviews == 1


def test_a_review_in_an_earlier_session_does_not_activate(world):
    user = world.user("a")
    earlier, source = world.play(user), world.play(user, 1)
    world.review(world.target(user, source), earlier)
    assert world.card().people[0].reviews == []


def test_people_are_counted_not_sessions_or_accounts(world):
    user = world.user("a")
    world.user("never-played")
    for day in (0, 1, 2, 3):
        world.play(user, day)
    card = world.card()
    assert (len(card.people), card.never_played) == (1, 1)
    assert card.window(card.people, 1, 3) == {PLAYED: 1}


def test_return_windows_use_calendar_days_and_wait_until_they_are_over(world):
    user = world.user("a")
    world.play(user)
    # 00:30 Pacific the next day: under 24 hours later, but a different day.
    world.play(user, 12.5 / 24)
    world.play(user, 5)
    card = world.card(days=10)
    assert card.window(card.people, 1, 3) == {PLAYED: 1}
    assert card.window(card.people, 7, 14) == {"open": 1}
    assert world.card(days=15).window(card.people, 7, 14) == {None: 1}


def test_what_returning_people_did_is_reported_apart(world):
    driller, player, reviewer = map(world.user, "abc")
    world.play(driller)
    world.play(driller, 2, drill="failed")
    world.play(player)
    world.play(player, 2, drill="failed")
    world.play(player, 2.1)
    source = world.play(reviewer)
    world.review(world.target(reviewer, source), world.play(reviewer, 2))
    card = world.card()
    assert card.window(card.people, 1, 3) == {DRILLED: 1, PLAYED: 1, GAME_REVIEW: 1}
    # The reviewer's own review is not a return after it.
    assert card.after_review() == {None: 1}


def test_reviews_in_drills_are_never_mixed_with_reviews_in_games(world):
    only_drills, mixed = world.user("a"), world.user("b")
    first, *later = (world.play(only_drills, day, drill="failed") for day in range(5))
    world.review(world.target(only_drills, first), later[0])
    # Reviewed in a drill, and played a game without a review in the same period.
    source = world.play(mixed)
    world.review(world.target(mixed, source), world.play(mixed, 2, drill="failed"))
    world.play(mixed, 2.1)

    card = world.card()
    assert card.window(card.people, 1, 3) == {DRILLED_REVIEW: 1, DRILL_REVIEW: 1}
    assert card.after_review() == {DRILLED: 1, None: 1}
    report = render(card)
    assert "2 (2 in drills)" in report
    assert "First review was in a drill:    2 of 2" in report


def test_first_play_outcomes_and_how_far_they_got(world):
    users = [world.user(name) for name in "abcdefg"]
    world.play(users[0], result="checkmate_loss")
    world.play(users[1], 0.01, result="abandon")
    unended = {"status": "active", "result": None}
    world.play(users[2], 0.02, **unended)
    world.moves(world.play(users[3], 0.03, **unended), last=7)
    world.play(users[4], 0.04, drill="failed", result="drill_abandon")
    # Started long ago but played minutes ago, and started minutes ago.
    now = 1
    world.play(users[5], 0.05, last_activity_at=ENTRY + timedelta(days=now, minutes=-5), **unended)
    world.play(users[6], now - 0.01, **unended)
    people = world.card(days=now).people
    assert [(p.plays[0].outcome, p.first_play_moves) for p in people] == [
        ("finished", None), ("abandoned", None), ("left open", None), ("left open", 7),
        ("finished", None), ("still active", None), ("still active", None),
    ]


def test_stuck_targets_have_exactly_one_opportunity(world):
    user = world.user("a")
    source, *later = (world.play(user, day) for day in (0, 1, 2))
    stuck, due, untouched = (world.target(user, source) for _ in range(3))
    for blunder, sessions in ((stuck, later[:1]), (due, later)):
        for session in sessions:
            world.db.add(BlunderOpportunityEvent(
                blunder_id=blunder.id, session_id=session.id, opportunity=True, reached=False,
                occurred_at=session.started_at,
            ))
    world.db.flush()
    person = world.card().people[0]
    assert (person.targets, person.stuck_targets) == (3, 1)


def test_excluded_accounts_leave_every_number(world):
    founder, player = world.user("founder"), world.user("player", "club")
    source = world.play(founder)
    world.review(world.target(founder, source), world.play(founder, 1))
    world.play(player)
    card = world.card(exclude=["founder"])
    assert len(card.people) == 1
    assert (card.excluded, card.never_played, card.people[0].reviews) == (1, 0, [])
    with pytest.raises(ScorecardError, match="1 username"):
        world.card(exclude=["founder", "typo"])


def test_sources_are_listed_with_unknown_visible(world):
    world.play(world.user("a", "club"))
    world.play(world.user("b"))
    report = render(world.card())
    assert "club" in report and "(unknown)" in report


def test_without_the_source_column_totals_are_reported_and_it_says_so(world):
    world.play(world.user("a", "club"))
    card = world.card()
    card.has_sources = False
    assert "By source: not available" in render(card)


def test_an_empty_database_renders(world):
    assert "Nobody to report on." in render(world.card())


def test_imported_games_are_refused(world, monkeypatch):
    world.play(world.user("a"))
    world.db.execute(text("CREATE TEMP TABLE imported_games (session_id TEXT)"))
    try:
        assert len(world.card().people) == 1
        world.db.execute(text("INSERT INTO imported_games VALUES ('x')"))
        with pytest.raises(ScorecardError, match="imported games"):
            world.card()
    finally:
        world.db.execute(text("DROP TABLE imported_games"))


@pytest.fixture
def cli(world, monkeypatch):
    """main() against the test database, with the founder excluded."""
    world.play(world.user("founder"))
    world.play(world.user("player"))
    world.db.commit()
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=world.db.get_bind()))
    monkeypatch.setenv(EXCLUDE_ENV, "founder")
    return monkeypatch


def test_cli_prints_the_report(cli, capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "People (accounts that started a game or drill): 1\n" in out


@pytest.mark.parametrize("value", [None, "", " , "])
def test_cli_refuses_to_run_without_an_exclusion_list(cli, capsys, value):
    cli.delenv(EXCLUDE_ENV) if value is None else cli.setenv(EXCLUDE_ENV, value)
    assert main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--include-everyone" in captured.err


def test_cli_can_include_everyone_and_the_report_says_so(cli, capsys):
    cli.delenv(EXCLUDE_ENV)
    assert main(["--include-everyone"]) == 0
    out = capsys.readouterr().out
    assert "People (accounts that started a game or drill): 2\n" in out
    assert "EVERY ACCOUNT IS COUNTED" in out


@pytest.mark.parametrize("name", ["Europe/Madird", "America", "../etc", ""])
def test_cli_explains_a_bad_timezone(cli, capsys, name):
    assert main(["--timezone", name]) == 1
    assert capsys.readouterr().err == f"No scorecard: unknown timezone {name!r}.\n"


@pytest.mark.parametrize("error", [
    RetentionInvariantError("blunder 4711 has no opportunity summary"),
    DBAPIError("SELECT 4711", {}, Exception("4711")),
])
def test_cli_errors_keep_details_private(cli, capsys, error):
    def fail(*_args, **_kwargs):
        raise error

    cli.setattr(cohort_scorecard, "build_scorecard", fail)
    assert main([]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("No scorecard: ")
    assert "4711" not in captured.err + captured.out


@pg_gate
def test_pg_cli_reports_from_one_read_only_snapshot(pg_session_factory, monkeypatch, capsys):
    with pg_session_factory() as db:
        world = World(db, monkeypatch)
        founder, player = world.user("founder"), world.user("player")
        world.play(founder)
        source = world.play(player, status="active", result=None)
        world.moves(source, last=7)
        blunder, reviewing = world.target(player, source), world.play(player, 2, drill="failed")
        world.review(blunder, reviewing)
        db.commit()

    settings = {}
    build = build_scorecard

    def spy(db, **kwargs):
        for name in ("transaction_read_only", "transaction_isolation", "statement_timeout"):
            settings[name] = db.scalar(text(f"SHOW {name}"))
        return build(db, **kwargs)

    monkeypatch.setattr(cohort_scorecard, "build_scorecard", spy)
    monkeypatch.setattr("app.db.SessionLocal", pg_session_factory)
    monkeypatch.setenv(EXCLUDE_ENV, "founder")
    assert main([]) == 0
    assert settings == {
        "transaction_read_only": "on", "transaction_isolation": "repeatable read",
        "statement_timeout": "1min",
    }
    rows = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert "All 1 1 1 (1 in drills) 1/1 0/1".split() in rows
    assert "left open 1 0 1 median 7, range 7 to 7".split() in rows
    assert "drills only, reviewed 1 0 0".split() in rows

    # The pooled connection goes back writable.
    with pg_session_factory() as db:
        assert db.scalar(text("SHOW transaction_read_only")) == "off"
