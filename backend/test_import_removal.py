"""DELETE /api/imports/lichess/{username} (g-remove-imports).

Games are imported and played through the API, as far as possible. What needs real locks
or triggers is tested in test_import_removal_pg.py.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text, update

import app.api.imports as imports_api
import app.import_removal as removal
from app.api.game import find_ghost_move
from app.fen import fen_hash
from app.models import (
    Blunder,
    BlunderOpportunityEvent,
    BlunderOpportunitySummary,
    BlunderReview,
    GameSession,
    ImportedGame,
    Move,
    OpponentDecision,
    OpponentTargetFact,
    Position,
    RatingHistory,
    SessionMove,
)
from app.opening_cache import (
    current_evidence_seq,
    list_cached_opening_scores,
    recompute_opening_scores,
)
from app.opening_evidence import overlay_evidence, raw_evidence_inputs_digest
from app.opening_graph import get_opening_graph
from app.opening_score_scheduler import OpeningScoreTrigger
from test_lichess_import import INACCURACY, QUIET, lichess_game
from test_lichess_import_api import URL, USER_ID, now, requested
from test_rating_chain import play_rated, snapshot
from test_session_move_line import _line

# White's third move h3 is the mistake, and Bb5 is better.
MISTAKE = "e4 e5 Nf3 Nc6 h3"
CORRECT = "e4 e5 Nf3 Nc6 Bb5"
BEFORE_MISTAKE = "r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3"
OTHER = "Someone_else"


def game_of(name, number, *, hours_ago=72.0, moves=QUIET, entries=None, **changes) -> dict:
    """A game of the Lichess account ``name``. QUIET has the mistake unless told otherwise."""
    if entries is None:
        entries = {4: INACCURACY} if moves == QUIET else {}
    game = lichess_game(
        moves, entries=entries, ended=now() - timedelta(hours=hours_ago),
        **{"id": f"{name[:4].lower()}{number:04d}", **changes},
    )
    for side in game["players"].values():
        if side["user"]["name"] == "Player_1":
            side["user"] = {"name": name, "id": name.lower()}
    return game


class Player:
    """One user who plays, imports and removes through the API."""

    def __init__(self, client, headers, db, start, user_id):
        self.client, self.headers, self.db = client, headers, db
        self.start, self.user_id = start, user_id

    def post(self, path, **body):
        response = self.client.post(path, json=body, headers=self.headers)
        assert response.status_code in (200, 201), response.text
        return response.json()

    def imports(self, *games, name="Player_1", final=False) -> dict:
        body = self.post(URL, username=name, games=list(games), final=final)
        assert {result["status"] for result in body["results"]} <= {"imported"}
        return body

    def begin(self, *, rated=True) -> str:
        session_id = self.start(user_id=self.user_id)
        self.db.execute(
            update(GameSession)
            .where(GameSession.id == uuid.UUID(session_id)).values(is_rated=rated)
        )
        self.db.commit()
        return session_id

    def upload(self, session_id, moves, *, losses=None, revision=0, target=None):
        rows = _line(*moves.split())
        for ply, (loss, best) in (losses or {}).items():
            rows[ply] |= {"eval_delta": loss, "best_move_san": best}
        rows[-1]["target_blunder_id"] = target
        self.post(f"/api/session/{session_id}/moves", moves=rows, line_revision=revision)

    def record(self, session_id, *, move="h3", loss=80) -> int:
        """The browser reports the mistake at BEFORE_MISTAKE while the game goes on."""
        return self.post(
            "/api/blunder", session_id=session_id, fen=BEFORE_MISTAKE, user_move=move,
            best_move="Bb5", pgn=f"1. e4 e5 2. Nf3 Nc6 3. {move}",
            eval_before=20, eval_after=20 - loss,
        )["blunder_id"]

    def end(self, session_id, moves, *, rated=False, revision=0, **body):
        sans = moves.split()
        pgn = " ".join(
            f"{i // 2 + 1}. {san}" if i % 2 == 0 else san for i, san in enumerate(sans)
        )
        self.post(
            "/api/game/end", session_id=session_id, result="resign", is_rated=rated,
            line_revision=revision, **{"pgn": pgn, **body},
        )

    def play(self, moves, *, losses=None, recorded=False, rated=False, **end) -> str:
        """A whole game. ``recorded``: its mistake at BEFORE_MISTAKE is a target."""
        session_id = self.begin(rated=rated)
        self.upload(session_id, moves, losses=losses)
        if recorded:
            self.record(session_id, move=moves.split()[4])
        self.end(session_id, moves, rated=rated, **end)
        return session_id

    def review(self, blunder_id, *, passed, move="Bb5", loss=0) -> str:
        session_id = self.begin()
        self.post(
            "/api/srs/review", session_id=session_id, blunder_id=blunder_id,
            passed=passed, user_move=move, eval_delta=loss,
        )
        return session_id

    def remove(self, name="Player_1") -> dict:
        response = self.client.delete(f"{URL}/{name}", headers=self.headers)
        assert response.status_code == 200, response.text
        self.db.expire_all()
        return response.json()

    def target(self) -> Blunder | None:
        self.db.expire_all()
        return self.db.query(Blunder).filter_by(user_id=self.user_id).one_or_none()

    def graph(self) -> set[tuple[str, str]]:
        """Every move of the ghost graph as (position before, SAN)."""
        rows = (
            self.db.query(Position.fen_raw, Move.move_san)
            .join(Move, Move.from_position_id == Position.id)
            .filter(Position.user_id == self.user_id)
        )
        return {(fen.split(" ")[0], san) for fen, san in rows}


@pytest.fixture
def new_player(client, auth_headers, db_session, create_game_session):
    def _new_player(user_id):
        headers = auth_headers(user_id=user_id)
        return Player(client, headers, db_session, create_game_session, user_id)
    return _new_player


@pytest.fixture
def player(new_player):
    return new_player(USER_ID)


@pytest.fixture
def recompute():
    with patch("app.opening_score_scheduler.request_recompute") as stub:
        yield stub


def counts(body) -> tuple[int, int, int]:
    return body["removed_games"], body["removed_targets"], body["kept_targets"]


def moves_of(line: str) -> set[tuple[str, str]]:
    return {(row["fen_before"].split(" ")[0], row["move_san"]) for row in _line(*line.split())}


# What goes and what stays


def test_only_the_games_of_the_chosen_account_go(player, new_player, db_session, recompute):
    english, sicilian = "c4 e5 Nc3 Nf6 a3", "e4 c5 Nf3 d6 h3"
    slip = {"eval": -60, "best": "d2d4", "judgment": {"name": "Inaccuracy"}}
    played = player.play("d4 d5 c4 e6")
    player.imports(game_of("Player_1", 1), game_of("Player_1", 2, moves=english))
    player.imports(game_of("Player_1", 3), name="PLAYER_1")
    player.imports(game_of(OTHER, 1, moves=sicilian, entries={4: slip}), name=OTHER)
    new_player(456).imports(game_of("Player_1", 1), final=True)
    player.imports(final=True)
    requested(recompute)
    sequences = [current_evidence_seq(db_session, USER_ID, c) for c in ("white", "black")]

    body = player.remove("pLaYeR_1")
    assert counts(body) == (3, 1, 0)
    assert requested(recompute) == [
        ((USER_ID, color), {"source": OpeningScoreTrigger.LICHESS_REMOVAL})
        for color in ("white", "black")
    ]
    assert [current_evidence_seq(db_session, USER_ID, c) for c in ("white", "black")] == [
        sequence + 1 for sequence in sequences
    ]

    mine = db_session.query(ImportedGame).filter_by(user_id=USER_ID).one()
    assert mine.source_username == OTHER
    assert {row.id for row in db_session.query(GameSession).filter_by(user_id=USER_ID)} == {
        uuid.UUID(played), mine.session_id
    }
    assert {row.session_id for row in db_session.query(SessionMove)} == {
        row.id for row in db_session.query(GameSession)
    }
    assert player.target().source_session_id == mine.session_id
    assert player.graph() == moves_of("d4 d5 c4 e6") | moves_of(sicilian)
    (rated,) = db_session.query(RatingHistory).filter_by(user_id=USER_ID)
    assert rated.game_session_id == mine.session_id
    assert body["rating"] == {
        "rating": rated.rating, "is_provisional": True, "games_played": 1
    }

    # The other user's import of the same account is untouched.
    for model in (GameSession, ImportedGame, Blunder, RatingHistory):
        assert db_session.query(model).filter_by(user_id=456).count() == 1, model


def test_removing_an_import_is_like_never_importing(player, db_session):
    player.play(MISTAKE + " a6 d3", losses={4: (80, "Bb5")}, recorded=True)
    for days, result in ((40, "checkmate_win"), (20, "checkmate_loss"), (1, "draw")):
        play_rated(db_session, now() - timedelta(days=days), 1500, result)

    def state():
        db_session.expire_all()
        graph = get_opening_graph()
        target = player.target()
        return (
            snapshot(db_session),
            player.graph(),
            [
                (raw_evidence_inputs_digest(db_session, USER_ID, color),
                 overlay_evidence(db_session, USER_ID, color, graph).nodes)
                for color in ("white", "black")
            ],
            (target.source_session_id, target.bad_move_san, target.eval_loss_cp),
        )

    before = state()
    imported = [
        game_of("Player_1", 1, hours_ago=24 * 30),
        game_of("Player_1", 2, hours_ago=24 * 10, moves="d4 d5 c4 e6 Nc3", color="black"),
    ]
    player.imports(*imported, final=True)
    during = state()
    assert all(new != old for new, old in zip(during[:3], before[:3]))
    assert counts(player.remove()) == (2, 0, 0)
    assert state() == before

    player.imports(*imported, final=True)
    again = state()
    assert [row[3:] for row in again[0]] == [row[3:] for row in during[0]]
    assert again[1] == during[1]


def test_removing_twice_or_an_unknown_account_changes_nothing(player, db_session):
    play_rated(db_session, now() - timedelta(days=1))
    player.imports(game_of("Player_1", 1), final=True)
    first = player.remove()
    assert counts(first) == (1, 1, 0)
    sequence = current_evidence_seq(db_session, USER_ID, "white")
    for name in ("Player_1", "Nobody"):
        assert player.remove(name) == {**first, "removed_games": 0, "removed_targets": 0}
    assert current_evidence_seq(db_session, USER_ID, "white") == sequence


def test_a_malformed_name_or_no_sign_in_is_refused(client, player, db_session):
    player.imports(game_of("Player_1", 1))
    for name in ("x", "a" * 31, "Player_1%0A", "a%20b"):
        assert client.delete(f"{URL}/{name}", headers=player.headers).status_code == 422
    assert client.delete(f"{URL}/Player_1").status_code == 401
    assert db_session.query(ImportedGame).count() == 1


@pytest.mark.parametrize("step", ["rebuild_rating_chain", "bump_evidence_seq"])
def test_a_failure_leaves_everything_in_place(
    client, player, db_session, recompute, caplog, step
):
    play_rated(db_session, now() - timedelta(days=1))
    player.imports(game_of("Player_1", 1), final=True)
    requested(recompute)
    ratings, graph = snapshot(db_session), player.graph()

    with patch.object(removal, step, side_effect=RuntimeError("late")), caplog.at_level(
        logging.ERROR, logger="app.api.imports"
    ):
        response = client.delete(f"{URL}/Player_1", headers=player.headers)
    assert response.status_code == 500
    logged = [r.exc_info is not None for r in caplog.records if r.name == "app.api.imports"]
    assert logged == [True]
    assert requested(recompute) == []
    assert (snapshot(db_session), player.graph()) == (ratings, graph)
    assert player.target().source_session_id is not None
    assert db_session.query(ImportedGame).count() == 1
    assert counts(player.remove()) == (1, 1, 0)


# Elo and opening scores


def test_the_elo_is_rebuilt_only_if_a_rated_game_goes(player, db_session):
    play_rated(db_session, now() - timedelta(days=9))
    # An old chain can hold values that a replay would change.
    db_session.query(RatingHistory).update({"rating": 1777})
    db_session.commit()
    unrated = game_of("Player_1", 1)
    unrated["players"]["black"] = {"aiLevel": 1}
    player.imports(unrated)
    assert player.remove()["rating"]["rating"] == 1777

    player.imports(game_of("Player_1", 2), final=True)
    assert player.remove()["rating"]["rating"] != 1777


def test_after_the_last_game_there_is_no_elo_and_no_score(player, db_session):
    player.imports(game_of("Player_1", 1), final=True)
    recompute_opening_scores(db_session, USER_ID, "white")
    assert list_cached_opening_scores(db_session, USER_ID, "white")[1]

    body = player.remove()
    assert (counts(body), body["rating"]) == ((1, 1, 0), None)
    recompute_opening_scores(db_session, USER_ID, "white")
    assert not list_cached_opening_scores(db_session, USER_ID, "white")[1]


# Targets that another game shares


def test_a_target_that_was_never_met_or_only_passed_goes(player, db_session):
    player.imports(game_of("Player_1", 1))
    player.review(player.target().id, passed=True)
    assert db_session.query(BlunderReview).count() == 1
    assert counts(player.remove()) == (1, 1, 0)
    for model in (Blunder, BlunderReview, BlunderOpportunitySummary):
        assert db_session.query(model).count() == 0, model


def test_a_target_stays_with_the_game_that_failed_a_review(player, db_session):
    player.imports(game_of("Player_1", 1))
    target = player.target()
    player.review(target.id, passed=True)
    failed = player.review(target.id, passed=False, move="a3", loss=70)
    player.review(target.id, passed=False, move="h4", loss=90)
    player.review(target.id, passed=True)
    kept = (target.id, target.created_at)

    assert counts(player.remove()) == (1, 0, 1)
    target = player.target()
    assert (target.id, target.created_at) == kept
    assert target.source_session_id == uuid.UUID(failed)
    assert (target.bad_move_san, target.eval_loss_cp, target.best_move_san) == ("a3", 70, "Bb5")
    assert target.pass_streak == 1
    assert db_session.query(BlunderReview).count() == 4


def test_a_target_stays_with_a_played_game_that_recorded_it(player):
    player.imports(game_of("Player_1", 1))
    first = player.play("e4 e5 Nf3 Nc6 a3", losses={4: (75, "d4")}, recorded=True)
    player.play(MISTAKE, losses={4: (200, "Bc4")}, recorded=True)
    assert player.target().bad_move_san == "h3"

    assert counts(player.remove()) == (1, 0, 1)
    target = player.target()
    assert target.source_session_id == uuid.UUID(first)
    assert (target.bad_move_san, target.eval_loss_cp, target.best_move_san) == ("a3", 75, "d4")


def test_a_target_stays_with_a_game_of_another_account(player, db_session):
    player.imports(game_of("Player_1", 1))
    slip = {**INACCURACY, "eval": -90, "best": "d2d4", "variation": "d4 exd4"}
    player.imports(game_of(OTHER, 1, entries={4: slip}), name=OTHER)

    assert counts(player.remove()) == (1, 0, 1)
    target, game = player.target(), db_session.query(ImportedGame).one()
    assert (game.source_username, target.source_session_id) == (OTHER, game.session_id)
    assert (target.bad_move_san, target.eval_loss_cp, target.best_move_san) == ("h3", 110, "d4")
    assert counts(player.remove(OTHER)) == (1, 1, 0)


# The recording game no longer has the mistake: the player took it back.


def take_back(player) -> str:
    """Record the mistake in an unrated game, take it back and play the right move."""
    session_id = player.begin(rated=False)
    player.upload(session_id, MISTAKE, losses={4: (80, "Bb5")})
    player.record(session_id)
    player.post(f"/api/session/{session_id}/moves/truncate", line_revision=0, after_ply=4)
    line = CORRECT + " a6"
    player.upload(session_id, line, losses={4: (3, "Bb5")}, revision=1)
    player.end(session_id, line, revision=1)
    return session_id


def mistake_of(target) -> tuple:
    return str(target.source_session_id), target.bad_move_san, target.eval_loss_cp


def test_a_taken_back_mistake_keeps_the_old_values(player):
    player.imports(game_of("Player_1", 1))
    game = take_back(player)
    assert counts(player.remove()) == (1, 0, 1)
    assert mistake_of(player.target()) == (game, "h3", 60)


def test_a_taken_back_mistake_yields_to_a_failed_review(player):
    player.imports(game_of("Player_1", 1))
    take_back(player)
    failed = player.review(player.target().id, passed=False, move="a3", loss=70)
    assert counts(player.remove()) == (1, 0, 1)
    assert mistake_of(player.target()) == (failed, "a3", 70)


@pytest.mark.parametrize("loss, taken", [(50, True), (49, False), (None, False)])
def test_a_later_game_supplies_the_mistake_if_the_loss_is_large_enough(
    player, loss, taken
):
    player.imports(game_of("Player_1", 1))
    first = take_back(player)
    later = player.play("e4 e5 Nf3 Nc6 a3", losses={4: (loss, None)}, recorded=True)
    assert counts(player.remove()) == (1, 0, 1)
    # Without a best move of its own, the known one stays.
    assert player.target().best_move_san == "Bb5"
    assert mistake_of(player.target()) == (
        (later, "a3", 50) if taken else (first, "h3", 60)
    )


# Rows that point at a removed target


def test_a_played_game_survives_the_target_it_was_steered_at(player, db_session):
    player.imports(game_of("Player_1", 1))
    target_id = player.target().id
    session_id = player.begin()
    before_reply = _line(*"e4 e5 Nf3 Nc6".split())[3]["fen_before"]
    served = player.post(
        "/api/game/next-opponent-move", session_id=session_id, fen=before_reply,
        moves=["e2e4", "e7e5", "g1f3"],
    )
    assert (served["move"]["san"], served["target_blunder_id"]) == ("Nc6", target_id)
    player.upload(session_id, "e4 e5 Nf3 Nc6", target=target_id)
    player.upload(session_id, CORRECT)
    assert db_session.query(OpponentTargetFact).count() == 1
    assert db_session.query(BlunderOpportunityEvent).count() == 1

    assert counts(player.remove()) == (1, 1, 0)
    assert db_session.query(OpponentDecision).one().target_blunder_id is None
    for model in (OpponentTargetFact, BlunderOpportunityEvent, BlunderOpportunitySummary):
        assert db_session.query(model).count() == 0, model
    rows = db_session.query(SessionMove).order_by(SessionMove.id).all()
    assert [row.move_san for row in rows] == CORRECT.split()
    assert {row.target_blunder_id for row in rows} == {None}

    # The browser still names the target it was given.
    line = CORRECT + " a6"
    player.upload(session_id, line, target=target_id)
    player.end(session_id, line)
    assert db_session.query(SessionMove).count() == 6
    assert db_session.execute(text("PRAGMA foreign_key_check")).all() == []


# Ghost graph


def ghost_reaches(player, target_id: int) -> bool:
    before_reply = _line(*"e4 e5 Nf3 Nc6".split())[3]["fen_before"]
    pick = find_ghost_move(player.db, USER_ID, before_reply, "white")
    return pick.blunder_id == target_id


def own_target(player) -> int:
    """A target of a played game, on moves that the import shares."""
    player.play(MISTAKE, losses={4: (80, "Bb5")}, recorded=True)
    target = player.target()
    target.created_at = now() - timedelta(days=2)
    player.db.commit()
    return target.id


def test_moves_that_a_remaining_game_contains_stay(player):
    # The other account's game has 1...e5 2.Nf3 too late for its part of the graph.
    late = "a3 a6 b3 b6 c3 c6 d3 d6 e3 e6 f3 f6 g3 g6 h3 h6 a4 a5 b4 axb4 cxb4 b5"
    early = "a3 a6 b3 b6 c3 c6 d3 d6 e3 e6 f3 f6 g3 g6 h3 h6 a4 a5 b4 axb4"
    player.imports(game_of("Player_1", 1))
    player.imports(game_of(OTHER, 1, moves=late), name=OTHER)
    player.play("e4 e5 Nc3")
    assert counts(player.remove()) == (1, 1, 0)
    assert player.graph() == moves_of("e4 e5 Nc3") | moves_of(early)


def test_a_move_beyond_the_tenth_of_another_import_does_not_count(player):
    # Knights go out and back, so the other game plays 1.e4 on its eleventh move.
    wait = " ".join(["Nf3 Nf6 Ng1 Ng8"] * 5)
    player.imports(game_of("Player_1", 1, moves="e4 e5"))
    player.imports(game_of(OTHER, 1, moves=wait + " e4 e5"), name=OTHER)
    player.remove()
    assert player.graph() == moves_of("Nf3 Nf6 Ng1 Ng8")

    # A played game teaches the graph all its moves, so there it does count.
    player.play(wait + " e4 e5")
    player.imports(game_of("Player_1", 1, moves="e4 e5"))
    player.remove()
    assert player.graph() == moves_of("Nf3 Nf6 Ng1 Ng8") | moves_of("e4 e5")


def test_older_games_without_a_position_before_keep_their_moves(player, db_session):
    target_id = own_target(player)
    player.imports(game_of("Player_1", 1))
    own = db_session.query(GameSession.id).filter_by(source="ghostreplay").scalar()
    rows = db_session.query(SessionMove).filter_by(session_id=own)
    rows.update({"fen_before": None})
    db_session.query(GameSession).filter_by(id=own).update({"pgn": None})
    db_session.commit()
    player.remove()
    assert player.graph() == moves_of(MISTAKE)
    assert ghost_reaches(player, target_id)

    # Without White's second move, the position before 2...Nc6 cannot be known. A move
    # with that name to the same position is kept.
    player.imports(game_of("Player_1", 1))
    rows.filter_by(move_number=2, color="white").delete()
    db_session.commit()
    player.remove()
    assert player.graph() == moves_of(MISTAKE) - {(
        _line(*"e4 e5 Nf3".split())[2]["fen_before"].split(" ")[0], "Nf3"
    )}


def test_a_game_that_lost_its_move_rows_keeps_its_moves(player, db_session):
    """A takeback that the server never confirmed deletes every row of the game."""
    session_id = player.begin(rated=False)
    player.upload(session_id, MISTAKE, losses={4: (80, "Bb5")})
    target_id = player.record(session_id)
    player.end(session_id, MISTAKE, discard_move_evidence=True)
    assert db_session.query(SessionMove).count() == 0
    target = player.target()
    target.created_at = now() - timedelta(days=2)
    db_session.commit()

    player.imports(game_of("Player_1", 1))
    assert counts(player.remove()) == (1, 0, 0)
    assert player.graph() == moves_of(MISTAKE)
    assert ghost_reaches(player, target_id)


def test_a_game_with_a_gap_in_its_rows_keeps_its_moves(player, db_session):
    player.play(QUIET)
    db_session.query(SessionMove).filter_by(move_number=2, color="white").delete()
    db_session.commit()
    player.imports(game_of("Player_1", 1))
    player.remove()
    assert player.graph() == moves_of(QUIET)


@pytest.mark.parametrize("pgn", ["", "not a game", "1. e4 e5 2. Ke7", "x" * 40_000])
def test_an_unusable_pgn_does_not_stop_the_removal(player, db_session, pgn):
    session_id = player.play(MISTAKE)
    db_session.query(SessionMove).delete()
    db_session.query(GameSession).filter_by(id=uuid.UUID(session_id)).update({"pgn": pgn})
    db_session.commit()
    # A FEN that cannot be read must not stop it either.
    other = player.play("e4 e5")
    db_session.query(SessionMove).filter_by(session_id=uuid.UUID(other), color="black").update(
        {"fen_before": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR nonsense"}
    )
    db_session.commit()
    player.imports(game_of("Player_1", 1))
    assert counts(player.remove()) == (1, 1, 0)
    assert player.graph() == moves_of("e4 e5")


def test_positions_stay_and_are_used_again(player, db_session):
    player.imports(game_of("Player_1", 1))
    positions = {row.id for row in db_session.query(Position)}
    player.remove()
    assert player.graph() == set()
    player.imports(game_of("Player_1", 1))
    assert {row.id for row in db_session.query(Position)} == positions
    assert db_session.query(Position).filter_by(fen_hash=fen_hash(BEFORE_MISTAKE)).count() == 1


def test_the_rating_helper_is_shared(player):
    """Import and removal report the same Elo for the same games."""
    player.imports(game_of(OTHER, 1), name=OTHER, final=True)
    alone = player.imports(name=OTHER, final=True)["rating"]
    player.imports(game_of("Player_1", 1, hours_ago=10), final=True)
    assert player.remove()["rating"] == alone
    assert imports_api._current_rating(player.db, USER_ID).model_dump() == alone
