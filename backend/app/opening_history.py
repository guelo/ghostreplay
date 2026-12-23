"""One user's combined opening evidence, kept in memory between score runs (g-6qwoj).

``opening_evidence`` rebuilds a (user, colour)'s whole evidence overlay from every past
game each time a score is needed, although normally one game was added. This module
keeps the combined result and updates only what changed. The scoped delta lane uses it;
the whole-graph recompute stays on the full rebuild, which makes it an independent
check (see ``OpeningHistoryStore.check_against_full``).

How one build works
-------------------
1. CHECK every eligible game with one grouped query. This is never skipped: no counter
   names the changed game, and some writers bypass the counters altogether.
2. LOAD only new or changed games and drop removed ones, marking every position those
   games touch.
3. RE-READ shared analysis for every candidate move, marking positions whose move
   quality changed.
4. RE-TOTAL the marked positions from scratch, in sorted session order. Nothing is ever
   subtracted, so the float sums are bit-identical to a full rebuild's.
5. ASSEMBLE an overlay by walking from the in-book positions through the book exits.

This is sound because a position's totals depend only on the moves played FROM that
position. Reachability is the one dependency between positions, so step 5 recomputes it
every time.

Rules this module must keep
---------------------------
- A game's key and its value describe one database snapshot. READ COMMITTED lets a game
  change between statements, and a key paired with later content would be served as
  current whenever the game's rows returned to that key.
- Totals handed out in an overlay are never mutated. Re-totalling builds new objects, and
  ``_SharedEvidence`` copies an entry the first time a consumer asks for it.
- A failed update discards the history. The next build loads it again.

Single-process assumption: as for the lane and the schedulers, one worker and one
replica are load-bearing. A second process would hold its own correct copy, but the
check below would then cover only the copy in the process running the recompute.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache, partial
from typing import Callable, NamedTuple

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import app.game_phase as game_phase
import app.opening_evidence as oe
import app.opening_quality as opening_quality
from app.opening_graph import OpeningGraph

logger = logging.getLogger(__name__)

Key = tuple[int, str]

OPENING_HISTORY_ENV = "OPENING_SCORE_HISTORY_ENABLED"

# Total moves held across all histories. A move held here costs roughly what it costs in
# the replay cache, so this matches that cache's budget.
HISTORY_MAX_ROWS = 120_000

# Above this many changed games, one unfiltered statement beats a long id list.
_LOAD_BY_ID_MAX_GAMES = 500


def _read_history_switch() -> bool:
    """Read the off switch once at process import. On by default; invalid means off."""
    raw = os.getenv(OPENING_HISTORY_ENV)
    if raw is None:
        return True
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized not in {"0", "false", "no", "off"}:
        logger.error(
            "%s=%r is invalid; the in-memory opening history is off",
            OPENING_HISTORY_ENV,
            raw,
        )
    return False


# ---------------------------------------------------------------------------
# Game keys.
#
# On PostgreSQL a game's key is its row count, two independently seeded 64-bit hash sums
# over its rows, and the game_sessions values the replay reads. It needs no sort: (session,
# move number, colour) is unique and each row's own text carries both, so row order adds
# nothing. It is roughly twice as fast as the replay cache's md5(string_agg(...)) digest.
#
# These keys live only in this process. ``opening_session_replay_cache`` keeps its digest,
# so no stored row is converted, a rollback finds the cache intact, and nothing depends on
# hashtextextended being stable across PostgreSQL versions.
#
# Other dialects (the SQLite test suite) have no such hash and use that digest as the key.
# ---------------------------------------------------------------------------

_ROW_HASHES_SQL = tuple(
    f"hashtextextended({oe._SESSION_DIGEST_BODY_SQL}, {seed})" for seed in (0, 1)
)


def _replace_once(sql: str, old: str, new: str) -> str:
    """Derive one statement from another, or fail loudly if its text has moved."""
    if sql.count(old) != 1:
        raise RuntimeError(f"expected exactly one {old!r} in the statement to extend")
    return sql.replace(old, new)


@lru_cache(maxsize=8)
def _check_sql(dialect: str) -> str:
    """STEP 1: one small row per eligible game."""
    if dialect != "postgresql":
        return oe._probe_sql(dialect)
    pgn = oe._body_fold(dialect)[0].format(
        body="CASE WHEN gs.pgn IS NULL THEN '~' ELSE 'V|' || gs.pgn END"
    )
    # Grouping before the second join keeps the PGN and the other per-game values out of
    # the aggregate, where they would be carried once per move.
    return f"""
    SELECT m.sid, m.row_count, m.h0, m.h1,
           gs.started_at AS session_ts,
           {pgn} AS session_pgn_body,
           CAST(gs.terminal_line_reconciled AS INTEGER) AS terminal_line_reconciled
    FROM (
        SELECT sm.session_id AS sid,
               count(*) AS row_count,
               CAST(sum({_ROW_HASHES_SQL[0]}) AS TEXT) AS h0,
               CAST(sum({_ROW_HASHES_SQL[1]}) AS TEXT) AS h1
        FROM session_moves sm
        JOIN game_sessions gs ON gs.id = sm.session_id
        WHERE {oe._EVIDENCE_MOVES_WHERE_SQL}
        GROUP BY sm.session_id
    ) m
    JOIN game_sessions gs ON gs.id = m.sid
"""


@lru_cache(maxsize=8)
def _load_probe_sql(dialect: str, by_id: bool) -> str:
    """STEP 2: the replay-cache digest AND this module's key, from one statement."""
    sql = oe._probe_sql(dialect)
    if dialect == "postgresql":
        sql = _replace_once(
            sql,
            "count(*) AS row_count,",
            "count(*) AS row_count,"
            f" CAST(sum({_ROW_HASHES_SQL[0]}) AS TEXT) AS h0,"
            f" CAST(sum({_ROW_HASHES_SQL[1]}) AS TEXT) AS h1,",
        )
    if by_id:
        sql = _replace_once(
            sql,
            "GROUP BY sm.session_id",
            "AND sm.session_id IN :sids GROUP BY sm.session_id",
        )
    return sql


@lru_cache(maxsize=8)
def _rows_sql(dialect: str) -> str:
    """STEP 2: raw rows, each with the hashes its game's key sums."""
    if dialect != "postgresql":
        return oe._SESSION_ROWS_SQL
    return _replace_once(
        oe._SESSION_ROWS_SQL,
        "SELECT sm.id,",
        f"SELECT {_ROW_HASHES_SQL[0]} AS h0, {_ROW_HASHES_SQL[1]} AS h1, sm.id,",
    )


def _probed_key(dialect: str, row) -> tuple:
    """The key described by one ``_check_sql`` or ``_load_probe_sql`` row."""
    if dialect != "postgresql":
        return (oe._expected_hash(row),)
    return (
        row.row_count,
        row.h0,
        row.h1,
        oe._digest_ts(row.session_ts),
        row.session_pgn_body,
        int(bool(row.terminal_line_reconciled)),
    )


def _fetched_key(dialect: str, rows: list) -> tuple:
    """The key of exactly these ``_rows_sql`` rows, all from one game."""
    fold = oe._body_fold(dialect)[1]
    first = rows[0]
    pgn_body = fold(oe._session_pgn_body(first.session_pgn))
    if dialect != "postgresql":
        return (
            oe._session_digest(
                len(rows),
                fold(oe._session_digest_body(rows)),
                first.session_ts,
                pgn_body,
                first.terminal_line_reconciled,
            ),
        )
    return (
        len(rows),
        str(sum(int(row.h0) for row in rows)),
        str(sum(int(row.h1) for row in rows)),
        oe._digest_ts(first.session_ts),
        pgn_body,
        int(bool(first.terminal_line_reconciled)),
    )


# ---------------------------------------------------------------------------
# Sharing totals with overlays.
# ---------------------------------------------------------------------------

_MISSING = object()


class _SharedEvidence(dict):
    """An overlay's nodes or edges, backed by totals the history still owns.

    A keyed read copies the entry on first access, because the evidence builders mutate
    what a keyed read returns (``_get_or_create_node`` / ``_get_or_create_edge``).
    Iteration hands out the shared objects without copying, and callers must treat them
    as read-only.
    """

    __slots__ = ("_owned",)

    def __init__(self, entries: dict) -> None:
        super().__init__(entries)
        self._owned: set = set()

    def _own(self, key, value):
        if key not in self._owned:
            value = replace(value, session_ids=set(value.session_ids))
            if isinstance(value, oe.NodeEvidence):
                value.episodes = dict(value.episodes)
            super().__setitem__(key, value)
            self._owned.add(key)
        return value

    def __getitem__(self, key):
        return self._own(key, super().__getitem__(key))

    def get(self, key, default=None):
        value = super().get(key, _MISSING)
        return default if value is _MISSING else self._own(key, value)

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        self[key] = default
        return default

    def __setitem__(self, key, value) -> None:
        self._owned.add(key)
        super().__setitem__(key, value)


# ---------------------------------------------------------------------------
# One (user, colour)'s history.
# ---------------------------------------------------------------------------


class _Candidate(NamedTuple):
    """A user move whose quality shared analysis may upgrade, and its own quality."""

    move: oe._MoveRow
    quality: float | None
    quality_source: str | None
    side_to_move: str


@dataclass(slots=True)
class _QualitySlot:
    """The part of a ``_MoveRow`` that ``_apply_cache_fallbacks`` reads and writes."""

    eval_delta: int | None
    quality: float | None
    quality_source: str | None


@dataclass(slots=True)
class _Game:
    key: tuple
    excluded: bool
    phase_sample: oe.PhaseSample | None
    moves: list[oe._MoveRow]
    candidates: list[_Candidate]


@dataclass(slots=True)
class _Position:
    """Every recorded move played from one position, and the totals they add up to."""

    in_book: bool
    moves: dict[str, list[oe._MoveRow]] = field(default_factory=dict)
    node: oe.NodeEvidence | None = None
    edges: dict[tuple[str, str], oe.EdgeEvidence] = field(default_factory=dict)
    # Where a move left the book. From an off-book position that is every child.
    exits: tuple[str, ...] = ()
    sources: Counter[str] = field(default_factory=Counter)


def _ms(start: float, end: float) -> float:
    return round((end - start) * 1000.0, 3)


def _replay_versions() -> tuple:
    """Everything besides the graph that a held total depends on and no key carries."""
    return (
        game_phase.DIVIDER_VERSION,
        oe.OPENING_EVIDENCE_INPUTS_VERSION,
        opening_quality.QUALITY_VERSION,
        opening_quality.TAU_WC,
        opening_quality.TAU_CP,
    )


class _History:
    """Not thread-safe: ``OpeningHistoryStore`` serializes access per (user, colour)."""

    def __init__(self, graph: OpeningGraph, player_color: str) -> None:
        self._graph = graph
        self._player_color = player_color
        self._versions = _replay_versions()
        self._games: dict[str, _Game] = {}
        self._positions: dict[str, _Position] = {}
        self._touched: set[str] = set()
        self.row_count = 0

    def is_current(self, graph: OpeningGraph) -> bool:
        return self._graph is graph and self._versions == _replay_versions()

    def build(
        self, db: Session, user_id: int, overlay: oe.EvidenceOverlay, *, mode: str
    ) -> None:
        """Bring the history up to date and fill ``overlay`` from it.

        ``overlay`` is written only at the end, so a failure leaves it empty.
        """
        started = time.perf_counter()
        dialect = db.get_bind().dialect.name
        params = {"user_id": user_id, "player_color": self._player_color}

        changed: list[str] | None = None
        gone: list[str] = []
        current_count = 0
        if self._games:
            current = {
                str(row.sid): _probed_key(dialect, row)
                for row in db.execute(text(_check_sql(dialect)), params)
            }
            current_count = len(current)
            gone = [sid for sid in self._games if sid not in current]
            changed = [
                sid
                for sid, key in current.items()
                if (game := self._games.get(sid)) is None or game.key != key
            ]
        checked = time.perf_counter()

        for sid in gone:
            self._drop(sid)
        stats = oe.ReplayCacheStats(build_count=1)
        if changed is None or changed:
            stats = self._load(db, user_id, dialect, params, changed)
        loaded = time.perf_counter()

        scope = self._refresh_quality(db, user_id)
        analysed = time.perf_counter()
        self._retotal()
        totalled = time.perf_counter()
        self._assemble(overlay)
        overlay.shared_scope = scope

        unchanged = current_count - len(changed) if changed is not None else 0
        overlay.replay_cache_stats = replace(
            stats,
            probed_sessions=stats.probed_sessions + unchanged,
            l1_hits=stats.l1_hits + unchanged,
        )
        overlay.history_report = oe.HistoryReport(
            mode=mode,
            changed_games=stats.probed_sessions,
            removed_games=len(gone),
            check_ms=_ms(started, checked),
            load_ms=_ms(checked, loaded),
            analysis_ms=_ms(loaded, analysed),
            totals_ms=_ms(analysed, totalled),
            assemble_ms=_ms(totalled, time.perf_counter()),
        )

    # -- step 2 -------------------------------------------------------------

    def _load(
        self,
        db: Session,
        user_id: int,
        dialect: str,
        params: dict,
        wanted: list[str] | None,
    ) -> oe.ReplayCacheStats:
        """(Re)load the ``wanted`` games, or every game when it is None."""
        by_id = wanted is not None and len(wanted) <= _LOAD_BY_ID_MAX_GAMES
        statement = text(_load_probe_sql(dialect, by_id))
        if by_id:
            statement = statement.bindparams(bindparam("sids", expanding=True))
            params = {**params, "sids": wanted}
        keys: dict[str, tuple] = {}
        hashes: dict[str, str] = {}
        only = None if wanted is None else set(wanted)
        for row in db.execute(statement, params):
            sid = str(row.sid)
            if only is None or sid in only:
                keys[sid] = _probed_key(dialect, row)
                hashes[sid] = oe._expected_hash(row)

        # A raw derivation used rows from a later statement than the probe above, so its
        # key must come from those rows. A replay-cache hit was validated by the digest in
        # ``hashes``, which came from the same row as the key in ``keys``.
        resolved, stats = oe._resolve_sessions(
            db,
            user_id,
            self._player_color,
            hashes,
            rows_sql=_rows_sql(dialect),
            on_fetched=lambda sid, rows: keys.__setitem__(
                sid, _fetched_key(dialect, rows)
            ),
        )
        # A wanted game that did not resolve became ineligible or lost its rows since the
        # check. Dropping it matches a check that had run after that change.
        for sid in wanted or ():
            self._drop(sid)
        for sid, cached in resolved.items():
            self._add(sid, keys[sid], cached)
        return stats

    def _drop(self, sid: str) -> None:
        game = self._games.pop(sid, None)
        if game is None:
            return
        self.row_count -= len(game.moves)
        for fen in {move.norm_before for move in game.moves}:
            del self._positions[fen].moves[sid]
            self._touched.add(fen)

    def _add(self, sid: str, key: tuple, cached: oe._CachedSession) -> None:
        game = _Game(key, cached.excluded, cached.phase_sample, [], [])
        self._games[sid] = game
        for cached_move in cached.moves:
            move = oe._fresh_move_row(cached_move)
            if oe._needs_shared_analysis(cached_move, self._player_color):
                game.candidates.append(
                    _Candidate(
                        move,
                        move.quality,
                        move.quality_source,
                        oe._side_to_move(move.fen_before_raw),
                    )
                )
            game.moves.append(move)
            fen = move.norm_before
            position = self._positions.get(fen)
            if position is None:
                position = _Position(in_book=self._graph.has_position(fen))
                self._positions[fen] = position
            position.moves.setdefault(sid, []).append(move)
            self._touched.add(fen)
        self.row_count += len(game.moves)

    # -- step 3 -------------------------------------------------------------

    def _refresh_quality(self, db: Session, user_id: int) -> oe.OverlaySharedScope:
        """Re-run the shared-analysis fallbacks from each move's own quality."""
        candidates = [
            candidate for game in self._games.values() for candidate in game.candidates
        ]
        slots = [
            _QualitySlot(c.move.eval_delta, c.quality, c.quality_source)
            for c in candidates
        ]
        scope = oe._apply_cache_fallbacks(
            db,
            user_id,
            slots,
            [
                (index, c.move.fen_before_raw, c.move.uci, c.side_to_move)
                for index, c in enumerate(candidates)
            ],
        )
        for slot, candidate in zip(slots, candidates, strict=True):
            move = candidate.move
            if (slot.quality, slot.quality_source) != (
                move.quality,
                move.quality_source,
            ):
                move.quality = slot.quality
                move.quality_source = slot.quality_source
                self._touched.add(move.norm_before)
        return scope

    # -- step 4 -------------------------------------------------------------

    def _retotal(self) -> None:
        for fen in self._touched:
            position = self._positions[fen]
            if not position.moves:
                del self._positions[fen]
                continue
            totals = oe.EvidenceOverlay(user_id=0, player_color=self._player_color)
            edge_uci: dict[str, str] = {}
            exits: list[str] = []
            for sid in sorted(position.moves):
                for move in position.moves[sid]:
                    child = move.norm_after
                    uci = edge_uci.get(child)
                    if uci is None:
                        if position.in_book:
                            uci = oe._resolve_edge_uci(self._graph, fen, child)
                        if uci is None:
                            exits.append(child)
                            uci = move.uci
                        edge_uci[child] = uci
                    is_user = move.color == self._player_color
                    if is_user:
                        oe._record_node(totals, move)
                    oe._record_edge(totals.edges, move, uci, is_user)
            position.node = totals.nodes.get(fen)
            position.edges = totals.edges
            position.exits = tuple(exits)
            position.sources = totals.source_counts
        self._touched.clear()

    # -- step 5 -------------------------------------------------------------

    def _assemble(self, overlay: oe.EvidenceOverlay) -> None:
        """Mirror ``_apply_session_move_rows``: in-book first, then book exits onward."""
        nodes: dict[str, oe.NodeEvidence] = {}
        edges: dict[tuple[str, str], oe.EdgeEvidence] = {}
        sources: Counter[str] = Counter()
        reached: set[str] = set()
        frontier: list[str] = []

        def take(fen: str, position: _Position) -> None:
            if position.node is not None:
                nodes[fen] = position.node
            edges.update(position.edges)
            sources.update(position.sources)
            for child in position.exits:
                if child not in reached:
                    reached.add(child)
                    frontier.append(child)

        for fen, position in self._positions.items():
            if position.in_book:
                take(fen, position)
        while frontier:
            fen = frontier.pop()
            position = self._positions.get(fen)
            if position is not None and not position.in_book:
                take(fen, position)

        overlay.nodes = _SharedEvidence(nodes)
        overlay.edges = _SharedEvidence(edges)
        overlay.source_counts = sources
        overlay.phase_samples = [
            game.phase_sample
            for _, game in sorted(self._games.items())
            if not game.excluded
        ]
        overlay.excluded_sessions = sum(game.excluded for game in self._games.values())


# ---------------------------------------------------------------------------
# All histories in this process.
# ---------------------------------------------------------------------------


class HistoryCheckOutcome(str, Enum):
    """Closed vocabulary for comparing a held history with a full rebuild."""

    MATCH = "match"
    # Confirmed by a second, simultaneous build of both. The history was discarded and
    # this user/colour uses full rebuilds until the process restarts.
    MISMATCH = "mismatch"
    # The first comparison differed and the second agreed: the evidence moved without
    # moving a counter between the recompute's read and this one.
    MISMATCH_UNCONFIRMED = "mismatch_unconfirmed"
    # Nothing is held for this user/colour, or it was switched off.
    SKIPPED_ABSENT = "skipped_absent"
    # The scoped lane has work for someone, or this history is being built.
    SKIPPED_BUSY = "skipped_busy"
    SKIPPED_DRIFT = "skipped_drift"


_COMPARED_FIELDS = (
    "nodes",
    "edges",
    "source_counts",
    "excluded_sessions",
    "phase_samples",
    "shared_scope",
)


def differing_fields(a: oe.EvidenceOverlay, b: oe.EvidenceOverlay) -> list[str]:
    """Names of the evidence fields in which two overlays differ."""
    return [name for name in _COMPARED_FIELDS if getattr(a, name) != getattr(b, name)]


class _SwitchedOff(Exception):
    """This (user, colour) uses full rebuilds, so nothing was built."""


class _Busy(Exception):
    """Another thread is building this history and the caller would not wait."""


@dataclass
class _Entry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    history: _History | None = None


class OpeningHistoryStore:
    """Bounded in-process histories, one lock per (user, colour)."""

    def __init__(self, *, enabled: bool = True, max_rows: int = HISTORY_MAX_ROWS) -> None:
        self.enabled = enabled
        self.max_rows = max_rows
        # Guards everything below. Taken while holding an entry's lock, never
        # the other way round, except for the non-blocking attempt in ``_evict``.
        self._lock = threading.Lock()
        self._entries: OrderedDict[Key, _Entry] = OrderedDict()  # MRU at the end
        self._switched_off: set[Key] = set()
        self._load_count = 0

    def is_enabled(self, user_id: int, player_color: str) -> bool:
        return self.enabled and (user_id, player_color) not in self._switched_off

    @property
    def load_count(self) -> int:
        """How many histories have been loaded from scratch, by any caller."""
        with self._lock:
            return self._load_count

    def is_loaded(self, user_id: int, player_color: str) -> bool:
        with self._lock:
            entry = self._entries.get((user_id, player_color))
        return entry is not None and entry.history is not None

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()
            self._switched_off.clear()

    def collect(
        self,
        db: Session,
        user_id: int,
        player_color: str,
        graph: OpeningGraph,
        overlay: oe.EvidenceOverlay,
    ) -> None:
        """A ``SessionMoveCollector`` that uses the held history when it can.

        A database error propagates: the transaction is unusable and the caller owns the
        retry. Any other failure is a fault in this module, so it falls back to the full
        rebuild and stays there for this user and colour.
        """
        try:
            self._build(db, user_id, player_color, graph, overlay)
            return
        except _SwitchedOff:
            mode = "bypassed"
        except SQLAlchemyError:
            raise
        except Exception:
            logger.exception(
                "opening history build failed; using full rebuilds for "
                "user_id=%s color=%s",
                user_id,
                player_color,
            )
            self._switch_off(user_id, player_color)
            mode = "fault"
        oe._collect_session_moves(db, user_id, player_color, graph, overlay)
        overlay.history_report = oe.HistoryReport(mode=mode)

    def warm(
        self, db: Session, user_id: int, player_color: str, graph: OpeningGraph
    ) -> bool:
        """Load the history if it is absent. True when this call loaded it."""
        if not self.is_enabled(user_id, player_color) or self.is_loaded(
            user_id, player_color
        ):
            return False
        self.collect(
            db,
            user_id,
            player_color,
            graph,
            oe.EvidenceOverlay(user_id=user_id, player_color=player_color),
        )
        return True

    def check_against_full(
        self,
        db: Session,
        user_id: int,
        player_color: str,
        graph: OpeningGraph,
        full: oe.EvidenceOverlay,
        *,
        counters_unmoved: Callable[[], bool],
        lane_is_busy: Callable[[], bool],
    ) -> tuple[HistoryCheckOutcome, list[str]]:
        """Compare the held history with a full rebuild made moments ago.

        ``counters_unmoved`` tells whether the evidence counters still have the values
        ``full`` was read under. ``lane_is_busy`` tells whether any player is waiting for
        scores; it is asked before each round, because the second one costs a full
        rebuild. Never waits for a build in progress. Returns the outcome and the names of
        the fields that differed.
        """
        if not self.is_enabled(user_id, player_color) or not self.is_loaded(
            user_id, player_color
        ):
            return HistoryCheckOutcome.SKIPPED_ABSENT, []

        first: list[str] = []
        for confirming in (False, True):
            if lane_is_busy():
                return HistoryCheckOutcome.SKIPPED_BUSY, first
            if confirming:
                full = oe.overlay_evidence(db, user_id, player_color, graph)
            if not counters_unmoved():
                return HistoryCheckOutcome.SKIPPED_DRIFT, first
            try:
                overlay = oe.overlay_evidence(
                    db,
                    user_id,
                    player_color,
                    graph,
                    collect_moves=partial(self._build, wait=False),
                )
            except _Busy:
                return HistoryCheckOutcome.SKIPPED_BUSY, first
            except _SwitchedOff:
                return HistoryCheckOutcome.SKIPPED_ABSENT, first
            if not counters_unmoved():
                return HistoryCheckOutcome.SKIPPED_DRIFT, first
            differing = differing_fields(overlay, full)
            if not differing:
                if confirming:
                    return HistoryCheckOutcome.MISMATCH_UNCONFIRMED, first
                return HistoryCheckOutcome.MATCH, []
            first = first or differing
        self._switch_off(user_id, player_color)
        return HistoryCheckOutcome.MISMATCH, differing

    # -- internals ----------------------------------------------------------

    def _build(
        self,
        db: Session,
        user_id: int,
        player_color: str,
        graph: OpeningGraph,
        overlay: oe.EvidenceOverlay,
        *,
        wait: bool = True,
    ) -> None:
        """Build from the held history, or raise ``_SwitchedOff`` or, without ``wait``,
        ``_Busy``."""
        key = (user_id, player_color)
        waited_from = time.perf_counter()
        while True:
            with self._lock:
                # Decided under the lock ``_switch_off`` takes. Creating an entry after
                # it would hold a history that nothing reads and the budget still counts.
                if not self.is_enabled(user_id, player_color):
                    raise _SwitchedOff
                entry = self._entries.setdefault(key, _Entry())
                self._entries.move_to_end(key)
            if not entry.lock.acquire(blocking=wait):
                raise _Busy
            with self._lock:
                if self._entries.get(key) is entry:
                    break
            # Switched off, reset or evicted while this build waited: look again.
            entry.lock.release()
        wait_ms = _ms(waited_from, time.perf_counter())
        try:
            # Detach before touching it: whatever goes wrong below, including a cancelled
            # query, the half-updated history is already gone.
            history, entry.history = entry.history, None
            warm = history is not None and history.is_current(graph)
            if not warm:
                history = _History(graph, player_color)
            history.build(db, user_id, overlay, mode="warm" if warm else "cold")
            overlay.history_report = replace(overlay.history_report, wait_ms=wait_ms)
            entry.history = history
        finally:
            entry.lock.release()
        if not warm:
            with self._lock:
                self._load_count += 1
        self._evict()

    def _switch_off(self, user_id: int, player_color: str) -> None:
        with self._lock:
            self._switched_off.add((user_id, player_color))
            self._entries.pop((user_id, player_color), None)

    def _evict(self) -> None:
        """Forget whole histories, least recently used first, until under the budget."""
        with self._lock:
            held = [
                (key, entry, history.row_count)
                for key, entry in self._entries.items()
                if (history := entry.history) is not None
            ]
            total = sum(rows for _, _, rows in held)
            for key, entry, rows in held:
                if total <= self.max_rows:
                    return
                # A busy history is in use, so it is not the one to forget.
                if entry.lock.acquire(blocking=False):
                    try:
                        del self._entries[key]
                    finally:
                        entry.lock.release()
                    total -= rows
                    logger.warning(
                        "opening history evicted %d moves for user_id=%s color=%s; "
                        "HISTORY_MAX_ROWS may be undersized",
                        rows,
                        *key,
                    )


_store = OpeningHistoryStore(enabled=_read_history_switch())


def get_history_store() -> OpeningHistoryStore:
    return _store


def collect_session_moves_from_history(
    db: Session,
    user_id: int,
    player_color: str,
    graph: OpeningGraph,
    overlay: oe.EvidenceOverlay,
) -> None:
    """The process-wide store as a ``SessionMoveCollector``, for the scoped lane."""
    _store.collect(db, user_id, player_color, graph, overlay)
