"""PostgreSQL half of the in-memory opening history's proof (g-6qwoj).

The per-game keys exist only here: PostgreSQL sums row hashes that SQLite cannot compute.
A key that differed between the check, the load probe and the fetched rows would not be
wrong, only slow: every run would reload every game. A key that failed to move with an
edit WOULD be wrong. Real threads and independent connections also exist only here.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import bindparam, text

import app.opening_evidence as oe
import app.opening_history as history_module
import app.opening_history_worker as worker_module
import app.opening_score_delta as delta_module
import app.opening_score_delta_lane as lane_module
from app.models import GameSession, User
from app.opening_cache import RecomputeDisposition, recompute_opening_scores_if_needed
from app.opening_history import _History, differing_fields, get_history_store
from conftest import pg_required
from test_opening_history import (  # noqa: F401 - branching_graph is a fixture
    COLORS,
    EDITS,
    LINES,
    USER,
    HistoryWorld,
    branching_graph,
    check_edit,
    random_walk,
)
from test_opening_score_delta import (
    _baseline_json,
    _patched_delta_registry,
    _ruy_graph,
    _ruy_roots,
    _start_drill,
)
from test_opening_score_delta_terminal_recovery import _final_upload_moves

# Bound at import, before the autouse fixture that stubs the module's own name.
_real_enqueue_scoped_delta = lane_module.enqueue_scoped_delta

DIALECT = "postgresql"


@pytest.fixture
def world(pg_session_factory, branching_graph):  # noqa: F811
    session = pg_session_factory()
    try:
        yield HistoryWorld(session, branching_graph)
    finally:
        session.close()


def _keys(world: HistoryWorld, color: str) -> tuple[dict, dict, dict, dict]:
    """The same games' keys by each of the four statements the history uses."""
    params = {"user_id": USER, "player_color": color}
    db = world.db
    checked = {
        str(row.sid): history_module._probed_key(DIALECT, row)
        for row in db.execute(text(history_module._check_sql(DIALECT)), params)
    }
    probed = {
        str(row.sid): history_module._probed_key(DIALECT, row)
        for row in db.execute(
            text(history_module._load_probe_sql(DIALECT, False)), params
        )
    }
    by_id = text(history_module._load_probe_sql(DIALECT, True)).bindparams(
        bindparam("sids", expanding=True)
    )
    probed_by_id = {
        str(row.sid): history_module._probed_key(DIALECT, row)
        for row in db.execute(by_id, {**params, "sids": list(checked)})
    }
    # Only the games asked for: this statement exists to not read the others.
    one = db.execute(by_id, {**params, "sids": list(checked)[:1]}).fetchall()
    assert [str(row.sid) for row in one] == list(checked)[:1]
    grouped: dict[str, list] = {}
    statement = text(history_module._rows_sql(DIALECT)).bindparams(
        bindparam("sids", expanding=True)
    )
    for row in db.execute(statement, {**params, "sids": list(checked)}):
        grouped.setdefault(str(row.session_id), []).append(row)
    fetched = {
        sid: history_module._fetched_key(DIALECT, rows) for sid, rows in grouped.items()
    }
    return checked, probed, probed_by_id, fetched


@pg_required
def test_pg_every_route_gives_a_game_the_same_key(world):
    world.edit_game(world.games["white"][0], "pgn = '1. e4 e5'")
    world.edit_game(world.games["white"][1], "terminal_line_reconciled = true")
    world.commit()
    for color in COLORS:
        checked, probed, probed_by_id, fetched = _keys(world, color)
        assert len(checked) == len(world.games[color])
        assert checked == probed == probed_by_id == fetched
        assert len(set(checked.values())) == len(checked)


@pg_required
def test_pg_key_moves_with_every_column_the_replay_reads(world):
    sid = world.games["white"][0]
    edits = {
        "move_number": "move_number = 9",
        "color": None,  # unique with move_number, so exchange a pair below
        "fen_before": "fen_before = fen_after",
        "fen_after": "fen_after = fen_before",
        "move_san": "move_san = 'a3'",
        "eval_delta": "eval_delta = 11",
        "eval_cp": "eval_cp = 0",
        "best_move_eval_cp": "best_move_eval_cp = 0",
        "best_move_uci": "best_move_uci = 'a2a3'",
    }
    assert set(edits) == set(oe._SESSION_DIGEST_COLUMNS)
    original = _keys(world, "white")[0][sid]
    last = "move_number = 3 AND color = 'black'"
    for column, assignment in edits.items():
        if assignment is None:
            world.edit_moves(sid, "move_number = 9", "move_number = 3 AND color = 'white'")
            world.edit_moves(sid, "color = 'white'", last)
        else:
            world.edit_moves(sid, assignment, last)
        assert _keys(world, "white")[0][sid] != original, column
        world.db.rollback()
    for assignment in (
        "started_at = started_at + interval '1 second'",
        "pgn = ''",  # NULL and empty are different inputs
        "terminal_line_reconciled = true",
    ):
        world.edit_game(sid, assignment)
        assert _keys(world, "white")[0][sid] != original, assignment
        world.db.rollback()
    assert _keys(world, "white")[0][sid] == original


@pg_required
def test_pg_every_kind_of_edit_equals_a_full_rebuild(pg_engine, branching_graph):  # noqa: F811
    """All edits in one test: each needs a fresh history, and a schema reset per edit
    would cost far more than the edits do."""
    from pg_gate_plugin import _make_isolated_pg_session_factory

    for name in EDITS:
        with _make_isolated_pg_session_factory(pg_engine)() as session:
            check_edit(HistoryWorld(session, branching_graph), name)


@pg_required
def test_pg_random_edits_never_diverge(world):
    assert random_walk(world, steps=40, seed=6) > 15


@pg_required
def test_pg_restart_loads_from_the_stored_replay_cache(world):
    """The stored rows keep their format, so a new process replays nothing."""
    world.assert_parity(mode="cold")
    world.commit()
    oe.reset_session_evidence_cache()
    world.store.reset()

    held = world.held("white")

    assert held.history_report.mode == "cold"
    assert held.replay_cache_stats.l2_hits == len(world.games["white"])
    assert held.replay_cache_stats.raw_derivations == 0
    assert differing_fields(held, world.full("white")) == []
    assert world.held("white").history_report.changed_games == 0


@pg_required
def test_pg_new_game_fetches_only_its_own_rows(world, monkeypatch):
    world.assert_parity(mode="cold")
    world.play("white", LINES[0])
    world.commit()
    fetched = []
    real = history_module._fetched_key
    monkeypatch.setattr(
        history_module,
        "_fetched_key",
        lambda dialect, rows: fetched.append(len(rows)) or real(dialect, rows),
    )
    assert world.held("white").history_report.changed_games == 1
    assert fetched == [len(LINES[0].split())]
    # The next run finds the key it stored, so nothing reloads.
    assert world.held("white").history_report.changed_games == 0


@pg_required
def test_pg_second_build_waits_for_a_load_in_progress(
    world, pg_session_factory, monkeypatch
):
    """A lane run arriving mid-load must reuse that load instead of starting another."""
    loading, release = threading.Event(), threading.Event()
    real = _History._retotal

    def slow(self):
        loading.set()
        assert release.wait(timeout=10)
        real(self)

    monkeypatch.setattr(_History, "_retotal", slow)
    reports: dict[str, oe.HistoryReport] = {}

    def build(name: str) -> None:
        with pg_session_factory() as db:
            overlay = oe.overlay_evidence(
                db, USER, "white", world.graph, collect_moves=world.store.collect
            )
            reports[name] = overlay.history_report

    first = threading.Thread(target=build, args=("first",))
    first.start()
    assert loading.wait(timeout=10)
    second = threading.Thread(target=build, args=("second",))
    second.start()
    second.join(timeout=0.3)
    assert second.is_alive()
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)

    assert reports["first"].mode == "cold"
    assert reports["second"].mode == "warm"
    assert reports["second"].changed_games == 0
    assert reports["second"].wait_ms > 200


@pg_required
def test_pg_concurrent_builds_and_writes_converge(world, pg_session_factory):
    """Two builders race a writer on real connections; no fault, and the end is exact."""
    stop, failures = threading.Event(), []

    def build() -> None:
        try:
            with pg_session_factory() as db:
                while not stop.is_set():
                    for color in COLORS:
                        overlay = oe.overlay_evidence(
                            db,
                            USER,
                            color,
                            world.graph,
                            collect_moves=world.store.collect,
                        )
                        assert overlay.history_report.mode in ("cold", "warm")
                    db.rollback()
        except BaseException as exc:  # noqa: BLE001 - reported on the main thread
            failures.append(exc)

    builders = [threading.Thread(target=build) for _ in range(2)]
    for builder in builders:
        builder.start()
    try:
        for step in range(30):
            sid = world.play(COLORS[step % 2], LINES[step % len(LINES)], evals=step % 3)
            world.commit()
            if step % 3 == 0:
                world.edit_moves(sid, "eval_delta = 77", "move_number = 1")
                world.commit()
            if step % 5 == 0:
                world.edit_game(sid, "status = 'active'")
                world.commit()
    finally:
        stop.set()
        for builder in builders:
            builder.join(timeout=20)
    assert failures == []
    assert not any(builder.is_alive() for builder in builders)
    world.assert_parity()


# ---------------------------------------------------------------------------
# The whole path a player waits on: HTTP requests, the lane, the held history.
# ---------------------------------------------------------------------------


class _Player:
    """One user finishing drills through the API while a real lane scores them."""

    def __init__(self, client, session_factory, auth_headers, graph) -> None:
        self.client = client
        self.session_factory = session_factory
        self.auth_headers = auth_headers
        self.headers = auth_headers(user_id=123)
        self.graph = graph
        self.reports: list[dict] = []
        self.lane = lane_module.OpeningScoreDeltaLane(
            session_factory=session_factory, publish=self._publish, auto_start=False
        )
        with session_factory() as db:
            db.add(User(id=123, username=None, is_anonymous=True))
            db.commit()

    def _publish(self, *args, on_complete=None):
        def record(report):
            self.reports.append(report)
            if on_complete is not None:
                on_complete(report)

        return delta_module.publish_scoped_opening_score_deltas(
            *args, on_complete=record
        )

    def upload(self, sid: str, *, eval_delta: int = 0) -> None:
        moves = [
            {**move.model_dump(mode="json"), "eval_delta": eval_delta}
            for move in _final_upload_moves(with_provenance=False)
        ]
        response = self.client.post(
            f"/api/session/{sid}/moves", json={"moves": moves}, headers=self.headers
        )
        assert response.status_code in (200, 201), response.text

    def fail_a_drill(self) -> str:
        started = _start_drill(self.client, self.auth_headers)
        assert started.status_code == 201, started.text
        sid = started.json()["session_id"]
        with self.session_factory() as db:
            session = db.get(GameSession, uuid.UUID(sid))
            session.drill_state = "root_reached"
            session.opening_score_baseline = _baseline_json({})
            db.commit()
        self.upload(sid)
        failed = self.client.post(
            f"/api/drills/{sid}/fail",
            json={"terminal_reason": "accuracy"},
            headers=self.headers,
        )
        assert failed.status_code == 200, failed.text
        return sid

    def poll(self, sid: str) -> dict:
        response = self.client.get(
            f"/api/openings/score-delta/{sid}", headers=self.headers
        )
        assert response.status_code == 200, response.text
        return response.json()

    def last_run(self) -> tuple:
        report = self.reports[-1]
        return (
            report["outcome"],
            report["history_mode"],
            report["history_changed_games"],
        )

    def assert_history_is_exact(self) -> None:
        with self.session_factory() as db:
            held = oe.overlay_evidence(
                db, 123, "white", self.graph, collect_moves=get_history_store().collect
            )
            full = oe.overlay_evidence(db, 123, "white", self.graph)
        assert held.history_report.mode == "warm"
        assert held.history_report.changed_games == 0
        assert held.nodes and differing_fields(held, full) == []


    def recompute_and_check(self) -> None:
        """The whole-graph recompute, then the background check it asks for."""
        worker = worker_module.OpeningHistoryWorker(
            session_factory=self.session_factory,
            load_graph=lambda: self.graph,
            freeze=lambda _reason: None,
            auto_start=False,
        )
        with (
            patch.object(worker_module, "enqueue_history_check", worker.enqueue_check),
            self.session_factory() as db,
        ):
            result = recompute_opening_scores_if_needed(db, 123, "white")
        assert result.disposition is RecomputeDisposition.REBUILT
        worker.run_pending()


@pytest.fixture
def player(pg_client, pg_session_factory, auth_headers):
    graph = _ruy_graph()
    player = _Player(pg_client, pg_session_factory, auth_headers, graph)
    with (
        _patched_delta_registry(graph, _ruy_roots()),
        patch.object(lane_module, "_lane", player.lane),
        patch.object(lane_module, "enqueue_scoped_delta", _real_enqueue_scoped_delta),
    ):
        try:
            yield player
        finally:
            player.lane.shutdown(drain=False)


@pg_required
def test_pg_failed_drills_are_scored_over_http_from_the_held_history(player, caplog):
    """Uploads, the drill's end and the browser's polling, with the lane on its thread.
    Then the recompute that follows, and the check of the history against it."""
    player.lane.auto_start = True
    for expected in (("cold", 1), ("warm", 1), ("warm", 1)):
        sid = player.fail_a_drill()
        deadline = time.monotonic() + 20
        while not (body := player.poll(sid))["is_fresh"]:
            assert time.monotonic() < deadline, player.reports
            time.sleep(0.02)
        assert body["opening_score_changes"]
        assert player.last_run() == ("published", *expected)
    player.assert_history_is_exact()
    with caplog.at_level(logging.INFO, logger="app.opening_history_worker"):
        player.recompute_and_check()
    assert "opening_history_check outcome=match " in caplog.text


@pg_required
def test_pg_an_upload_landing_mid_run_discards_it_and_the_next_run_is_exact(player):
    """The run read the history before the upload and its counters after. It must publish
    nothing, and the history it leaves must still pick the upload up."""
    player.fail_a_drill()
    player.lane.run_due()
    assert player.last_run() == ("published", "cold", 1)

    sid = player.fail_a_drill()
    real = delta_module.collect_session_moves_from_history

    def upload_after_reading(*args):
        real(*args)
        player.upload(sid, eval_delta=90)

    with patch.object(
        delta_module, "collect_session_moves_from_history", upload_after_reading
    ):
        player.lane.run_due()
    assert player.last_run() == ("counter_drift", "warm", 1)

    # The poll finds no scores, and leaves the rerun the lane scheduled for itself alone.
    assert player.poll(sid)["is_fresh"] is False
    player.lane.run_due(player.lane.clock() + lane_module.DELTA_LANE_RETRY_BACKOFF_SECONDS[0])
    assert player.last_run() == ("published", "warm", 1)
    body = player.poll(sid)
    assert body["is_fresh"] is True and body["opening_score_changes"]
    player.assert_history_is_exact()
