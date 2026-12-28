"""GET /api/openings/score-explanation: the facts behind one stored Opening Score.

Games are real session rows and the score is a real published batch, so every test goes
through the reproduction check. The book is a small synthetic one.
"""
from __future__ import annotations

import itertools
import threading
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from unittest.mock import patch

import chess
import pytest

import app.opening_score_explain as explain
from app.fen import active_color, normalize_fen
from app.models import AnalysisCache, OpeningScoreBatch, SessionMove
from app.opening_cache import (
    SCORE_MODEL_VERSION,
    bump_evidence_seq,
    get_latest_opening_score_batch,
    lookup_position_scores_for_batch,
    recompute_opening_scores,
)
from app.opening_graph import OpeningGraph, OpeningGraphNode
from app.opening_roots import OpeningRoots
from app.opening_score_storage import StorageFormat
from app.opening_transposition_artifact import DensifiedEdges
from test_opening_cache import _create_session_row

USER = 123
URL = "/api/openings/score-explanation"

# 1.e4 has three book replies. After 1...e5 White has two book moves, and 2.Nf3 has
# three replies. 1...c5 2.Nf3 ends the book, and so does 1...e6.
BOOK = (
    ("e4", "e5", "Nf3", "Nc6", "Bb5"),
    ("e4", "e5", "Nf3", "Nf6", "Nxe5"),
    ("e4", "e5", "Nf3", "d6", "d4"),
    ("e4", "e5", "Bc4", "Nf6", "d3"),
    ("e4", "c5", "Nf3"),
    ("e4", "e6"),
)
SPANISH = BOOK[0]


def _graph(lines=BOOK) -> OpeningGraph:
    nodes: dict[str, OpeningGraphNode] = {}

    def node(board: chess.Board) -> OpeningGraphNode:
        fen = normalize_fen(board.fen())
        return nodes.setdefault(fen, OpeningGraphNode(fen, active_color(fen)))

    root = node(chess.Board())
    for line in lines:
        board = chess.Board()
        for san in line:
            parent = node(board)
            uci = board.push_san(san).uci()
            child = node(board)
            parent.children[uci] = child.fen
            child.parents.add((parent.fen, uci))
    graph = OpeningGraph(nodes, root.fen)
    graph.freeze()
    return graph


def _fen(*sans: str) -> str:
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return normalize_fen(board.fen())


@contextmanager
def _use_book(graph: OpeningGraph, roots=None, routes=None):
    roots = roots or OpeningRoots({}, {})
    with ExitStack() as stack:
        if routes is not None:
            for module in (
                "app.opening_cache",
                "app.api.openings",
                "app.opening_score_explain",
            ):
                stack.enter_context(
                    patch(f"{module}.load_strict_densified_edges", return_value=routes)
                )
        for module in ("app.opening_cache", "app.api.openings"):
            stack.enter_context(
                patch(f"{module}.get_opening_graph", return_value=graph)
            )
            stack.enter_context(
                patch(f"{module}.get_opening_roots", return_value=roots)
            )
        yield


@pytest.fixture(autouse=True)
def _book():
    with _use_book(_graph()):
        yield


def _replies(counted: int, unpractised: int, **other) -> dict:
    return {
        "listed_by_book": True,
        "book_transposes": False,
        "counted": counted,
        "unpractised": unpractised,
        "met_outside_book": 0,
        "met_transposing": 0,
        "repeating": 0,
        "finished": 0,
        "finished_counted": 0,
        **other,
    }


def _play(db, sans, games: int = 1, *, user: int = USER, color="white", loss: int = 0):
    """Save finished games. ``loss`` is what each of the player's moves gave away."""
    for _ in range(games):
        session = _create_session_row(db, user_id=user, player_color=color)
        board = chess.Board()
        for ply, san in enumerate(sans):
            before = board.fen()
            board.push_san(san)
            mover = "black" if ply % 2 else "white"
            db.add(
                SessionMove(
                    session_id=session.id,
                    move_number=ply // 2 + 1,
                    color=mover,
                    move_san=san,
                    fen_before=before,
                    fen_after=board.fen(),
                    eval_delta=loss if mover == color else 0,
                )
            )
    bump_evidence_seq(db, user, color)
    db.commit()


def _score(db, fen: str, *, user: int = USER, color="white") -> float:
    batch = get_latest_opening_score_batch(db, user, color)
    return lookup_position_scores_for_batch(db, batch.handle, [fen])[fen].opening_score


@pytest.fixture
def ask(client, auth_headers, db_session):
    def _ask(fen: str, *, user: int = USER, color="white", **overrides):
        batch = get_latest_opening_score_batch(db_session, user, color)
        params = {
            "player_color": color,
            "fen": fen,
            "model_version": SCORE_MODEL_VERSION,
            "batch_computed_at": batch.computed_at.isoformat() if batch else None,
            **overrides,
        }
        return client.get(URL, params=params, headers=auth_headers(user_id=user))

    return _ask


def _facts(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    return body["turn"]


# -- What each kind of position says -----------------------------------------


def test_opponent_turn_names_practice_and_counts_the_untouched_replies(ask, db_session):
    _play(db_session, SPANISH, 4)
    _play(db_session, ("e4", "c5", "Nf3"), 1, loss=300)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4")))

    assert turn["side"] == "opponent"
    assert turn["replies"] == _replies(3, 1)  # 1...e6
    assert turn["practised_in_one_game"] == 1
    assert turn["practised_by_other_orders"] == 0
    assert turn["practised"] == [
        {"san": "e5", "games": 4, "met_here": True, "quality": "good"},
        {"san": "c5", "games": 1, "met_here": True, "quality": "poor"},
    ]


def test_replies_outside_the_book_are_reported_as_not_counting(ask, db_session):
    _play(db_session, ("e4", "a6", "d4"), 5)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4")))

    assert turn["replies"] == _replies(3, 3, met_outside_book=1)
    assert turn["practised"] == []
    # The same fact one move earlier, where the replies are grouped under 1.e4.
    [move] = _facts(ask(_fen()))["moves"]
    assert move["replies"] == turn["replies"]


def test_player_turn_groups_the_replies_under_each_move(ask, db_session):
    _play(db_session, SPANISH, 2)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4", "e5")))

    assert turn["side"] == "player"
    assert (turn["graded"], turn["quality"], turn["small_sample"]) == (2, "good", True)
    assert turn["moves"] == [
        {
            "san": "Nf3",
            "graded": 2,
            "quality": "good",
            "prepared": True,
            "replies": _replies(3, 2),
        }
    ]
    assert turn["revisits"] in {"low", "partial"}


def test_poor_moves_are_told_apart_from_sparse_practice(ask, db_session):
    _play(db_session, SPANISH, 12, loss=300)
    _play(db_session, ("e4", "c5", "Nf3"), 1)
    recompute_opening_scores(db_session, USER, "white")

    poor = _facts(ask(_fen("e4", "e5")))
    sparse = _facts(ask(_fen("e4", "c5")))

    assert (poor["quality"], poor["small_sample"]) == ("poor", False)
    assert (sparse["quality"], sparse["small_sample"]) == ("good", True)


def test_a_move_that_only_failed_once_is_not_prepared(ask, db_session):
    _play(db_session, ("e4", "e5", "Nf3"), 1, loss=300)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4", "e5")))

    assert turn["book_continues"] is True
    assert turn["prepared_moves"] == 0
    assert [move["prepared"] for move in turn["moves"]] == [False]


def test_leaf_describes_only_the_moves_made_there(ask, db_session):
    _play(db_session, ("e4", "e6", "d4"), 3)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4", "e6")))

    assert turn["book_continues"] is False
    assert (turn["graded"], turn["quality"]) == (3, "good")
    assert turn["book_transposes"] is False
    assert [m["replies"]["counted"] for m in turn["moves"]] == [0]


def test_a_position_above_its_best_move_is_reported_as_such(ask, db_session):
    _play(db_session, SPANISH, 10)
    recompute_opening_scores(db_session, USER, "white")
    here, move = _fen("e4", "e5"), _fen("e4", "e5", "Nf3")
    assert _score(db_session, here) > _score(db_session, move) + 1

    assert _facts(ask(here))["above_best_move"] is True


def test_a_strong_drill_that_lowered_a_row_is_described_without_a_change(ask, db_session):
    """A second prepared move takes weight from a finished one. The answer describes the
    two moves as they stand and says nothing about before."""
    here = _fen("e4", "e5")
    for reply, answer in (("Nc6", "Bb5"), ("Nf6", "Nxe5"), ("d6", "d4")):
        _play(db_session, ("e4", "e5", "Nf3", reply, answer), 12)
    recompute_opening_scores(db_session, USER, "white")
    before = _score(db_session, here)
    _play(db_session, ("e4", "e5", "Bc4"), 1)
    recompute_opening_scores(db_session, USER, "white")
    assert _score(db_session, here) < before

    response = ask(here)
    turn = _facts(response)

    assert turn["prepared_moves"] == 2
    assert {m["san"]: m["replies"]["unpractised"] for m in turn["moves"]} == {
        "Nf3": 0,
        "Bc4": 1,
    }
    assert set(response.json()) == {"status", "turn", "fading"}


def test_past_the_book_only_the_replies_met_count(ask, db_session):
    line = ("e4", "e6", "d4")
    _play(db_session, (*line, "d5", "Nc3"), 6)
    _play(db_session, (*line, "c5", "d5"), 1)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen(*line)))

    assert turn["replies"] == _replies(2, 0, listed_by_book=False)
    assert turn["practised_in_one_game"] == 1


def test_games_that_ended_with_the_book_are_reported_up_to_the_cap(ask, db_session):
    line = ("e4", "e6", "d4")
    _play(db_session, line, 12)
    _play(db_session, (*line, "d5", "Nc3"), 1, loss=300)
    recompute_opening_scores(db_session, USER, "white")

    # 2.d4 failed in one game of 13, so its finished games count for a little less.
    expected = _replies(1, 0, listed_by_book=False, finished=11, finished_counted=10)
    assert _facts(ask(_fen(*line)))["replies"] == expected
    # The same facts, under the player's move that leads there.
    (move,) = _facts(ask(_fen(*line[:-1])))["moves"]
    assert move["replies"] == expected


def test_replies_past_the_book_are_not_unexplored_book_replies(ask, db_session):
    line = ("e4", "e6", "d4")
    _play(db_session, (*line, "d5", "Nc3", "Bb4"), 3)
    recompute_opening_scores(db_session, USER, "white")

    assert _facts(ask(_fen(*line)))["unexplored_beyond"] is False


# 1.e4 e6 2.d4 c5 is in the book only as 1.e4 c5 2.d4 e6.
TRANSPOSING_BOOK = (
    ("e4", "e6", "d4", "d5", "Nc3"),
    ("e4", "c5", "d4", "e6", "d5"),
)
FRENCH = ("e4", "e6", "d4")


@pytest.fixture
def transposing_book():
    route = DensifiedEdges(((_fen(*FRENCH), "c7c5", _fen(*FRENCH, "c5")),))
    with _use_book(_graph(TRANSPOSING_BOOK), routes=route):
        yield


def test_a_transposing_reply_is_not_called_outside_the_book(
    ask, db_session, transposing_book
):
    _play(db_session, (*FRENCH, "c5", "d5"), 5)
    recompute_opening_scores(db_session, USER, "white")

    expected = _replies(1, 1, met_transposing=1, book_transposes=True)
    assert _facts(ask(_fen(*FRENCH)))["replies"] == expected
    [move] = _facts(ask(_fen("e4", "e6")))["moves"]
    assert move["replies"] == expected


def test_practice_by_another_move_order_is_told_apart(ask, db_session, transposing_book):
    """1...c5 was never met, but the games reached a position after it."""
    _play(db_session, (*FRENCH, "c5", "d5"), 5)
    recompute_opening_scores(db_session, USER, "white")

    turn = _facts(ask(_fen("e4")))

    assert {r["san"]: r["met_here"] for r in turn["practised"]}["c5"] is False
    assert turn["practised_by_other_orders"] == 1


def test_the_book_line_does_not_end_where_it_continues_by_transposition(ask, db_session):
    """After 1.e4 c5 the book has no move of its own, but 2.d4 reaches a book position."""
    book = (("e4", "c5"), ("d4", "c5", "e4", "cxd4"))
    route = DensifiedEdges(((_fen("e4", "c5"), "d2d4", _fen("e4", "c5", "d4")),))
    with _use_book(_graph(book), routes=route):
        _play(db_session, ("e4", "c5", "d4"), 2)
        recompute_opening_scores(db_session, USER, "white")
        turn = _facts(ask(_fen("e4", "c5")))

    assert (turn["book_continues"], turn["book_transposes"]) == (False, True)


def test_repeated_positions_are_counted_apart(ask, db_session):
    """The scorer cuts the loop somewhere; the facts say where."""
    knights_out_and_back = ("Nf3", "Nf6", "Ng1", "Ng8")
    _play(db_session, ("e4", "e6", *knights_out_and_back, "d4"), 3)
    recompute_opening_scores(db_session, USER, "white")

    turns = [
        _facts(ask(_fen("e4", "e6", *knights_out_and_back[:ply]))) for ply in range(4)
    ]

    left_out = [
        turn["repeating_moves"] if turn["side"] == "player" else turn["replies"]["repeating"]
        for turn in turns
    ]
    assert sum(left_out) >= 1


def test_black_repertoire_reads_the_turns_the_other_way_round(ask, db_session):
    _play(db_session, ("e4", "e5", "Nf3", "Nc6"), 3, color="black")
    recompute_opening_scores(db_session, USER, "black")

    assert _facts(ask(_fen("e4"), color="black"))["side"] == "player"
    assert _facts(ask(_fen("e4", "e5"), color="black"))["side"] == "opponent"


# -- Memory decay ------------------------------------------------------------


@pytest.mark.parametrize(
    ("factor", "fading"), [(None, None), (1.0, "unchanged"), (0.8, "reduced")]
)
def test_fading_is_claimed_only_from_a_measured_reduction(
    ask, db_session, monkeypatch, factor, fading
):
    _play(db_session, SPANISH, 10)
    recompute_opening_scores(db_session, USER, "white")
    here = _fen("e4", "e5")
    if factor is not None:
        undecayed = _score(db_session, here) / factor
        monkeypatch.setattr(explain, "_undecayed_score", lambda *_: undecayed)

    assert ask(here).json()["fading"] == fading


# -- Only for the score on screen --------------------------------------------


@pytest.fixture
def no_scoring(monkeypatch):
    """Fail if the request pays for evidence or scoring."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("must be answered before any evidence is read")

    monkeypatch.setattr(explain, "overlay_evidence", refuse)


def _status(response) -> str:
    assert response.status_code == 200, response.text
    assert response.json()["turn"] is None or response.json()["status"] == "ok"
    return response.json()["status"]


def test_another_snapshot_is_changed(ask, db_session, no_scoring):
    _play(db_session, SPANISH)
    old = recompute_opening_scores(db_session, USER, "white").computed_at
    fen = _fen("e4")

    earlier = (old - timedelta(seconds=1)).isoformat()
    assert _status(ask(fen, batch_computed_at=earlier)) == "changed"


def test_a_saved_game_that_is_not_scored_yet_is_changed(ask, db_session, no_scoring):
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")
    _play(db_session, SPANISH)

    assert _status(ask(_fen("e4"))) == "changed"


def test_a_publication_during_the_read_is_changed(ask, db_session, monkeypatch):
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")
    read = explain.overlay_evidence

    def publish_meanwhile(db, *args):
        overlay = read(db, *args)
        recompute_opening_scores(db_session, USER, "white")
        return overlay

    monkeypatch.setattr(explain, "overlay_evidence", publish_meanwhile)
    assert _status(ask(_fen("e4"))) == "changed"


def test_a_position_without_evidence_has_no_explanation(ask, db_session, no_scoring):
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")

    assert _status(ask(_fen("e4", "e6"))) == "no_evidence"


@pytest.fixture
def rebuilds():
    with patch("app.opening_score_scheduler.request_recompute") as request:
        yield request


def test_other_scoring_inputs_ask_for_a_rebuild(ask, db_session, no_scoring, rebuilds):
    _play(db_session, SPANISH)
    batch = recompute_opening_scores(db_session, USER, "white")
    db_session.get(OpeningScoreBatch, batch.id).registry_fingerprint = "older"
    db_session.commit()

    assert _status(ask(_fen("e4"))) == "rebuilding"
    assert _status(ask(_fen("e4"), model_version="sm-v0")) == "rebuilding"
    rebuilds.assert_called_with(USER, "white", source="tree_reader_warm")


def test_shared_analysis_that_changed_asks_for_a_rebuild(
    ask, db_session, no_scoring, rebuilds
):
    """Another player's game can add analysis of a position this score depends on."""
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")
    board = chess.Board()
    before = board.fen()
    board.push_san("e4")
    db_session.add(
        AnalysisCache(
            fen_before=before,
            move_uci="e2e4",
            move_san="e4",
            played_eval=20,
            best_eval=30,
            eval_delta=10,
        )
    )
    db_session.commit()

    assert _status(ask(_fen("e4"))) == "rebuilding"
    rebuilds.assert_called_once()


def test_a_score_that_is_not_reproduced_is_unavailable(ask, db_session, monkeypatch):
    """The last line of defence: the evidence changed without any counter noticing."""
    _play(db_session, SPANISH, 3)
    recompute_opening_scores(db_session, USER, "white")
    move = db_session.query(SessionMove).filter_by(move_san="Nf3").first()
    move.eval_delta = 250
    db_session.commit()

    assert _status(ask(_fen("e4", "e5"))) == "unavailable"


def test_players_never_see_each_other(ask, db_session):
    _play(db_session, SPANISH, 3)
    _play(db_session, ("e4", "c5", "Nf3"), 2, user=456)
    recompute_opening_scores(db_session, USER, "white")
    recompute_opening_scores(db_session, 456, "white")

    assert [r["san"] for r in _facts(ask(_fen("e4")))["practised"]] == ["e5"]
    assert [r["san"] for r in _facts(ask(_fen("e4"), user=456))["practised"]] == ["c5"]


def test_requires_sign_in_and_a_valid_position(client, ask, db_session):
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")

    assert client.get(URL).status_code == 401
    assert ask("not a position").status_code == 422


def test_one_explanation_at_a_time(ask, db_session, monkeypatch):
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")
    busy = threading.Lock()
    monkeypatch.setattr(explain, "_slot", busy)
    monkeypatch.setattr(explain, "SLOT_TIMEOUT_SECONDS", 0.01)

    with busy:
        assert ask(_fen("e4")).status_code == 503
    # A refusal gives its place back: more of them than there are places.
    with busy:
        for _ in range(explain.MAX_ADMITTED + 1):
            assert ask(_fen("e4")).status_code == 503
    assert ask(_fen("e4")).status_code == 200
    assert not busy.locked()


def test_a_full_queue_is_refused_without_waiting(ask, db_session, monkeypatch):
    """Waiting requests hold worker threads that every other endpoint needs."""
    _play(db_session, SPANISH)
    recompute_opening_scores(db_session, USER, "white")
    admission = threading.BoundedSemaphore(1)
    monkeypatch.setattr(explain, "_admission", admission)
    monkeypatch.setattr(explain, "_slot", None)  # waiting for it would fail

    with admission:
        assert ask(_fen("e4")).status_code == 503


# -- Agreement with the stored batch -----------------------------------------


@pytest.mark.parametrize("storage", list(StorageFormat))
def test_every_scored_position_can_be_explained(ask, db_session, storage):
    """Scoring from one position gives the row that scoring the whole graph stored."""
    for line, games in zip(BOOK, itertools.count(1)):
        _play(db_session, line, games, loss=10 * games)
    _play(db_session, ("e4", "e6", "d4", "d5", "Nc3", "Bb4", "e5"), 2)
    recompute_opening_scores(db_session, USER, "white", storage_format=storage)
    batch = get_latest_opening_score_batch(db_session, USER, "white")
    positions = {_fen(*line[:ply]) for line in BOOK for ply in range(len(line) + 1)}
    scored = [
        fen
        for fen, row in lookup_position_scores_for_batch(
            db_session, batch.handle, positions
        ).items()
        if row.has_evidence
    ]
    assert len(scored) > 8

    assert {_status(ask(fen)) for fen in scored} == {"ok"}
