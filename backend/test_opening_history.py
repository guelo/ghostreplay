"""The in-memory opening history must equal a full rebuild, always (g-6qwoj).

``HistoryWorld`` seeds a small two-colour history and applies every kind of edit that can
change it. Each test compares the held history with ``overlay_evidence``'s full rebuild of
the same database. ``test_opening_history_pg.py`` runs the same edits on PostgreSQL, where
the per-game keys come from different SQL.
"""

from __future__ import annotations

import logging
import random
import uuid
from datetime import datetime, timezone

import chess
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import app.opening_evidence as oe
import app.opening_history as history_module
from app.game_phase import DIVIDER_VERSION
from app.opening_history import (
    HistoryCheckOutcome,
    OpeningHistoryStore,
    _History,
    _SharedEvidence,
    differing_fields,
)
from app.opening_quality import SOURCE_ANALYSIS_CACHE
from test_opening_evidence import (  # noqa: F401 - branching_graph is a fixture
    FEN_ROOT,
    RAW_ROOT,
    _insert_canonical_cache,
    branching_graph,
)

USER = 77
COLORS = ("white", "black")

# In book: e4, e4 e5, e4 c5, e4 e5 Nf3. Everything else leaves the book somewhere.
LINES = (
    "e2e4 e7e5 g1f3 b8c6 f1b5 a7a6",
    "e2e4 c7c5 g1f3 d7d6 d2d4 c5d4",
    "d2d4 d7d5 c2c4 e7e6 b1c3 g8f6",  # leaves at once
    "g1f3 b8c6 e2e4 e7e5 f1b5 a7a6",  # transposes into the first line, off book
    "e2e4 e7e5 d2d4 e5d4 d1d4 b8c6",
)
UNIQUE_LINE = "e2e4 e7e5 b1c3 g8f6 f2f4 d7d5"  # only ever played by one game


class HistoryWorld:
    """Portable SQL (SQLite and PostgreSQL) over one user's two-colour history."""

    def __init__(self, db, graph) -> None:
        self.db = db
        self.graph = graph
        self.store = OpeningHistoryStore()
        self.games: dict[str, list[str]] = {color: [] for color in COLORS}
        self._clock = 0
        self.run(
            "INSERT INTO users (id, username, is_anonymous) VALUES (:id, :name, :anon)",
            id=USER,
            name=f"user{USER}",
            anon=True,
        )
        for color in COLORS:
            for index, line in enumerate(LINES):
                self.play(color, line, evals=index % 3)
            self.play(color, UNIQUE_LINE, evals=1)
        self.commit()

    # -- writing --------------------------------------------------------------

    def run(self, sql: str, **params):
        return self.db.execute(text(sql), params)

    def commit(self) -> None:
        self.db.commit()

    def play(self, color: str, line: str, *, evals: int = 0) -> str:
        """``evals``: 0 no search evals (shared analysis may supply them), 1 both, 2 none
        at all."""
        sid = str(uuid.uuid4())
        self._clock += 1
        self.run(
            "INSERT INTO game_sessions (id, user_id, started_at, ended_at, status,"
            " engine_elo, player_color, is_rated, session_mode)"
            " VALUES (:id, :user, :at, :at, 'ended', 1500, :color, :rated, 'normal')",
            id=sid,
            user=USER,
            at=f"2026-02-01 10:{self._clock // 60:02d}:{self._clock % 60:02d}+00:00",
            color=color,
            rated=True,
        )
        board = chess.Board()
        for ply, uci in enumerate(line.split()):
            move = chess.Move.from_uci(uci)
            san, before = board.san(move), board.fen()
            mover = "white" if board.turn else "black"
            board.push(move)
            self.run(
                "INSERT INTO session_moves (session_id, move_number, color, move_san,"
                " fen_before, fen_after, eval_delta, eval_cp, best_move_eval_cp, segment)"
                " VALUES (:sid, :number, :color, :san, :before, :after, :delta, :cp,"
                " :best, 'normal')",
                sid=sid,
                number=ply // 2 + 1,
                color=mover,
                san=san,
                before=before,
                after=board.fen(),
                delta=None if evals == 2 else 10 + 30 * (ply % 4),
                cp=20 - 7 * ply if evals == 1 else None,
                best=35 if evals == 1 else None,
            )
        self.games[color].append(sid)
        return sid

    def edit_moves(self, sid: str, assignments: str, where: str = "1 = 1", **params):
        self.run(
            f"UPDATE session_moves SET {assignments} WHERE session_id = :sid AND {where}",
            sid=sid,
            **params,
        )

    def edit_game(self, sid: str, assignments: str, **params) -> None:
        self.run(
            f"UPDATE game_sessions SET {assignments} WHERE id = :sid", sid=sid, **params
        )

    def add_shared_analysis(self) -> None:
        """A trusted canonical row for 1.e4, which upgrades the evals=0 white games."""
        _insert_canonical_cache(
            self.db,
            RAW_ROOT,
            "e2e4",
            "e4",
            played_eval=-30,
            best_eval=20,
            best_move_uci="d2d4",
            best_line_uci="d2d4 d7d5",
        )

    def add_blunder(self, color: str = "white") -> int:
        fen = RAW_ROOT if color == "white" else chess.Board().fen().replace(" w ", " b ")
        position = self.run(
            "INSERT INTO positions (user_id, fen_hash, fen_raw, active_color)"
            " VALUES (:user, :hash, :fen, :color) RETURNING id",
            user=USER,
            hash=uuid.uuid4().hex,
            fen=fen,
            color=color,
        ).scalar_one()
        return self.run(
            "INSERT INTO blunders (user_id, position_id, bad_move_san, best_move_san,"
            " eval_loss_cp, source_session_id)"
            " VALUES (:user, :position, 'a4', 'e4', 200, :sid) RETURNING id",
            user=USER,
            position=position,
            sid=self.games[color][0],
        ).scalar_one()

    def add_review(self, blunder: int, *, passed: bool = True) -> None:
        self._clock += 1
        self.run(
            "INSERT INTO blunder_reviews (blunder_id, session_id, passed,"
            " move_played_san, eval_delta_cp, reviewed_at)"
            " VALUES (:blunder, :sid, :passed, 'e4', 0, :at)",
            blunder=blunder,
            sid=self.games["white"][0],
            passed=passed,
            at=f"2026-03-01 10:00:{self._clock % 60:02d}+00:00",
        )

    # -- reading --------------------------------------------------------------

    def full(self, color: str) -> oe.EvidenceOverlay:
        return oe.overlay_evidence(self.db, USER, color, self.graph)

    def held(self, color: str) -> oe.EvidenceOverlay:
        """``_build`` directly: ``collect`` would hide a fault behind a full rebuild."""
        return oe.overlay_evidence(
            self.db, USER, color, self.graph, collect_moves=self.store._build
        )

    def history(self, color: str) -> _History:
        return self.store._entries[(USER, color)].history

    def assert_parity(self, *, mode: str = "warm") -> None:
        for color in COLORS:
            held = self.held(color)
            assert differing_fields(held, self.full(color)) == []
            assert held.history_report.mode == mode


# ---------------------------------------------------------------------------
# Every kind of edit. Each returns the colours whose evidence it must change.
# ---------------------------------------------------------------------------


def _new_game(w: HistoryWorld):
    w.play("white", LINES[0], evals=1)
    return ("white",)


def _evaluation_changed(w: HistoryWorld):
    w.edit_moves(w.games["white"][1], "eval_delta = 400, eval_cp = -300", "move_number = 1")
    return ("white",)


def _best_move_identified(w: HistoryWorld):
    """Naming the played move as best lifts it to full quality; the evals stay unequal."""
    w.edit_moves(
        w.games["white"][1],
        "eval_cp = 0, best_move_eval_cp = 60, best_move_uci = 'e2e4'",
        "move_number = 1 AND color = 'white'",
    )
    return ("white",)


def _evaluations_removed(w: HistoryWorld):
    w.edit_moves(
        w.games["white"][1], "eval_delta = NULL, eval_cp = NULL, best_move_eval_cp = NULL"
    )
    return ("white",)


def _middle_move_deleted(w: HistoryWorld):
    """Breaks continuity, so the game becomes excluded."""
    w.run(
        "DELETE FROM session_moves WHERE session_id = :sid AND move_number = 2",
        sid=w.games["black"][0],
    )
    return ("black",)


def _last_move_deleted(w: HistoryWorld):
    w.run(
        "DELETE FROM session_moves WHERE session_id = :sid AND move_number = 3"
        " AND color = 'black'",
        sid=w.games["black"][1],
    )
    return ("black",)


def _first_moves_deleted(w: HistoryWorld):
    """The rest of a uniquely played line stays in the history but is unreachable."""
    w.run(
        "DELETE FROM session_moves WHERE session_id = :sid AND move_number < 3",
        sid=w.games["white"][-1],
    )
    return ("white",)


def _position_text_changed(w: HistoryWorld):
    w.edit_moves(
        w.games["white"][0], "fen_after = fen_before", "move_number = 1 AND color = 'white'"
    )
    return ("white",)


def _start_time_changed(w: HistoryWorld):
    w.edit_game(w.games["black"][1], "started_at = '2027-01-01 00:00:00+00:00'")
    return ("black",)


def _game_text_changed(w: HistoryWorld):
    """The PGN is a proof input, but it changes no evidence here."""
    w.edit_game(w.games["white"][0], "pgn = '1. e4 e5'")
    return ()


def _line_marked_reconciled(w: HistoryWorld):
    """With the marker set, a PGN that the stored rows contradict excludes the game."""
    w.edit_game(
        w.games["white"][0],
        "pgn = :pgn, terminal_line_reconciled = :yes",
        pgn="1. d4 d5 2. c4 e6 3. Nc3 Nf6 4. Bg5 Be7",
        yes=True,
    )
    w.run(
        "DELETE FROM session_moves WHERE session_id = :sid AND move_number = 3",
        sid=w.games["white"][0],
    )
    return ("white",)


def _game_removed(w: HistoryWorld):
    w.edit_game(w.games["white"][1], "status = 'active'")
    return ("white",)


def _game_removed_and_restored(w: HistoryWorld):
    w.edit_game(w.games["white"][1], "status = 'active'")
    w.commit()
    w.assert_parity()
    w.edit_game(w.games["white"][1], "status = 'ended'")
    return ()


def _game_moved_to_the_other_colour(w: HistoryWorld):
    w.edit_game(w.games["white"][0], "player_color = 'black'")
    return COLORS


def _unique_line_removed(w: HistoryWorld):
    w.edit_game(w.games["black"][-1], "status = 'active'")
    return ("black",)


def _shared_analysis_added(w: HistoryWorld):
    w.add_shared_analysis()
    return ("white",)


def _shared_analysis_changed(w: HistoryWorld):
    w.add_shared_analysis()
    w.commit()
    assert w.held("white").source_counts[SOURCE_ANALYSIS_CACHE] > 0
    # Moves both evals together, which keeps the row coherent and so still usable.
    w.run("UPDATE analysis_cache SET played_eval = -130, eval_delta = eval_delta + 100")
    return ("white",)


def _shared_analysis_deleted(w: HistoryWorld):
    w.add_shared_analysis()
    w.commit()
    assert w.held("white").source_counts[SOURCE_ANALYSIS_CACHE] > 0
    w.run("DELETE FROM analysis_cache")
    return ()  # back to where it started, by way of a different history


def _review_added(w: HistoryWorld):
    w.add_review(w.add_blunder())
    return ("white",)


def _blunder_owner_changed(w: HistoryWorld):
    w.add_blunder()
    w.commit()
    assert w.held("white").nodes[FEN_ROOT].is_ghost_target
    w.run("DELETE FROM blunders")
    return ()


EDITS = {
    edit.__name__.lstrip("_"): edit
    for edit in (
        _new_game,
        _evaluation_changed,
        _best_move_identified,
        _evaluations_removed,
        _middle_move_deleted,
        _last_move_deleted,
        _first_moves_deleted,
        _position_text_changed,
        _start_time_changed,
        _game_text_changed,
        _line_marked_reconciled,
        _game_removed,
        _game_removed_and_restored,
        _game_moved_to_the_other_colour,
        _unique_line_removed,
        _shared_analysis_added,
        _shared_analysis_changed,
        _shared_analysis_deleted,
        _review_added,
        _blunder_owner_changed,
    )
}


def check_edit(world: HistoryWorld, name: str) -> None:
    """One edit on a loaded history: parity after it, and proof that it mattered."""
    world.assert_parity(mode="cold")
    before = {color: world.held(color) for color in COLORS}
    copies = {color: world.full(color) for color in COLORS}

    must_change = EDITS[name](world)
    world.commit()

    world.assert_parity()
    for color in COLORS:
        changed = differing_fields(before[color], world.held(color)) != []
        assert changed == (color in must_change), color
        # Overlays handed out before the edit still describe the time before it.
        assert differing_fields(before[color], copies[color]) == []


def random_walk(world: HistoryWorld, *, steps: int, seed: int) -> int:
    """Random edits to random games, checking parity after each. Returns how many changed
    the evidence."""
    rng = random.Random(seed)
    evals = (
        "eval_delta = :a, eval_cp = :b, best_move_eval_cp = :c, best_move_uci = :u"
    )

    def any_game() -> str:
        return rng.choice(world.games[rng.choice(COLORS)])

    def maybe(value: int):
        return value if rng.random() < 0.7 else None

    actions = (
        lambda: world.play(rng.choice(COLORS), rng.choice(LINES), evals=rng.randrange(3)),
        lambda: world.edit_moves(
            any_game(),
            evals,
            "move_number = :n",
            n=rng.randint(1, 3),
            a=maybe(rng.randint(-50, 1500)),
            b=maybe(rng.randint(-400, 400)),
            c=maybe(rng.randint(-400, 400)),
            u=rng.choice((None, "e2e4", "e7e5", "g1f3")),
        ),
        lambda: world.edit_game(any_game(), "status = 'active'"),
        lambda: world.run("UPDATE game_sessions SET status = 'ended'"),
        lambda: world.edit_game(any_game(), "player_color = :c", c=rng.choice(COLORS)),
        lambda: world.run(
            "DELETE FROM session_moves WHERE session_id = :sid AND move_number = :n",
            sid=any_game(),
            n=rng.randint(1, 3),
        ),
        lambda: world.run("DELETE FROM analysis_cache"),
        lambda: (world.run("DELETE FROM analysis_cache"), world.add_shared_analysis()),
    )
    effective = 0
    previous = {color: world.held(color) for color in COLORS}
    for step in range(steps):
        rng.choice(actions)()
        world.commit()
        for color in COLORS:
            held, full = world.held(color), world.full(color)
            assert differing_fields(held, full) == [], (seed, step, color)
            effective += differing_fields(previous[color], held) != []
            previous[color] = held
    return effective


@pytest.fixture
def world(db_session, branching_graph):  # noqa: F811
    return HistoryWorld(db_session, branching_graph)


@pytest.mark.parametrize("name", EDITS)
def test_held_history_equals_a_full_rebuild_after(world, name):
    check_edit(world, name)


@pytest.mark.parametrize("seed", range(3))
def test_random_edits_never_diverge(world, seed):
    assert random_walk(world, steps=25, seed=seed) > 10


def test_only_changed_games_are_loaded(world, monkeypatch):
    world.assert_parity(mode="cold")
    derived = []
    real = oe._derive_session
    monkeypatch.setattr(
        oe, "_derive_session", lambda rows: derived.append(rows) or real(rows)
    )
    world.play("white", LINES[1])
    world.commit()

    held = world.held("white")

    assert len(derived) == 1
    assert held.history_report.changed_games == 1
    assert held.replay_cache_stats.probed_sessions == len(world.games["white"])
    assert held.replay_cache_stats.l1_hits == len(world.games["white"]) - 1


def test_a_long_change_list_loads_without_ids(world, monkeypatch):
    """Above the id limit every game is probed, and only the changed ones are kept."""
    world.assert_parity(mode="cold")
    monkeypatch.setattr(history_module, "_LOAD_BY_ID_MAX_GAMES", 1)
    for sid in world.games["white"][:3]:
        world.edit_moves(sid, "eval_delta = 123")
    world.commit()

    assert world.held("white").history_report.changed_games == 3
    world.assert_parity()


# ---------------------------------------------------------------------------
# The parity tests can fail: break one mechanism and an edit above notices.
# ---------------------------------------------------------------------------


def _break_removal(monkeypatch):
    monkeypatch.setattr(_History, "_drop", lambda self, sid: self._games.pop(sid, None))


def _break_reachability(monkeypatch):
    real = _History._assemble

    def assemble(self, overlay):
        for position in self._positions.values():
            position.in_book = True
        real(self, overlay)

    monkeypatch.setattr(_History, "_assemble", assemble)


def _break_analysis_refresh(monkeypatch):
    real = _History._refresh_quality

    def refresh(self, db, user_id):
        touched = set(self._touched)
        scope = real(self, db, user_id)
        self._touched = touched
        return scope

    monkeypatch.setattr(_History, "_refresh_quality", refresh)


def _break_copying(monkeypatch):
    monkeypatch.setattr(history_module, "_SharedEvidence", dict)


@pytest.mark.parametrize(
    ("sabotage", "name"),
    [
        (_break_removal, "game_removed"),
        (_break_reachability, "first_moves_deleted"),
        (_break_analysis_refresh, "shared_analysis_changed"),
        (_break_copying, "review_added"),
    ],
)
def test_parity_check_notices_a_broken(world, monkeypatch, sabotage, name):
    sabotage(monkeypatch)
    with pytest.raises(AssertionError):
        check_edit(world, name)


# ---------------------------------------------------------------------------
# Snapshots, sharing and identity.
# ---------------------------------------------------------------------------


def test_key_and_content_come_from_one_snapshot(world, monkeypatch):
    """A game changes between the probe and the load, then changes back.

    If the history had paired the probed key with the later content, returning to the
    probed content would serve the wrong evidence as current.
    """
    world.assert_parity(mode="cold")
    sid = world.games["white"][1]
    world.edit_moves(sid, "eval_delta = 200")
    world.commit()
    real, raced = oe._resolve_sessions, []

    def change_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            world.edit_moves(sid, "eval_delta = 900")
        return real(*args, **kwargs)

    monkeypatch.setattr(oe, "_resolve_sessions", change_first)
    during = world.held("white")
    assert raced
    assert differing_fields(during, world.full("white")) == []

    world.edit_moves(sid, "eval_delta = 200")
    world.commit()
    world.assert_parity()


def test_a_game_that_vanishes_between_check_and_load_is_dropped(world, monkeypatch):
    world.assert_parity(mode="cold")
    sid = world.games["white"][1]
    world.edit_moves(sid, "eval_delta = 200")
    world.commit()
    real = _History._load

    def vanish_first(self, *args):
        world.edit_game(sid, "status = 'active'")
        return real(self, *args)

    monkeypatch.setattr(_History, "_load", vanish_first)
    assert differing_fields(world.held("white"), world.full("white")) == []


def test_changing_a_returned_overlay_does_not_reach_the_history(world):
    overlay = world.held("white")
    for fen in list(overlay.nodes):
        overlay.nodes[fen].live_attempts += 100
        overlay.nodes[fen].session_ids.add("intruder")
    for key in list(overlay.edges):
        overlay.edges.get(key).traversal_count += 100
    assert differing_fields(world.held("white"), world.full("white")) == []


def test_shared_evidence_copies_once_and_keeps_new_entries():
    original = oe.NodeEvidence(fen="a", session_ids={"s"})
    shared = _SharedEvidence({"a": original})

    assert next(iter(shared.values())) is original
    copy = shared.get("a")
    assert copy == original and copy is not original
    assert copy.session_ids is not original.session_ids
    assert shared["a"] is copy and shared.setdefault("a") is copy
    assert shared.get("b") is None and shared.get("b", 1) == 1
    added = oe.NodeEvidence(fen="b")
    assert shared.setdefault("b", added) is added and shared["b"] is added


@pytest.mark.parametrize(
    ("target", "attribute"),
    [
        ("app.game_phase", "DIVIDER_VERSION"),
        ("app.opening_evidence", "OPENING_EVIDENCE_INPUTS_VERSION"),
        ("app.opening_quality", "QUALITY_VERSION"),
        ("app.opening_quality", "TAU_WC"),
    ],
)
def test_a_version_change_reloads_the_history(world, monkeypatch, target, attribute):
    world.assert_parity(mode="cold")
    monkeypatch.setattr(f"{target}.{attribute}", f"next-{DIVIDER_VERSION}")
    if attribute == "TAU_WC":
        monkeypatch.setattr(f"{target}.{attribute}", 0.5)
    assert world.held("white").history_report.mode == "cold"


def test_active_prefix_overlay_matches_and_leaves_the_history_alone(world):
    """The opening-boundary path adds a live game on top of the held history."""
    rows = world.run(
        "SELECT * FROM session_moves WHERE session_id = :sid"
        " ORDER BY move_number, color DESC",
        sid=world.games["white"][0],
    ).fetchall()
    arguments = dict(through_ply=4, session_ts=datetime(2026, 4, 1, tzinfo=timezone.utc))

    def build(**extra):
        return oe.overlay_evidence_with_active_prefix(
            world.db, USER, "white", world.graph, rows[:4], **arguments, **extra
        )

    full = build()
    assert full is not None and differing_fields(full, world.full("white")) != []
    assert differing_fields(build(collect_moves=world.store.collect), full) == []
    assert differing_fields(world.held("white"), world.full("white")) == []


# ---------------------------------------------------------------------------
# The store: faults, eviction and the off switch.
# ---------------------------------------------------------------------------


def _collect(world: HistoryWorld, color: str = "white") -> oe.EvidenceOverlay:
    return oe.overlay_evidence(
        world.db, USER, color, world.graph, collect_moves=world.store.collect
    )


def test_a_fault_falls_back_to_full_rebuilds_for_that_colour(world, monkeypatch, caplog):
    world.assert_parity(mode="cold")
    world.play("white", LINES[0])
    world.commit()

    def explode(self):
        raise RuntimeError("bug")

    with monkeypatch.context() as patched:
        patched.setattr(_History, "_retotal", explode)
        with caplog.at_level(logging.ERROR, logger="app.opening_history"):
            overlay = _collect(world)

    assert overlay.history_report.mode == "fault"
    assert differing_fields(overlay, world.full("white")) == []
    assert "opening history build failed" in caplog.text
    assert not world.store.is_loaded(USER, "white")
    # It stays off for this colour and only this colour.
    assert _collect(world).history_report.mode == "bypassed"
    assert _collect(world, "black").history_report.mode == "warm"


def test_a_database_error_propagates_and_discards_the_history(world, monkeypatch):
    world.assert_parity(mode="cold")
    world.play("white", LINES[0])
    world.commit()

    def fail(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("cancelled"))

    with monkeypatch.context() as patched:
        patched.setattr(oe, "_apply_cache_fallbacks", fail)
        with pytest.raises(OperationalError):
            _collect(world)

    assert not world.store.is_loaded(USER, "white")
    overlay = _collect(world)
    assert overlay.history_report.mode == "cold"
    assert differing_fields(overlay, world.full("white")) == []


def test_least_recently_used_history_is_evicted_first(world, caplog):
    world.assert_parity(mode="cold")
    rows = {color: world.history(color).row_count for color in COLORS}
    world.held("white")  # black is now the older one
    world.store.max_rows = sum(rows.values()) - 1

    with caplog.at_level(logging.WARNING, logger="app.opening_history"):
        world.held("white")

    assert list(world.store._entries) == [(USER, "white")]
    assert "opening history evicted" in caplog.text


def test_a_history_over_the_budget_alone_still_gives_correct_overlays(world):
    world.store.max_rows = 1
    for _ in range(2):
        world.assert_parity(mode="cold")
    assert not world.store.is_loaded(USER, "white")


def test_a_history_in_use_is_not_evicted(world):
    world.assert_parity(mode="cold")
    world.store.max_rows = 0
    entry = world.store._entries[(USER, "black")]
    with entry.lock:
        world.held("white")
    assert world.store.is_loaded(USER, "black")
    assert not world.store.is_loaded(USER, "white")


@pytest.mark.parametrize(
    ("meanwhile", "mode"),
    [
        (lambda store: store._switch_off(USER, "white"), "bypassed"),
        (lambda store: store.reset(), "cold"),
    ],
    ids=["switched_off", "reset"],
)
def test_a_build_that_waited_uses_no_abandoned_history(world, meanwhile, mode):
    """The history can go away between finding it and getting its lock. A build that went
    on regardless would revive one that was switched off, and nothing would free it."""
    world.assert_parity(mode="cold")

    class LockGrantedTooLate:
        def acquire(self, blocking=True):
            meanwhile(world.store)
            return True

        def release(self):
            pass

    world.store._entries[(USER, "white")].lock = LockGrantedTooLate()
    overlay = _collect(world)

    assert overlay.history_report.mode == mode
    assert differing_fields(overlay, world.full("white")) == []
    assert world.store.is_loaded(USER, "white") is (mode == "cold")
    assert ((USER, "white") in world.store._entries) is (mode == "cold")


def test_clearing_the_replay_cache_also_clears_held_histories(world):
    """Together they are what a new process starts without."""
    store = history_module.get_history_store()
    assert store.warm(world.db, USER, "white", world.graph)
    oe.reset_session_evidence_cache()
    assert not store.is_loaded(USER, "white")


def test_several_builds_report_the_least_healthy_mode():
    warm = oe.HistoryReport(mode="warm", changed_games=1, check_ms=0.1)
    fault = oe.HistoryReport(mode="fault", check_ms=0.2)
    expected = oe.HistoryReport(mode="fault", changed_games=1, check_ms=0.3)
    assert warm.merged(fault) == fault.merged(warm) == expected


def test_a_statement_that_no_longer_fits_its_extension_is_refused():
    with pytest.raises(RuntimeError, match="exactly one"):
        history_module._replace_once("SELECT 1", "GROUP BY", "AND x GROUP BY")


def test_row_count_follows_the_games(world):
    world.assert_parity(mode="cold")
    world.edit_game(world.games["white"][0], "status = 'active'")
    world.commit()
    world.held("white")
    history = world.history("white")
    assert history.row_count == sum(len(g.moves) for g in history._games.values())
    assert history.row_count == sum(
        len(moves) for p in history._positions.values() for moves in p.moves.values()
    )


def test_a_disabled_store_always_rebuilds(world):
    world.store.enabled = False
    overlay = _collect(world)
    assert overlay.history_report.mode == "bypassed"
    assert differing_fields(overlay, world.full("white")) == []
    assert world.store.warm(world.db, USER, "white", world.graph) is False
    assert not world.store.is_loaded(USER, "white")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, True), ("1", True), (" On ", True), ("false", False), ("0", False), ("?", False)],
)
def test_off_switch(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(history_module.OPENING_HISTORY_ENV, raising=False)
    else:
        monkeypatch.setenv(history_module.OPENING_HISTORY_ENV, raw)
    assert history_module._read_history_switch() is expected


def test_warm_loads_once(world):
    assert world.store.warm(world.db, USER, "white", world.graph) is True
    assert world.store.warm(world.db, USER, "white", world.graph) is False
    assert world.held("white").history_report.mode == "warm"


def test_a_user_without_games_gets_an_empty_overlay(world):
    overlay = oe.overlay_evidence(
        world.db, USER + 1, "white", world.graph, collect_moves=world.store.collect
    )
    assert overlay == oe.overlay_evidence(world.db, USER + 1, "white", world.graph)
    assert not overlay.nodes


# ---------------------------------------------------------------------------
# Checking a held history against a full rebuild.
# ---------------------------------------------------------------------------


def _check(world: HistoryWorld, full=None, *, unmoved=lambda: True, busy=lambda: False):
    return world.store.check_against_full(
        world.db,
        USER,
        "white",
        world.graph,
        full or world.full("white"),
        counters_unmoved=unmoved,
        lane_is_busy=busy,
    )


def test_check_matches_and_brings_the_history_up_to_date(world):
    world.assert_parity(mode="cold")
    world.play("white", LINES[0])
    world.commit()
    assert _check(world) == (HistoryCheckOutcome.MATCH, [])
    assert world.held("white").history_report.changed_games == 0


def test_a_confirmed_mismatch_switches_the_history_off(world):
    world.assert_parity(mode="cold")
    world.history("white")._positions[FEN_ROOT].node.live_attempts += 1

    outcome, fields = _check(world)

    assert (outcome, fields) == (HistoryCheckOutcome.MISMATCH, ["nodes"])
    assert not world.store.is_loaded(USER, "white")
    overlay = _collect(world)
    assert overlay.history_report.mode == "bypassed"
    assert differing_fields(overlay, world.full("white")) == []


def test_a_stale_full_overlay_is_not_blamed_on_the_history(world):
    world.assert_parity(mode="cold")
    stale = world.full("white")
    world.play("white", LINES[0])
    world.commit()

    outcome, fields = _check(world, stale)

    assert outcome is HistoryCheckOutcome.MISMATCH_UNCONFIRMED and "nodes" in fields
    assert _collect(world).history_report.mode == "warm"


def test_check_skips_when_it_could_not_be_conclusive(world):
    assert _check(world)[0] is HistoryCheckOutcome.SKIPPED_ABSENT
    world.assert_parity(mode="cold")
    assert _check(world, unmoved=lambda: False)[0] is HistoryCheckOutcome.SKIPPED_DRIFT
    answers = iter((True, False))  # moves while the held overlay is being built
    assert (
        _check(world, unmoved=lambda: next(answers))[0]
        is HistoryCheckOutcome.SKIPPED_DRIFT
    )
    assert _check(world, busy=lambda: True)[0] is HistoryCheckOutcome.SKIPPED_BUSY
    assert _check(world)[0] is HistoryCheckOutcome.MATCH


def test_check_reads_nothing_while_the_history_is_in_use(world, monkeypatch):
    world.assert_parity(mode="cold")
    full = world.full("white")
    reads = []
    for name in ("_collect_ghost_targets", "_collect_reviews"):
        monkeypatch.setattr(oe, name, lambda *_: reads.append(1))
    with world.store._entries[(USER, "white")].lock:
        assert _check(world, full)[0] is HistoryCheckOutcome.SKIPPED_BUSY
    assert reads == []


def test_check_gives_way_before_confirming(world, monkeypatch):
    """Confirming costs a full rebuild, so it must not start while a player waits."""
    world.assert_parity(mode="cold")
    full = world.full("white")
    world.history("white")._positions[FEN_ROOT].node.live_attempts += 1
    monkeypatch.setattr(
        oe, "_collect_session_moves", lambda *_: pytest.fail("rebuilt while busy")
    )
    answers = iter((False, True))

    assert _check(world, full, busy=lambda: next(answers)) == (
        HistoryCheckOutcome.SKIPPED_BUSY,
        ["nodes"],
    )
    assert world.store.is_enabled(USER, "white")


def test_check_stops_when_the_history_is_switched_off_meanwhile(world):
    world.assert_parity(mode="cold")

    def switch_off() -> bool:
        world.store._switch_off(USER, "white")
        return True

    assert _check(world, unmoved=switch_off)[0] is HistoryCheckOutcome.SKIPPED_ABSENT
    assert (USER, "white") not in world.store._entries
