"""Remove the games imported from one Lichess account, and what they created.

With the games go the targets they created, the moves they taught the ghost graph and
their part in the Elo. A target stays when a remaining game is on record with the same
mistake, and a move stays when a remaining game contains it. Positions always stay:
without moves they do nothing, and a new import uses them again.

Everything happens in one transaction that the caller commits, because an Elo without its
games, or games without their Elo, must never be visible.

Lock order: the user's graph lock, the users row, the user's retention state, the targets,
and last the evidence counters. Other writers take the same locks in the same order.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import groupby

import chess
from sqlalchemy import Select, delete, func, or_, select, tuple_, update
from sqlalchemy.orm import Session

from app.api.session import IMPORTED_GRAPH_MAX_FULL_MOVES
from app.centipawn_loss import RECORDABLE_FAILURE_THRESHOLD_CP
from app.fen import fen_hash
from app.graph_write_lock import acquire_graph_write_lock
from app.models import (
    Blunder,
    BlunderReview,
    GameSession,
    ImportedGame,
    Move,
    OpponentDecision,
    OpponentTargetFact,
    Position,
    RatingHistory,
    SessionMove,
    User,
    UserOpportunityRetentionState,
)
from app.opening_cache import bump_evidence_seq
from app.opportunity_store import ensure_retention_state
from app.ply_coordinates import ply_after
from app.rating_chain import rebuild_rating_chain
from app.row_locks import for_no_key_update
from app.session_contracts import LICHESS_SESSION_SOURCE, PLAYED_SESSION_SOURCE
from app.terminal_pgn import MAX_TERMINAL_PGN_BYTES, bounded_replay_pgn_mainline

# Bounds the parameters and the run time of one statement.
_BATCH = 500
# Every move an import can have taught the graph lies within these plies.
_GRAPH_PLIES = frozenset(range(1, 2 * IMPORTED_GRAPH_MAX_FULL_MOVES + 1))


@dataclass(frozen=True, slots=True)
class Removal:
    games: int = 0
    targets_removed: int = 0
    targets_kept: int = 0


def remove_imported_games(db: Session, *, user_id: int, username: str) -> Removal:
    """Remove every game imported from ``username``, in any spelling of its case.

    The caller commits, and rolls back if this raises.
    """
    _lock_user(db, user_id)
    games = select(ImportedGame.session_id).where(
        ImportedGame.user_id == user_id,
        ImportedGame.source == LICHESS_SESSION_SOURCE,
        func.lower(ImportedGame.source_username) == username.lower(),
    )
    session_ids = list(db.execute(games).scalars())
    if not session_ids:
        return Removal()

    # A review on its way finishes first, and is then seen below.
    targets = (
        db.query(Blunder)
        .filter(Blunder.user_id == user_id, Blunder.source_session_id.in_(games))
        .order_by(Blunder.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    kept = _keep_shared_targets(db, user_id, targets, games)
    _delete_targets(db, [target.id for target in targets if target.id not in kept])
    _delete_unshared_moves(db, user_id, games)

    rated = 0
    for ids in _batches(session_ids):
        rated += _delete(db, RatingHistory, RatingHistory.game_session_id.in_(ids))
        _delete(db, GameSession, GameSession.id.in_(ids))
    if rated:
        rebuild_rating_chain(db, user_id)
    for color in ("white", "black"):
        bump_evidence_seq(db, user_id, color)
    return Removal(
        games=len(session_ids),
        targets_removed=len(targets) - len(kept),
        targets_kept=len(kept),
    )


def _lock_user(db: Session, user_id: int) -> None:
    """Keep out imports, recordings, game ends, targeted opponent moves and the fold."""
    acquire_graph_write_lock(
        db, user_id=user_id, dialect_name=db.bind.dialect.name if db.bind else ""
    )
    user = for_no_key_update(db.query(User.id).filter(User.id == user_id)).one_or_none()
    if user is None:
        raise RuntimeError("User record not found")
    # A targeted opponent move and the fold lock this row, so it has to exist.
    ensure_retention_state(db, user_id)
    for_no_key_update(
        db.query(UserOpportunityRetentionState.user_id).filter(
            UserOpportunityRetentionState.user_id == user_id
        )
    ).one()


def _batches(items: Sequence) -> Iterator[Sequence]:
    for start in range(0, len(items), _BATCH):
        yield items[start : start + _BATCH]


def _delete(db: Session, model: type, *where) -> int:
    return db.execute(
        delete(model).where(*where).execution_options(synchronize_session=False)
    ).rowcount


# Targets


def _keep_shared_targets(
    db: Session, user_id: int, targets: list[Blunder], removed: Select
) -> set[int]:
    """Give each target that a remaining game shares to that game. Returns their ids.

    A game shares a target if it recorded it or holds a failed review of it. The target
    then takes over that game's mistake, so nothing of the import is left in it.
    """
    by_id = {target.id: target for target in targets}
    if not by_id:
        return set()
    recorded: dict[int, list[uuid.UUID]] = defaultdict(list)
    for session_id, target_id in db.execute(
        select(GameSession.id, GameSession.recorded_blunder_id)
        .where(
            GameSession.user_id == user_id,
            GameSession.recorded_blunder_id.is_not(None),
            GameSession.id.not_in(removed),
        )
        .order_by(GameSession.started_at, GameSession.id)
    ):
        if target_id in by_id:
            recorded[target_id].append(session_id)
    failed: dict[int, BlunderReview] = {}
    for review in db.execute(
        select(BlunderReview)
        .join(Blunder, Blunder.id == BlunderReview.blunder_id)
        .where(
            Blunder.source_session_id.in_(removed),
            BlunderReview.passed.is_(False),
            BlunderReview.session_id.not_in(removed),
        )
        .order_by(BlunderReview.reviewed_at, BlunderReview.id)
    ).scalars():
        failed.setdefault(review.blunder_id, review)

    kept = recorded.keys() | failed.keys()
    mistakes = _recorded_mistakes(db, {id_: recorded[id_] for id_ in kept if id_ in recorded})
    for target_id in kept:
        target = by_id[target_id]
        if target_id in mistakes:
            target.source_session_id, move = mistakes[target_id]
            target.bad_move_san = move.san
            target.eval_loss_cp = move.eval_delta
            target.best_move_san = move.best_move_san or target.best_move_san
        elif target_id in failed:
            review = failed[target_id]
            target.source_session_id = review.session_id
            target.bad_move_san = review.move_played_san
            target.eval_loss_cp = review.eval_delta_cp
        else:
            target.source_session_id = recorded[target_id][0]
    db.flush()
    return set(kept)


def _recorded_mistakes(
    db: Session, recorded: dict[int, list[uuid.UUID]]
) -> dict[int, tuple[uuid.UUID, StoredMove]]:
    """The first game of each target's list that still has the mistake, and its move.

    Not every game does: in an unrated game the player can take the move back and play
    the right one, while the target stays recorded. So a small or unknown loss is no
    mistake.
    """
    session_ids = sorted({id_ for ids in recorded.values() for id_ in ids})
    games: dict[uuid.UUID, list[StoredMove]] = {}
    for ids in _batches(session_ids):
        games.update(_stored_games(db, SessionMove.session_id.in_(ids)))
    positions = {
        target_id: (_placement(fen), hashed)
        for ids in _batches(list(recorded))
        for target_id, fen, hashed in db.execute(
            select(Blunder.id, Position.fen_raw, Position.fen_hash)
            .join(Position, Position.id == Blunder.position_id)
            .where(Blunder.id.in_(ids))
        )
    }

    def is_mistake(move: StoredMove, placement: str, hashed: str) -> bool:
        return (
            move.eval_delta is not None
            and move.eval_delta >= RECORDABLE_FAILURE_THRESHOLD_CP
            and move.before is not None
            and _placement(move.before) == placement
            and _hash_or_none(move.before) == hashed
        )

    found = {}
    for target_id, ids in recorded.items():
        for session_id in ids:
            move = next(
                (m for m in games.get(session_id, ()) if is_mistake(m, *positions[target_id])),
                None,
            )
            if move is not None:
                found[target_id] = (session_id, move)
                break
    return found


def _delete_targets(db: Session, target_ids: list[int]) -> None:
    """Reviews, practice events and summaries go with their target by cascade."""
    for ids in _batches(target_ids):
        for model in (SessionMove, OpponentDecision):
            db.execute(
                update(model)
                .where(model.target_blunder_id.in_(ids))
                .values(target_blunder_id=None)
                .execution_options(synchronize_session=False)
            )
        _delete(db, OpponentTargetFact, OpponentTargetFact.blunder_id.in_(ids))
        _delete(db, Blunder, Blunder.id.in_(ids))


# Ghost graph


def _delete_unshared_moves(db: Session, user_id: int, removed: Select) -> None:
    """Delete the graph moves of the removed games that no remaining game contains."""
    in_graph = or_(
        # app.api.session.graph_moves_for_source as a condition.
        GameSession.source == PLAYED_SESSION_SOURCE,
        SessionMove.move_number <= IMPORTED_GRAPH_MAX_FULL_MOVES,
    )
    candidates = _Candidates()
    for before, san, after in db.execute(
        select(SessionMove.fen_before, SessionMove.move_san, SessionMove.fen_after)
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .where(SessionMove.session_id.in_(removed), in_graph)
        .distinct()
    ):
        candidates.add(before, san, after)

    remaining = (GameSession.user_id == user_id, GameSession.id.not_in(removed))
    complete = set()
    for session_id, moves in _stored_games(db, in_graph, *remaining):
        if _GRAPH_PLIES <= {move.ply for move in moves}:
            complete.add(session_id)
        for move in moves:
            candidates.keep(move.before, move.san, move.after)
    # The stored moves of a game can have gaps, or be gone after a takeback that the server
    # never confirmed. Its PGN still has them. An import's moves are always complete.
    incomplete = [
        session_id
        for session_id in db.execute(
            select(GameSession.id).where(
                *remaining,
                GameSession.source == PLAYED_SESSION_SOURCE,
                func.length(GameSession.pgn).between(1, MAX_TERMINAL_PGN_BYTES),
            )
        ).scalars()
        if session_id not in complete
    ]
    for ids in _batches(incomplete):
        for pgn in db.execute(select(GameSession.pgn).where(GameSession.id.in_(ids))).scalars():
            for record in bounded_replay_pgn_mainline(pgn) or ():
                candidates.keep(record.fen_before, record.san, record.fen_after)

    unshared = sorted(candidates.left)
    position_ids: dict[str, int] = {}
    for hashes in _batches(sorted({hashed for hashed, _san in unshared})):
        for hashed, position_id in db.execute(
            select(Position.fen_hash, Position.id).where(
                Position.user_id == user_id, Position.fen_hash.in_(hashes)
            )
        ):
            position_ids[hashed] = position_id
    edges = [(position_ids[h], san) for h, san in unshared if h in position_ids]
    for batch in _batches(edges):
        _delete(db, Move, tuple_(Move.from_position_id, Move.move_san).in_(batch))


class _Candidates:
    """Graph moves to delete, as (hash of the position before, SAN).

    Hashing a position is slow, so games are compared by piece placement first.
    """

    def __init__(self) -> None:
        self.left: set[tuple[str, str]] = set()
        self._by_start: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._by_end: dict[tuple[str, str], set[str]] = defaultdict(set)

    def add(self, before: str, san: str, after: str) -> None:
        hashed = fen_hash(before)
        self.left.add((hashed, san))
        self._by_start[_placement(before), san].add(hashed)
        self._by_end[_placement(after), san].add(hashed)

    def keep(self, before: str | None, san: str, after: str) -> None:
        """A remaining game has this move. In doubt about its position, keep them all."""
        if before is None:
            hashes = self._by_end.get((_placement(after), san))
        else:
            hashes = self._by_start.get((_placement(before), san))
            if hashes and (hashed := _hash_or_none(before)) is not None:
                hashes = {hashed}
        self.left.difference_update((hashed, san) for hashed in hashes or ())


# Stored moves


@dataclass(frozen=True, slots=True)
class StoredMove:
    ply: int
    san: str
    #: None if it is unknown: rows older than fen_before, after a missing move.
    before: str | None
    after: str
    eval_delta: int | None
    best_move_san: str | None


def _stored_games(db: Session, *where) -> Iterator[tuple[uuid.UUID, list[StoredMove]]]:
    """Each matching game with its stored moves in order."""
    rows = db.execute(
        select(
            SessionMove.session_id,
            SessionMove.move_number,
            SessionMove.color,
            SessionMove.move_san,
            SessionMove.fen_before,
            SessionMove.fen_after,
            SessionMove.eval_delta,
            SessionMove.best_move_san,
        )
        .join(GameSession, GameSession.id == SessionMove.session_id)
        .where(*where)
        .order_by(SessionMove.session_id)
    )
    for session_id, moves in groupby(rows, key=lambda row: row.session_id):
        yield session_id, _in_order(moves)


def _in_order(rows: Iterable) -> list[StoredMove]:
    by_ply = {ply_after(row.move_number, row.color): row for row in rows}
    moves = []
    for ply, row in sorted(by_ply.items()):
        before = row.fen_before
        if before is None and ply == 1:
            before = chess.STARTING_FEN
        elif before is None and ply - 1 in by_ply:
            before = by_ply[ply - 1].fen_after
        moves.append(StoredMove(
            ply, row.move_san, before, row.fen_after, row.eval_delta, row.best_move_san
        ))
    return moves


def _placement(fen: str) -> str:
    return fen.split(" ", 1)[0]


def _hash_or_none(fen: str) -> str | None:
    """None for a FEN that cannot be read; a browser sent it."""
    try:
        return fen_hash(fen)
    except (IndexError, ValueError):
        return None
