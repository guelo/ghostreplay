"""Definitions behind the ratings-by-bot-period report (g-maia3-difficulty)."""
from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.models import GameSession, ImportedGame, RatingHistory, SessionMove
from app.rating import compute_new_rating
from conftest import pg_gate
from scripts import rating_by_bot_period as report
from scripts.cohort_scorecard import EXCLUDE_ENV, ScorecardError

BEFORE = datetime(2026, 9, 1, tzinfo=timezone.utc)
FLAT = datetime(2026, 11, 20, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class World:
    def __init__(self, db):
        self.db = db
        self.heads: dict[int, tuple[int, int]] = {}

    def user(self, name: str) -> int:
        self.db.execute(text("INSERT INTO users (username) VALUES (:n)"), {"n": name})
        return self.db.scalar(text("SELECT id FROM users WHERE username = :n"), {"n": name})

    def play(self, user, started, sources=("backend_engine",), *, level=1200,
             result="checkmate_win", minutes=10, drill=False, rating=None):
        ended = started + timedelta(minutes=minutes)
        extra = dict(
            session_mode="drill", drill_state="converted", normal_started_at=started,
            converted_at=started, rated_start_ply=4,
        ) if drill else {}
        session = GameSession(
            id=uuid.uuid4(), user_id=user, started_at=started, ended_at=ended, status="ended",
            result=result, engine_elo=level, player_color="white", is_rated=True, **extra,
        )
        self.db.add(session)
        self.db.flush()
        for number, source in enumerate(sources, 1):
            # The player's own move never has a source and must not count as unknown.
            for color, value in (("white", None), ("black", source)):
                self.db.add(SessionMove(
                    session_id=session.id, move_number=number, color=color, move_san="e4",
                    fen_after="fen", decision_source=value,
                ))
        self.rate(user, session, level, rating)

    def imported(self, user, started, *, rating=1500, result="win"):
        """A Lichess game against a ``rating`` opponent, as the importer stores it."""
        session = GameSession(
            id=uuid.uuid4(), user_id=user, started_at=started, status="ended", source="lichess",
            ended_at=started + timedelta(minutes=10), result=result, engine_elo=None,
            player_color="white", is_rated=True,
        )
        self.db.add(session)
        self.db.flush()
        self.db.add(ImportedGame(
            session_id=session.id, user_id=user, source="lichess",
            external_id=session.id.hex[:8], source_username="me", opponent_name="them",
            opponent_rating=rating, speed="rapid", termination="time",
        ))
        self.db.add(SessionMove(
            session_id=session.id, move_number=1, color="black", move_san="e4", fen_after="fen",
        ))
        self.rate(user, session, rating)

    def rate(self, user, session, level, rating=None):
        before, played = self.heads.get(user, (1200, 0))
        after = rating or compute_new_rating(before, level, session.result, played)[0]
        self.heads[user] = (after, played + 1)
        self.db.add(RatingHistory(
            user_id=user, game_session_id=session.id, rating=after, is_provisional=True,
            games_played=played + 1, recorded_at=session.ended_at,
        ))
        self.db.flush()


@pytest.fixture
def world(db_session):
    return World(db_session)


def load(world, *exclude):
    return report.load_games(world.db, set(exclude))


@pytest.mark.parametrize(("started", "sources", "expected"), [
    (BEFORE, ("backend_engine", "ghost_path"), report.REMOTE),
    (BEFORE, ("backend_engine", "local_fallback"), report.FALLBACK),
    (NOW, ("local_fallback",), report.FALLBACK),
    (BEFORE, ("backend_engine", None), report.UNKNOWN),
    (BEFORE, (), report.UNKNOWN),
    (FLAT, ("backend_engine",), report.FLAT),
    (NOW, ("backend_engine",), report.CURRENT),
    (report.LOCAL_ENGINE[0] - timedelta(minutes=5), ("backend_engine",), report.SPANS),
    (report.CURVE[0] - timedelta(minutes=10), ("backend_engine",), report.SPANS),
    (report.CURVE[0] - timedelta(minutes=11), ("backend_engine",), report.FLAT),
    (report.CURVE[1], ("backend_engine",), report.CURRENT),
])
def test_period_comes_from_the_moves_and_the_deployment_times(world, started, sources, expected):
    world.play(world.user("a"), started, sources)
    (game,), _ = load(world)
    assert game.period == expected


def test_rating_before_is_1200_and_then_the_players_previous_row(world):
    a, b = world.user("a"), world.user("b")
    world.play(a, NOW)
    world.play(b, NOW, result="resign", level=1600)
    world.play(a, NOW + timedelta(days=1), result="draw", level=1220)
    games, notes = load(world)
    assert [(g.user_id, g.before, g.after) for g in games] == [
        (a, 1200, 1220), (a, 1220, 1220), (b, 1200, 1196),
    ]
    assert [g.score for g in games] == [1.0, 0.5, 0.0]
    assert games[0].surprise == pytest.approx(0.5)
    assert not notes


def test_a_stored_rating_that_the_formula_does_not_give_is_counted(world):
    world.play(world.user("a"), NOW, rating=1300)
    assert load(world)[1] == Counter({"stored rating differs from today's formula": 1})


def test_named_accounts_are_left_out_and_unknown_names_stop_the_run(world):
    world.play(world.user("founder"), NOW)
    world.play(world.user("player"), NOW)
    assert len(load(world, "founder")[0]) == 1
    with pytest.raises(ScorecardError):
        load(world, "typo")


def test_cells_need_five_players_and_drills_stay_separate(world):
    for number in range(5):
        user = world.user(f"player{number}")
        world.play(user, NOW, level=1500)
        world.play(user, NOW + timedelta(days=1), level=1500, drill=True, result="resign")
        if number < 4:
            world.play(user, NOW + timedelta(days=2), level=1700)
    games, notes = load(world)
    lines = report.render(games, notes, 1).splitlines()
    by_level = lines[lines.index(f"Normal games, {report.CURRENT}, by level"):]
    assert next(x for x in by_level if x.startswith("  1500")).split()[1:5] == [
        "5", "5", "20%", "100.0%",
    ]
    assert next(x for x in by_level if x.startswith("  1700")).split()[1:] == [
        "too", "few", "players",
    ]
    drills = lines[lines.index("Converted drills, all levels"):]
    assert "0.0%" in next(x for x in drills if x.startswith(f"  {report.CURRENT}")).split()
    assert "player0" not in "\n".join(lines)


def test_gap_is_interpolated_between_played_levels():
    assert report.gap_at(600) == 170
    assert report.gap_at(1200) == pytest.approx(252.5)
    assert report.gap_at(2600) == 97


def test_what_if_only_discounts_games_against_the_current_bots(world):
    user = world.user("a")
    world.play(user, BEFORE)
    world.play(user, NOW, level=1500)
    world.play(user, NOW + timedelta(days=1), ("local_fallback",), level=1500, result="resign")
    before = compute_new_rating(1200, 1200, "checkmate_win", 0)[0]
    label = compute_new_rating(before, 1500, "checkmate_win", 1)[0]
    lower = compute_new_rating(before, 1254, "checkmate_win", 1)[0]
    expected = (
        compute_new_rating(label, 1500, "resign", 2)[0]
        - compute_new_rating(lower, 1500, "resign", 2)[0]
    )
    assert expected > 0
    assert report.what_if(load(world)[0]) == [expected]


def test_an_import_moves_the_rating_but_is_not_a_counted_game(world):
    user = world.user("a")
    world.play(user, NOW)
    world.imported(user, NOW + timedelta(days=1), rating=1500)
    world.play(user, NOW + timedelta(days=2), level=1500, result="resign")
    chain, notes = load(world)
    first, second = report.played_here(chain)
    after_import = compute_new_rating(first.after, 1500, "win", 1)[0]
    assert (second.before, second.played) == (after_import, 2)
    assert not notes  # no "differs from today's formula"

    lines = report.render_account(chain, notes).splitlines()
    assert lines[1].startswith("Rated games: 2.")
    assert lines[2].endswith(": 1")
    months = lines[next(i for i, x in enumerate(lines) if x.startswith("By month")) + 1:]
    assert months[0].split() == ["2026-12", "2", "0", str(second.after)]
    assert "Rated games: 2, players: 1" in report.render(chain, notes, 0)


def test_what_if_applies_imports_at_their_real_rating_in_both_versions(world):
    for name in "abcde":
        user = world.user(name)
        world.play(user, NOW, level=1500)
        world.imported(user, NOW + timedelta(days=1), rating=1700)
        world.play(user, NOW + timedelta(days=2), level=1500, result="resign")
        world.imported(user, NOW + timedelta(days=3), rating=1300, result="loss")
    label = lower = 1200
    for number, (level, credited, result) in enumerate((
        (1500, 1254, "checkmate_win"), (1700, 1700, "win"),
        (1500, 1254, "resign"), (1300, 1300, "loss"),
    )):
        label = compute_new_rating(label, level, result, number)[0]
        lower = compute_new_rating(lower, credited, result, number)[0]
    chain, notes = load(world)
    assert report.what_if(chain) == [label - lower] * 5
    assert f"higher than that by {label - lower} in the median" in report.render(chain, notes, 0)
    mine = [game for game in chain if game.user_id == chain[0].user_id]
    assert f"is {label - lower:+d} compared with that" in report.render_account(mine, notes)


@pytest.mark.parametrize(("importers", "shown"), [(0, "none"), (1, "fewer than 5"), (5, "5")])
def test_the_header_says_how_many_players_have_imports(world, importers, shown):
    for number in range(6):
        user = world.user(f"player{number}")
        world.play(user, NOW)
        if number < importers:
            world.imported(user, NOW + timedelta(days=1))
    # No counted game, so this one's imports are in no reported rating.
    world.imported(world.user("only-imports"), NOW)
    chain, notes = load(world)
    text_ = report.render(chain, notes, 0)
    assert "Rated games: 6, players: 6" in text_
    (header,) = [x for x in text_.splitlines() if x.startswith("Players with imported games")]
    assert header.endswith(f": {shown}")


def test_cli_needs_an_exclusion_list(monkeypatch, capsys):
    monkeypatch.delenv(EXCLUDE_ENV, raising=False)
    assert report.main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and EXCLUDE_ENV in captured.err


def test_account_report_reads_one_account_and_hides_nothing(world):
    me, other = world.user("me"), world.user("other")
    world.play(me, BEFORE, level=1200)
    world.play(me, NOW, level=1500, result="resign")
    world.play(me, NOW + timedelta(days=1), level=1500)
    world.play(other, NOW, level=2000)
    games, notes = report.load_games(world.db, {"me"}, only=True)
    assert {g.user_id for g in games} == {me} and len(games) == 3
    lines = report.render_account(games, notes).splitlines()
    remote = next(x for x in lines if x.startswith(f"  {report.REMOTE}") and " to " in x)
    assert "1200 to 1220" in remote
    row = next(x for x in lines if x.startswith("  1500")).split()
    assert row[1:3] == ["2", "1"] and "50.0%" in row
    assert not any(x.startswith("  2000") for x in lines)
    low, high = report.interval([g for g in games if g.level == 1500])
    assert low < high  # one player: games are resampled


@pytest.mark.parametrize("value", [None, "", "a,b"])
def test_account_report_needs_exactly_one_name(monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv(report.ACCOUNT_ENV, raising=False)
    else:
        monkeypatch.setenv(report.ACCOUNT_ENV, value)
    assert report.main(["--account"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "exactly one" in captured.err


@pg_gate
def test_pg_cli_reads_in_one_read_only_transaction(pg_session_factory, monkeypatch, capsys):
    with pg_session_factory() as db:
        world = World(db)
        world.play(world.user("founder"), NOW)
        world.play(world.user("player"), NOW, ("ghost_path", "backend_engine"))
        db.commit()
    settings = {}
    real = report.load_games

    def spy(db, names, **kwargs):
        for name in ("transaction_read_only", "transaction_isolation", "statement_timeout"):
            settings[name] = db.scalar(text(f"SHOW {name}"))
        return real(db, names, **kwargs)

    monkeypatch.setattr(report, "load_games", spy)
    monkeypatch.setattr("app.db.SessionLocal", pg_session_factory)
    monkeypatch.setenv(EXCLUDE_ENV, "founder")
    assert report.main([]) == 0
    assert settings == {
        "transaction_read_only": "on", "transaction_isolation": "repeatable read",
        "statement_timeout": "1min",
    }
    assert "Rated games: 1, players: 1" in capsys.readouterr().out
