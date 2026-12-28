from __future__ import annotations

import hashlib
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Iterable, Literal

from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.fen import normalize_fen
from app.game_phase import DIVIDER_VERSION
from app.models import (
    EvidenceEpoch,
    OpeningScoreBatch,
    OpeningScoreCursor,
)
from app.opening_aggregate import (
    CachedOpeningScoreRow,
    CachedPositionScoreRow,
    _batch_has_stale_branch_keys,
    _snapshot_cached_rows,
    _snapshot_position_rows,
)
from app.opening_evidence import (
    FRESHNESS_CONTRACT_VERSION,
    OPENING_EVIDENCE_INPUTS_VERSION,
    SESSION_EVIDENCE_ELIGIBLE_SQL,
    EdgeEvidence,
    EvidenceOverlay,
    ReplayCacheStats,
    overlay_evidence,
    raw_evidence_inputs_digest,
    raw_evidence_inputs_snapshot,
    replay_cache_telemetry,
    shared_scope_digest,
    shared_scope_snapshot,
)
from app.opening_graph import OpeningGraph, get_opening_graph
from app.opening_quality import QUALITY_VERSION, TAU_CP, TAU_WC
from app.opening_rootcalc import (
    PositionCalcTelemetry,
    PositionScore,
    RowIsolationSummary,
    RowIsolationTelemetry,
    RootCalcConfig,
    RootScore,
    compute_all_scores,
    root_calc_config_fingerprint,
)
from app.opening_roots import OpeningRoots, get_opening_roots
from app.opening_transposition_artifact import (
    DensifiedEdges,
    EMPTY_DENSIFIED_EDGES,
    load_strict_densified_edges,
)
from app.opening_score_storage import (
    BatchView, PublicationSuperseded, RetiredScoreHandle, ScoreHandle, ScorePayload,
    StorageFormat, publish_scores, acquire_publication_lock, latest_batch_view,
    read_group, read_latest_group,
)
from app.posthog_client import capture

logger = logging.getLogger(__name__)

PlayerColor = Literal["white", "black"]
FreshnessCapturePath = Literal[
    "operational",
    "fallback_null_epoch",
    "fallback_identity",
    "fallback_counter",
]
_VALID_PLAYER_COLORS = {"white", "black"}

# Explicit score-model version. Bump on any change to the scoring model that is
# not already captured by graph/roots/config/quality fingerprints, to force a
# full recompute and invalidate stale snapshots. Session-baseline compatibility
# independently stamps root_calc_config_fingerprint(), so a config-only retune can
# keep this version without allowing cross-config delta subtraction.
#
# sm-v2-8: where the book lists no reply, the evidence behind all the replies met is
# scored together, and up to ten games that ended there after a sound move count as clean
# (past_book_replies="pooled"). Before, each reply met got an equal share, so one perfect
# game against a new reply could lower rows (g-past-book-drag). Two limits are accepted:
# the first game past a finished line still costs once, and a drill that failed on a loss
# under 50 cp counts as clean (g-drill-fail-finish).
#
# sm-v2-7: the score channel is normalised at every position instead of once at the
# root (branch_norm="ratio"), an unprepared position no longer keeps its continuation
# credit, and both the opponent coverage gate and the user-turn report fold ramp over
# distinct sessions instead of switching on at the first visit. Displayed Coverage is
# unchanged. This stops a strong drill from lowering a row, with two accepted
# exceptions: drilling a further move where one is already prepared, and meeting a new
# reply where the book has none (g-past-book-drag, fixed in sm-v2-8).
#
# sm-v2-4: user-turn reported rows additionally fold their whole pre-fold
# quality by sqrt(coverage); opponent-turn rows retain the recursive coverage
# gate without a second report-time fold.
#
# sm-v2-6: Coverage is depth-weighted binary visited-position breadth over the
# validated reference+routing topology, with selected user routes, full opponent
# breadth, and one flat off-book bucket. The sm-v2-4 report fold now consumes
# that public/persisted channel.
#
# sm-v2-3: readiness fold calibration (lcb_z=1.0, coverage_fold="gate",
# coverage_live_threshold=1) shifts the public score semantics from posterior
# mean mastery toward earned real-game readiness.
#
# sm-v2-2: the batch now also carries opening_position_scores (the direct
# tree position read model, g-tree-score-model). Batches written before this
# version match the old fingerprint but hold zero position rows, so the fast path
# (recompute_opening_scores_if_needed) would serve them with no direct rows. The
# bump changes registry_fingerprint -> registry drift -> exactly one recompute per
# (user, color) on first read after deploy, backfilling position rows.
SCORE_MODEL_VERSION = "sm-v2-8"

# Persisted-read-model schema version. Bump when the SET of persisted batch
# read-model tables/columns changes (NOT the scoring math — that is
# SCORE_MODEL_VERSION). Folded into the registry fingerprint so a batch built
# before the change reports registry drift and recomputes once per (user, color)
# on first read, materializing the new rows.
#
# edges-v1: the batch now also carries opening_position_edges (the observed-edge
# tree read model, g-tree-fast-cache). A batch predating this version matches no
# current registry fingerprint, so the /tree path BLOCKS for a one-time bootstrap
# (see ensure_tree_cache) rather than serving a book-only tree that silently hides
# the user's observed moves until a later recompute lands.
OPENING_SCORE_CACHE_SCHEMA_VERSION = "edges-v1"

# Generous timeout for the one-time /tree bootstrap recompute: a heavy user pays
# the full overlay rebuild once, inline, so edges exist before the tree is served.
TREE_BOOTSTRAP_TIMEOUT = 30.0

# Number of latest batches to retain per (user_id, player_color). keep=2 protects
# a concurrent reader that holds the previous batch when a recompute lands; it does
# not guarantee safety against two rapid recomputes (see g-prune-score-cache plan).
OPENING_SCORE_BATCH_RETENTION = 2

# Time-decay staleness gate: wall-clock freshness decay (half-life 45d) means a
# frozen batch's confidence/coverage stop aging. Recompute at most once per interval
# to let decay keep moving without recomputing on every refresh.
OPENING_SCORE_DECAY_RECOMPUTE_INTERVAL = timedelta(days=1)


def _validate_player_color(player_color: str) -> None:
    if player_color not in _VALID_PLAYER_COLORS:
        raise ValueError(f"Unsupported player_color: {player_color}")


def _utcnow() -> datetime:
    """Small seam around ``datetime.now(timezone.utc)`` so tests can control
    timestamp ordering (g-mxeo).

    ``recompute_opening_scores`` samples the batch's ``computed_at`` through this
    AFTER the fingerprint + overlay evidence reads, making ``computed_at`` an UPPER
    BOUND on the evidence reflected in the batch. It is temporal/audit metadata;
    g-f3m4 replaced the opening-baseline date inference with durable start-state
    watermarks and exact-scope change versions.
    """
    return datetime.now(timezone.utc)


def opening_score_inputs_fingerprint(
    graph: OpeningGraph,
    roots: OpeningRoots,
    routing_snapshot: DensifiedEdges = EMPTY_DENSIFIED_EDGES,
) -> str:
    """Registry fingerprint — every VERSION/semantic surface, all O(1).

    ``OPENING_EVIDENCE_INPUTS_VERSION`` and ``FRESHNESS_CONTRACT_VERSION`` are
    folded in here (not into the raw fingerprint) so the cheap freshness check's
    first, O(1) registry comparison catches evidence-derivation semantic bumps
    and cheap-signal contract changes on already-stamped batches (g-jact).
    """
    return (
        f"{graph.fingerprint}:{roots.fingerprint}:{root_calc_config_fingerprint()}"
        f":{routing_snapshot.fingerprint}"
        f":{SCORE_MODEL_VERSION}:{DIVIDER_VERSION}"
        f":{QUALITY_VERSION}:{TAU_WC!r}:{TAU_CP!r}"
        f":{OPENING_SCORE_CACHE_SCHEMA_VERSION}"
        f":{OPENING_EVIDENCE_INPUTS_VERSION}:{FRESHNESS_CONTRACT_VERSION}"
    )


def evidence_derivation_fingerprint() -> str:
    """Overlay-derivation compatibility stamp for the frozen-cohort artifact (g-p4ih).

    The frozen overlay's fields are DERIVED, not raw DB rows: ``quality_sum`` embeds
    per-observation ``exp(-loss/tau)`` under ``TAU_WC`` / ``TAU_CP`` / ``QUALITY_VERSION``;
    pass/fail counts embed the collector semantics versioned by
    ``OPENING_EVIDENCE_INPUTS_VERSION``; node/edge membership embeds the phase filter
    under ``DIVIDER_VERSION``. Each of these can change the overlay WITHOUT changing
    graph/roots, so a frozen-cohort load guard that checked only graph/roots would
    happily score an artifact the current pipeline could no longer derive from the same
    raw rows.

    Composed over EXACTLY these five derivation surfaces — deliberately NOT
    ``SCORE_MODEL_VERSION`` / root-calc config (scoring-side; the artifact stays reusable
    across model bumps), NOT graph/roots (separate header fields), and NOT the
    cache-schema / freshness-contract versions (cache-side; they do not change overlay
    content). Same composition style as ``opening_score_inputs_fingerprint``.
    """
    return (
        f"{DIVIDER_VERSION}:{QUALITY_VERSION}:{TAU_WC!r}:{TAU_CP!r}"
        f":{OPENING_EVIDENCE_INPUTS_VERSION}"
    )


def _compose_raw_fingerprint(registry_fp: str, row_digest: str) -> str:
    """Single composition rule for ``inputs_fingerprint`` (build + verify sides).

    No explicit version fold: ``registry_fp`` already carries
    ``OPENING_EVIDENCE_INPUTS_VERSION`` / ``FRESHNESS_CONTRACT_VERSION``
    transitively (see ``opening_score_inputs_fingerprint``).
    """
    return hashlib.sha256(f"{registry_fp}|{row_digest}".encode("utf-8")).hexdigest()


def opening_score_raw_inputs_fingerprint(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> str:
    """Full freshness fingerprint computed from raw DB rows — no overlay build.

    ``overlay_evidence`` is a pure deterministic function of a fixed set of raw DB
    rows plus the graph/roots/config/version constants. So "did anything change?"
    can be answered by hashing the INPUTS to the derivation (cheap SQL, zero board
    work) instead of the OUTPUT (which forces the ~2.6s python-chess replay first).

    Composed from two surfaces via ``_compose_raw_fingerprint``:
      - ``opening_score_inputs_fingerprint`` — graph/roots/config/scoring/divider/
        quality/evidence-derivation/freshness-contract versions;
      - ``raw_evidence_inputs_digest`` — the ordered raw-row projection.

    O(evidence volume): it full-scans + hashes every session_moves row and
    IN-queries the shared caches. Since g-jact it is NOT on any warm freshness
    path — the cheap partitioned signal (``_is_batch_fresh``) answers there.
    Since g-speed-score-run, ordinary scheduler rebuilds also use that signal;
    this full content identity remains for explicit/direct snapshots, release
    calibration, and raw-mutation/audit checks.
    """
    _validate_player_color(player_color)
    graph = get_opening_graph()
    roots = get_opening_roots()
    routing_snapshot = load_strict_densified_edges(graph)
    registry_fp = opening_score_inputs_fingerprint(graph, roots, routing_snapshot)
    row_digest = raw_evidence_inputs_digest(db, user_id, player_color)
    return _compose_raw_fingerprint(registry_fp, row_digest)


def prune_old_opening_score_batches(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    *,
    keep: int = OPENING_SCORE_BATCH_RETENTION,
) -> int:
    """Best-effort pruning of legacy markers under the publication lock.

    Requires a fresh transaction; caller work is never committed or discarded.
    Retain the newest `keep` legacy markers and leave current markers alone.
    Cascade deletes snapshot rows. Failures roll back this maintenance transaction.
    """
    _validate_player_color(player_color)
    if db.in_transaction():
        raise ValueError("pruning requires a fresh transaction")
    try:
        acquire_publication_lock(db, user_id, player_color)
        stale_ids = [
            row.id
            for row in (
                db.query(OpeningScoreBatch.id)
                .filter(
                    OpeningScoreBatch.user_id == user_id,
                    OpeningScoreBatch.player_color == player_color,
                    OpeningScoreBatch.storage_format == StorageFormat.LEGACY.value,
                )
                .order_by(OpeningScoreBatch.generation.desc())
                .offset(keep)
                .all()
            )
        ]
        if not stale_ids:
            db.rollback()
            return 0
        deleted = (
            db.query(OpeningScoreBatch)
            .filter(OpeningScoreBatch.id.in_(stale_ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        return int(deleted)
    except Exception:
        db.rollback()
        logger.warning(
            "Failed to prune opening score batches for user_id=%s player_color=%s",
            user_id,
            player_color,
            exc_info=True,
        )
        return 0


def _normalize_lookup_fen(fen: str) -> str:
    """Normalize an incoming FEN to the read-model key.

    Position rows are keyed by the canonical normalized 4-field FEN. ``normalize_fen``
    accepts both 4- and 6-field inputs and additionally canonicalizes the en-passant
    field (dropping a stated EP square that has no legal capture), exactly as the
    stored keys were produced. Normalizing *every* incoming FEN — not just 6-field
    ones — is what makes raw clock-bearing FENs, transpositions, and 4-field FENs
    with a non-canonical EP square hit the same row instead of silently missing.
    """
    return normalize_fen(fen)


def _build_cached_scores(
    player_color: PlayerColor,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    computed_at: datetime,
    routing_snapshot: DensifiedEdges,
    *,
    row_isolation: RowIsolationTelemetry | None = None,
) -> tuple[list[RootScore], list[PositionScore]]:
    """Build named-root rows and direct position rows from one shared traversal.

    Both row sets come from a single ``compute_all_scores`` call (one
    ``_SharedCalculator``), so named and direct metrics can never disagree. This is
    the durable recovery boundary: typed coverage failures omit only affected
    outputs, while every unrelated exception still aborts the batch.
    """
    if row_isolation is None:
        row_isolation = RowIsolationTelemetry()
    position_telemetry = PositionCalcTelemetry()
    scores, _, position_scores = compute_all_scores(
        player_color,
        graph,
        overlay,
        roots,
        RootCalcConfig(),
        computed_at,
        include_branch_summaries=True,
        include_synthetic_root=True,
        position_telemetry=position_telemetry,
        failure_policy="isolate_rows",
        row_isolation=row_isolation,
        routing_snapshot=routing_snapshot,
    )
    logger.info(
        "opening position-score rows computed",
        extra={
            "player_color": player_color,
            "domain_count": position_telemetry.domain_count,
            "scoreable_position_count": position_telemetry.scoreable_position_count,
            "observed_off_book_row_count": position_telemetry.observed_off_book_row_count,
            "persisted_row_count": position_telemetry.persisted_row_count,
            "metric_key_count": position_telemetry.metric_key_count,
        },
    )
    summary = row_isolation.snapshot()
    logger.info(
        "opening score row isolation outcome=%s omitted_root_row_count=%s "
        "omitted_position_row_count=%s opportunity_invariant_count=%s "
        "report_fold_bounds_count=%s",
        summary.outcome,
        summary.omitted_root_row_count,
        summary.omitted_position_row_count,
        summary.opportunity_invariant_count,
        summary.report_fold_bounds_count,
    )
    return list(scores.values()), position_scores


def default_storage_format() -> StorageFormat:
    """Storage format new publications are written in.

    The single patch point for the reader/qualification test matrix, resolved in
    the writer BODY (never as a def-time default, which a fixture could not
    reach). The deployment selector defaults to legacy; explicit maintenance
    overrides remain available for conversion and rollback. Invalid configuration
    fails before scoring or generation reservation rather than changing format.
    """
    value = os.environ.get("OPENING_SCORE_STORAGE_FORMAT", StorageFormat.LEGACY.value)
    try:
        return StorageFormat(value)
    except ValueError:
        raise ValueError(
            "OPENING_SCORE_STORAGE_FORMAT must be legacy or current-b50-v1"
        ) from None


def get_latest_opening_score_batch(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> BatchView | None:
    """The newest marker for (user, color) as a detached view, in either format.

    A ``BatchView`` rather than an ORM row: readers hand their result across a
    ``db.rollback()`` and a concurrent publication may retire the marker at any
    moment, so a live ORM instance could re-SELECT a row that no longer exists.
    """
    _validate_player_color(player_color)
    return latest_batch_view(db, user_id, player_color)


def reserve_opening_score_generation(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> int:
    _validate_player_color(player_color)
    dialect_name = db.bind.dialect.name if db.bind else ""

    if dialect_name == "sqlite":
        stmt = sqlite_insert(OpeningScoreCursor).values(
            user_id=user_id,
            player_color=player_color,
            latest_generation=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[OpeningScoreCursor.user_id, OpeningScoreCursor.player_color],
            set_={"latest_generation": OpeningScoreCursor.latest_generation + 1},
        ).returning(OpeningScoreCursor.latest_generation)
        generation = int(db.execute(stmt).scalar_one())
        db.commit()
        return generation

    if dialect_name == "postgresql":
        stmt = postgresql_insert(OpeningScoreCursor).values(
            user_id=user_id,
            player_color=player_color,
            latest_generation=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[OpeningScoreCursor.user_id, OpeningScoreCursor.player_color],
            set_={"latest_generation": OpeningScoreCursor.latest_generation + 1},
        ).returning(OpeningScoreCursor.latest_generation)
        generation = int(db.execute(stmt).scalar_one())
        db.commit()
        return generation

    cursor = (
        db.query(OpeningScoreCursor)
        .filter(
            OpeningScoreCursor.user_id == user_id,
            OpeningScoreCursor.player_color == player_color,
        )
        .first()
    )
    if cursor is None:
        cursor = OpeningScoreCursor(
            user_id=user_id,
            player_color=player_color,
            latest_generation=1,
        )
        db.add(cursor)
    else:
        cursor.latest_generation += 1

    db.commit()
    return cursor.latest_generation


def bump_evidence_seq(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> None:
    """Advance the per-(user,color) evidence counter — IN THE CALLER'S TXN.

    Called wherever a PER-USER evidence surface changes in a digest-visible way
    (g-jact): an eligible session_moves upload, an eligibility truth-value flip
    (end / accuracy-fail / abandon / convert), a new ghost-target blunder, a new
    blunder review. Executes the upsert but does NOT commit — the caller's commit
    makes the bump atomic with the evidence write it accounts for, and a rolled
    back write rolls back its bump.

    The increment is an atomic in-DB column expression (``evidence_seq + 1``
    under the ON-CONFLICT row lock), NEVER a Python read-modify-write: two
    concurrent read-add-write bumps would collapse into one advance, and a batch
    build sampling between their commits would then match forever — the exact
    false-positive this signal forbids. The DO-UPDATE ``set_`` touches ONLY
    ``evidence_seq`` so it can never clobber ``latest_generation``, which
    ``reserve_opening_score_generation`` owns on the same composite-PK row (and
    vice versa — its ``set_`` must stay single-column too).
    """
    _validate_player_color(player_color)
    dialect_name = db.bind.dialect.name if db.bind else ""

    if dialect_name == "sqlite":
        stmt = sqlite_insert(OpeningScoreCursor).values(
            user_id=user_id,
            player_color=player_color,
            evidence_seq=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[OpeningScoreCursor.user_id, OpeningScoreCursor.player_color],
            set_={"evidence_seq": OpeningScoreCursor.evidence_seq + 1},
        )
        db.execute(stmt)
        return

    if dialect_name == "postgresql":
        stmt = postgresql_insert(OpeningScoreCursor).values(
            user_id=user_id,
            player_color=player_color,
            evidence_seq=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[OpeningScoreCursor.user_id, OpeningScoreCursor.player_color],
            set_={"evidence_seq": OpeningScoreCursor.evidence_seq + 1},
        )
        db.execute(stmt)
        return

    # Generic fallback (unused dialects in practice) — mirrors reserve's last
    # branch; acceptable there since those dialects aren't run concurrently.
    cursor = (
        db.query(OpeningScoreCursor)
        .filter(
            OpeningScoreCursor.user_id == user_id,
            OpeningScoreCursor.player_color == player_color,
        )
        .first()
    )
    if cursor is None:
        db.add(
            OpeningScoreCursor(
                user_id=user_id,
                player_color=player_color,
                evidence_seq=1,
            )
        )
    else:
        cursor.evidence_seq += 1


def current_evidence_seq(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> int:
    """Live per-(user,color) evidence counter; 0 when no cursor row exists yet
    (bumps upsert the row, so no row ⇔ no bump has ever fired)."""
    value = (
        db.query(OpeningScoreCursor.evidence_seq)
        .filter(
            OpeningScoreCursor.user_id == user_id,
            OpeningScoreCursor.player_color == player_color,
        )
        .scalar()
    )
    return int(value) if value is not None else 0


def batch_misses_evidence(db: Session, batch: BatchView | None) -> bool:
    """Whether committed evidence is still missing from ``batch``'s scores.

    An evidence write bumps the counter in its own transaction, and a rebuild
    samples the counter before it reads the evidence, so equal values prove that
    every committed game is in the batch. The caller has read the batch before this
    reads the counter, so a race can only report a finished rebuild as still
    running, never the reverse.

    False without a batch: the cold states of each endpoint cover that case.
    """
    if batch is None:
        return False
    return batch.evidence_seq != current_evidence_seq(
        db, batch.user_id, batch.player_color
    )


def current_cache_epoch(db: Session) -> int | None:
    """Live global shared-cache epoch; None only for legacy/partial corruption.

    Current infrastructure rejects singleton deletion and rejects shared writes
    if it is absent. Readers still fail old/partial state closed for compatibility.
    """
    value = db.query(EvidenceEpoch.value).filter(EvidenceEpoch.id == 1).scalar()
    return int(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class FreshnessSnapshot:
    """Everything ``recompute_opening_scores`` stamps on a batch for the cheap
    freshness check (g-jact), captured as ONE bundle so a caller can never pair
    a newer signal with an older overlay (the hazard the old
    overlay-requires-fingerprint guard existed to prevent).

    ``inputs_fingerprint`` is optional. Explicit/direct snapshots and release
    calibration carry the full registry-plus-raw-input digest. The ordinary
    scheduler rebuild path deliberately leaves it NULL after proving the scored
    overlay against the cheaper partitioned signal below; serving-time freshness
    never depends on the raw digest.

    ``evidence_seq`` / ``cache_epoch`` are sampled BEFORE the evidence read they
    describe, so each stamped value is a LOWER BOUND on the evidence in the
    batch: a write landing during/after the read advances the live counter above
    the stamp → the next check sees a mismatch → harmless rebuild, never a false
    accept. (The OPPOSITE of ``computed_at``, which is sampled after the read as
    an evidence upper bound for the g-mxeo date guard.)

    ``cache_epoch`` may be None only on a legacy/partial schema. Current shared
    writers fail if the singleton is absent and monotonic guards prevent a
    reseed-to-zero alias. NULL remains a fail-closed batch stamp for compatibility.
    """

    inputs_fingerprint: str | None
    evidence_seq: int
    cache_epoch: int | None
    shared_raw_fens: tuple[str, ...]
    shared_norm_fens: tuple[str, ...]
    scoped_shared_digest: str


def capture_freshness_snapshot(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    *,
    routing_snapshot: DensifiedEdges | None = None,
) -> FreshnessSnapshot:
    """One evidence read → the full raw freshness bundle.

    O(evidence): pays the full raw-input digest. Explicit/direct batch builds and
    offline calibration analysis calls this; the ordinary scheduler rebuild path uses
    ``_capture_operational_rebuild_inputs`` and falls back here only on drift or
    an unavailable shared epoch. Warm freshness verdicts never call either.
    """
    _validate_player_color(player_color)
    graph = get_opening_graph()
    if routing_snapshot is None:
        routing_snapshot = load_strict_densified_edges(graph)
    registry_fp = opening_score_inputs_fingerprint(
        graph, get_opening_roots(), routing_snapshot
    )
    # Counters BEFORE the evidence read (lower-bound discipline — see
    # FreshnessSnapshot). A legacy/partial missing epoch stamps NULL, never 0, and
    # remains unprovable. Current infrastructure prevents such a window.
    evidence_seq = current_evidence_seq(db, user_id, player_color)
    cache_epoch = current_cache_epoch(db)
    snapshot = raw_evidence_inputs_snapshot(db, user_id, player_color)
    return FreshnessSnapshot(
        inputs_fingerprint=_compose_raw_fingerprint(registry_fp, snapshot.digest),
        evidence_seq=evidence_seq,
        cache_epoch=cache_epoch,
        shared_raw_fens=snapshot.shared_raw_fens,
        shared_norm_fens=snapshot.shared_norm_fens,
        scoped_shared_digest=snapshot.scoped_shared_digest,
    )


def _capture_operational_rebuild_inputs(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    graph: OpeningGraph,
    routing_snapshot: DensifiedEdges,
) -> tuple[FreshnessSnapshot, EvidenceOverlay, FreshnessCapturePath]:
    """Capture one scheduler rebuild's overlay + cheap freshness proof.

    The full raw-input digest is retained for explicit/direct callers and the
    calibration-analysis fence, but it is redundant for an ordinary whole-graph
    rebuild: the serving verdict is already proved by ``evidence_seq`` plus the
    shared-cache epoch/scoped digest. This is the batch analogue of the terminal
    scoped publisher's capture discipline:

      1. immutable lower-bound counters before every evidence read;
      2. the overlay's exact shared FEN and move-row identity scope;
      3. the scoped digest over that same identity set;
      4. unchanged counters after both reads.

    A missing epoch, identity mismatch, or counter race falls back to today's
    conservative full-snapshot-before-overlay sequence. The first overlay is
    discarded in the drift cases (though it may harmlessly warm the replay LRU).
    The returned closed-vocabulary path is emitted with the rebuild telemetry so
    fallback frequency and its extra overlay cost are observable in production.
    """
    _validate_player_color(player_color)
    evidence_seq = current_evidence_seq(db, user_id, player_color)
    cache_epoch = current_cache_epoch(db)

    def full_fallback(
        capture_path: FreshnessCapturePath,
        discarded_overlay: EvidenceOverlay | None = None,
    ) -> tuple[FreshnessSnapshot, EvidenceOverlay, FreshnessCapturePath]:
        logger.info(
            "opening rebuild freshness capture fallback freshness_capture=%s",
            capture_path,
        )
        freshness = capture_freshness_snapshot(
            db,
            user_id,
            player_color,
            routing_snapshot=routing_snapshot,
        )
        fallback_overlay = overlay_evidence(db, user_id, player_color, graph)
        if discarded_overlay is not None:
            fallback_overlay.replay_cache_stats = (
                discarded_overlay.replay_cache_stats.merged(
                    fallback_overlay.replay_cache_stats
                )
            )
        return (
            freshness,
            fallback_overlay,
            capture_path,
        )

    # With no epoch singleton, shared writes are not observable by the cheap
    # signal. Preserve the full snapshot path and its fail-closed NULL epoch.
    if cache_epoch is None:
        return full_fallback("fallback_null_epoch")

    overlay = overlay_evidence(db, user_id, player_color, graph)
    scope = overlay.shared_scope
    shared_snapshot = shared_scope_snapshot(db, scope.raw_fens, scope.norm_fens)

    identity_matches = shared_snapshot.move_row_ids == scope.move_row_ids
    counters_match = (
        current_evidence_seq(db, user_id, player_color) == evidence_seq
        and current_cache_epoch(db) == cache_epoch
    )
    if identity_matches and counters_match:
        return (
            FreshnessSnapshot(
                # The operational signal fields below are the freshness proof.
                # Keep this NULL rather than fabricating a raw-content digest.
                inputs_fingerprint=None,
                evidence_seq=evidence_seq,
                cache_epoch=cache_epoch,
                shared_raw_fens=scope.raw_fens,
                shared_norm_fens=scope.norm_fens,
                scoped_shared_digest=shared_snapshot.digest,
            ),
            overlay,
            "operational",
        )

    return full_fallback(
        "fallback_identity" if not identity_matches else "fallback_counter",
        overlay,
    )


def _load_batch_shared_scope(
    db: Session, handle: ScoreHandle
) -> tuple[list[str], list[str]]:
    """The (raw_fens, norm_fens) shared scope stored for one exact marker.

    Marker-anchored (reader shape B): a genuinely empty scope comes back as two
    empty lists, while a retired marker raises ``RetiredScoreHandle`` instead of
    masquerading as one. The caller decides what retirement means for it.
    """
    rows = read_group(db, handle, "scope")
    raw_fens = [row.fen for row in rows if row.kind == "raw"]
    norm_fens = [row.fen for row in rows if row.kind == "norm"]
    return raw_fens, norm_fens


def _best_effort_rearm(db: Session, batch_id: int, epoch: int) -> None:
    """Catch a scoped-fresh batch's ``cache_epoch`` up to ``epoch`` so the next
    check is O(1) again — a PURE OPTIMIZATION, never required for correctness.

    This is a WRITE reached from logically-read paths (the delta poll GET, the
    baseline worker), so it runs in a short INDEPENDENT session on the caller's
    bind — never the caller's transaction — and swallows every error (sqlite
    ``database is locked`` contention included): a failed re-arm only costs one
    extra scoped re-check next time. Concurrent re-arms racing on one batch are
    safe: each stamps an epoch sampled BEFORE its own scoped read, so even a
    stale writer's stamp is a valid lower bound (worst case one extra re-check,
    never a false accept).
    """
    try:
        rearm_session = Session(bind=db.get_bind())
        try:
            rearm_session.execute(
                update(OpeningScoreBatch)
                .where(OpeningScoreBatch.id == batch_id)
                .values(cache_epoch=epoch)
            )
            rearm_session.commit()
        finally:
            rearm_session.close()
    except Exception:
        logger.debug(
            "opening batch re-arm failed (best-effort) batch_id=%s", batch_id,
            exc_info=True,
        )


def _cheap_evidence_fresh(db: Session, batch: BatchView) -> bool:
    """Partitioned cheap evidence-freshness check for one batch (g-jact).

    Covers the EVIDENCE surfaces only — callers own the registry-fingerprint and
    stale-branch-key checks. Check order:

    1. unstamped signal (NULL signal columns) → False. Covers pre-migration
       batches (which also fail the registry check upstream via the signal
       contract-version fold), genuinely corrupt/partial batches, AND batches
       deliberately stamped with a NULL ``cache_epoch`` because the
       ``evidence_epoch`` singleton was missing at build time (see
       ``FreshnessSnapshot`` — a 0-stamp there would alias with a re-seeded
       row). Treat as stale and let a rebuild re-stamp (no oracle-reseed path).
    2. epoch singleton missing → False (cannot prove).
    3. per-user ``evidence_seq`` mismatch → False. Straight to rebuild, NOT the
       scoped path: a per-user change can add/remove candidate FENs, so the
       stored scope is no longer valid (matches today's any-per-user-change →
       full rebuild).
    4. epoch match → True. The O(1) fast accept: two integer reads total.
    5. epoch drift → re-hash the shared lines over the STORED scope. Still skips
       the session_moves scan and the python-chess normalize loop (the digest's
       dominant costs). Scoped match → True + best-effort re-arm; else False.

    Soundness for fresh-v2 operational batches: a seq match proves the per-user
    rows and therefore the overlay's exact shared-query candidate set are
    unchanged. At build time that exact scope was hashed only after its
    analysis-cache move-row identities matched the overlay and both counters
    stayed stable. An epoch match proves no later shared write; after epoch
    drift, a scoped match proves every shared input inside that exact dependency
    set is unchanged. A broad-only shared mutation may therefore change
    ``raw_evidence_inputs_digest`` while correctly leaving the overlay unchanged.
    Full-snapshot/fallback batches carry a conservative broad stored scope and
    satisfy the same overlay proof. Given an unchanged registry, the scorer is a
    deterministic function of that overlay; wall-clock decay is checked
    separately by the caller.
    """
    if (
        batch.evidence_seq is None
        or batch.cache_epoch is None
        or batch.scoped_shared_digest is None
    ):
        return False
    # Sample the live epoch BEFORE the scoped read below so a re-arm stamp is a
    # lower bound on the evidence that read saw.
    epoch = current_cache_epoch(db)
    if epoch is None:
        return False
    if current_evidence_seq(db, batch.user_id, batch.player_color) != batch.evidence_seq:
        return False
    if epoch == batch.cache_epoch:
        return True
    try:
        raw_fens, norm_fens = _load_batch_shared_scope(db, batch.handle)
    except RetiredScoreHandle:
        # The marker retired under us, so this batch's stored scope proves nothing
        # about the generation now current. Fail CLOSED (stale) — a genuinely
        # empty scope still reads as today's empty lists, not as retirement.
        return False
    if shared_scope_digest(db, raw_fens, norm_fens) == batch.scoped_shared_digest:
        _best_effort_rearm(db, batch.id, epoch)
        return True
    return False


def list_cached_opening_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedOpeningScoreRow]]:
    """Latest named-root rows for (user, color), in either storage format.

    ONE statement (reader shape A): the newest marker is resolved inside it and
    its roots are outer-joined to it, so the batch and the rows can never come
    from two different generations and there is nothing to fence. Display order is
    ``family, name, key`` exactly as before.
    """
    _validate_player_color(player_color)
    view, rows = read_latest_group(
        db,
        user_id,
        player_color,
        "roots",
        order_by=("opening_family", "opening_name", "opening_key"),
    )
    return view, _snapshot_cached_rows(rows)


def load_cached_rows(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedOpeningScoreRow]]:
    """Stale-while-revalidate reader for the /opening read endpoints.

    WARM (a batch exists): serve the currently-cached batch immediately and
    schedule a coalesced BACKGROUND recompute via the debounced scheduler —
    non-blocking. The g-6zhp gate (``recompute_opening_scores_if_needed``) runs
    the real, content-based freshness check on the worker thread, OFF the request
    path, and rebuilds the batch only when evidence actually changed.

    COLD (no batch yet): compute an initial batch once synchronously via the
    bounded ``refresh_now`` flush/await, then re-list.

    ``request_recompute`` on every warm read is load-bearing, not redundant: it is
    the trigger that lets the gate catch evidence changes with no write-path
    enqueue (out-of-process scripts, post-restart first read).
    """
    # Lazy import: opening_score_scheduler imports opening_cache at module load,
    # so a module-level import here would create a cycle.
    from app.opening_score_scheduler import (
        OpeningScoreTrigger,
        refresh_now,
        request_recompute,
    )

    batch, rows = list_cached_opening_scores(db, user_id, player_color)
    if batch is None:
        refresh_now(
            user_id,
            player_color,
            source=OpeningScoreTrigger.CACHED_SCORE_READER_COLD,
        )
        batch, rows = list_cached_opening_scores(db, user_id, player_color)
    else:
        request_recompute(
            user_id,
            player_color,
            source=OpeningScoreTrigger.CACHED_SCORE_READER_WARM,
        )
    return batch, rows


def load_cached_rows_nonblocking(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedOpeningScoreRow], bool]:
    """Non-blocking sibling of ``load_cached_rows`` for latency-sensitive readers.

    Returns ``(batch, rows, scores_pending)``. ``scores_pending`` is True ONLY
    when a batch is genuinely still coming; callers surface it as a loading
    state, so a False here must mean "this is the final answer".

    WARM: identical to ``load_cached_rows`` — serve the cached batch and call
    ``request_recompute`` UNCONDITIONALLY. That unconditional warm enqueue is
    load-bearing for the same reason documented there (it is the only trigger
    catching evidence changes with no write-path enqueue). Not pending.

    COLD **with evidence**: never calls ``refresh_now``; returns no batch
    immediately so the caller can respond with unscored data instead of blocking
    up to the ``refresh_now`` timeout. The enqueue is guarded on
    ``is_recompute_scheduled`` first, mirroring ``ensure_opening_scores``:
    ``request_recompute`` pushes the debounced deadline out to
    ``now + quiet_window``, so an UNGUARDED enqueue from a polling reader would
    repeatedly postpone the very compute it is waiting on (bounded only by
    ``first_seen + max_wait``). Re-enqueueing when nothing is scheduled also
    retries work lost to a worker fault/restart. Pending.

    COLD **with NO evidence**: NOT pending, and no enqueue. The worker itself
    bails out without creating a batch when ``has_opening_evidence`` is false
    (see ``recompute_opening_scores_if_needed``), so no amount of waiting or
    re-scheduling can ever produce one. Reporting this as pending would pin a
    first-time user — whose only games are still in progress, and so are not yet
    eligible evidence — behind a permanent loading state while their client
    re-scheduled no-op recomputes. Mirrors ``ensure_opening_scores``, which
    likewise reports this case as settled ("warm") rather than building.
    """
    # Lazy import: opening_score_scheduler imports opening_cache at module load,
    # so a module-level import here would create a cycle.
    from app.opening_score_scheduler import (
        OpeningScoreTrigger,
        is_recompute_scheduled,
        request_recompute,
    )

    batch, rows = list_cached_opening_scores(db, user_id, player_color)
    if batch is None:
        if not has_opening_evidence(db, user_id, player_color):
            return None, [], False
        if not is_recompute_scheduled(user_id, player_color):
            request_recompute(
                user_id,
                player_color,
                source=OpeningScoreTrigger.SESSION_LINEAGE_COLD,
            )
        return None, [], True
    request_recompute(
        user_id, player_color, source=OpeningScoreTrigger.SESSION_LINEAGE_WARM
    )
    return batch, rows, False


def _is_batch_fresh(
    db: Session,
    batch: BatchView,
    rows: list[CachedOpeningScoreRow],
) -> bool:
    """Freshness predicate for an ALREADY-FETCHED batch + its rows — CHEAP (g-jact).

    Single source of truth for "would ``recompute_opening_scores_if_needed`` serve
    this batch UNCHANGED": the registry fingerprint matches (graph/roots/config/
    model AND evidence-derivation/freshness-contract versions, all O(1)), there
    are no stale branch-key rows, and the partitioned cheap evidence signal holds
    (``_cheap_evidence_fresh``: per-user ``evidence_seq`` + global ``cache_epoch``
    + scoped shared digest on epoch drift). (Time-decay staleness is intentionally
    ignored — it perturbs scores by a small wall-clock amount, not by un-folded
    evidence, so gating on it would gut baseline coverage for no correctness
    benefit.)

    Cost: O(1) when the shared cache is quiescent (two integer reads + the
    branch-key check); the scoped shared digest over the batch's STORED scope when
    a shared write happened somewhere (still no session_moves scan and no
    python-chess normalize loop). The O(evidence) ``raw_evidence_inputs_digest``
    is NEVER computed here — it survives only on explicit/full rebuild paths and
    as a raw-mutation/audit reference. Fresh-v2 differential acceptance compares
    the derived overlay and score outputs, because a broad-only raw change may be
    irrelevant to an operational batch's exact dependency scope.

    False-negatives are allowed (harmless rebuild); NO false-positives (see
    ``_cheap_evidence_fresh``'s soundness note — a stale batch is never served
    as fresh).

    ``batch`` carries its own ``user_id`` / ``player_color``, so callers need not
    re-thread them. Mirrors the fast-path conditions in
    ``recompute_opening_scores_if_needed``; if that gate's freshness predicate
    changes, update this helper to match.
    """
    graph = get_opening_graph()
    routing_snapshot = load_strict_densified_edges(graph)
    registry_fingerprint = opening_score_inputs_fingerprint(
        graph, get_opening_roots(), routing_snapshot
    )
    if batch.registry_fingerprint != registry_fingerprint:
        return False
    if _batch_has_stale_branch_keys(rows):
        return False
    return _cheap_evidence_fresh(db, batch)


def proven_fresh_opening_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedOpeningScoreRow], bool]:
    """Non-blocking freshness verdict for the latest cached batch — NEVER touches
    the scheduler (no ``refresh_now``, no ``request_recompute``, no enqueue, no wait).

    Returns ``(batch, rows, is_fresh)``. ``is_fresh`` is True only when a batch
    exists AND ``_is_batch_fresh`` holds (see it for the predicate).

    Cost: one batch+rows read plus the cheap partitioned freshness check —
    O(1) counter reads when the shared cache is quiescent, the scoped shared
    digest otherwise; never the O(evidence) raw digest and never the ~2.6s
    python-chess overlay. Built for the session-start hot path, which must
    capture a confident baseline only when the cache is PROVABLY current and
    otherwise degrade to NULL without blocking.
    """
    batch, rows = list_cached_opening_scores(db, user_id, player_color)
    if batch is None:
        return None, [], False
    return batch, rows, _is_batch_fresh(db, batch, rows)


def list_position_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedPositionScoreRow]]:
    """All direct position rows for the latest batch of (user_id, player_color)."""
    _validate_player_color(player_color)
    view, rows = read_latest_group(
        db, user_id, player_color, "positions", order_by=("normalized_fen",)
    )
    return view, _snapshot_position_rows(rows)


def lookup_position_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    fens: Iterable[str],
) -> tuple[OpeningScoreBatch | None, dict[str, CachedPositionScoreRow]]:
    """Look up direct position rows for ``fens`` in the latest batch.

    Every incoming FEN is normalized to the 4-field read-model key before lookup
    (raw tree-UI FENs carry clocks), so transpositions and halfmove/fullmove
    differences resolve to the same row instead of silently missing. The returned
    map is keyed by normalized FEN and contains only FENs that have a persisted row.

    An absent entry is the read model's no-data representation, and the API layer
    decides how to render it: a normalized FEN that is in ``OpeningGraph`` but absent
    here is a static in-book no-evidence node (expected no-data); a normalized FEN
    absent from both graph and batch is outside the current connected scorer domain
    (also no-data). This repository does not consult the graph; it only resolves
    persisted rows by normalized key.
    """
    _validate_player_color(player_color)
    normalized = {_normalize_lookup_fen(fen) for fen in fens}
    if not normalized:
        return get_latest_opening_score_batch(db, user_id, player_color), {}
    view, rows = read_latest_group(
        db,
        user_id,
        player_color,
        "positions",
        on=lambda table: table.c.normalized_fen.in_(normalized),
    )
    snapshots = _snapshot_position_rows(rows)
    return view, {snapshot.normalized_fen: snapshot for snapshot in snapshots}


def ensure_tree_cache(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    graph: OpeningGraph,
    roots: OpeningRoots,
) -> tuple[int | None, datetime | None, str, str]:
    """Resolve the batch the ``/api/openings/tree`` read path will serve from, and
    fire the single stale-while-revalidate trigger for that request.

    Unlike the non-tree score readers, the tree CANNOT tolerate serving a registry-stale
    batch: a batch built before ``edges-v1`` carries zero ``opening_position_edges``
    rows, so plain background revalidation would render a book-only tree and silently
    hide the user's observed moves until a later recompute lands. Because the
    read-model schema version is folded into the registry fingerprint, that case is
    exactly "the latest batch's ``registry_fingerprint`` does not match the current
    one," so on the tree path we upgrade registry/schema drift from background
    revalidate to a BLOCKING bootstrap:

      - WARM-FRESH (a batch exists and its registry fingerprint matches): the edge
        rows are present, so schedule a coalesced BACKGROUND recompute (evidence /
        decay revalidation) and serve the cached batch immediately — non-blocking.
      - COLD (no batch) or registry/schema drift (predates ``edges-v1`` ⇒ no edge
        rows): BLOCK on ``refresh_now`` so the served tree carries its observed
        edges. ``refresh_now`` is serialized through the scheduler's single writer
        thread, so the recompute never runs on this request thread.

    Returns ``(batch_id, batch_computed_at, cache_state, current_registry)``.
    ``batch_id`` / ``batch_computed_at`` are a HINT: a publication committing right
    after this call retires that marker, so the route resolves its own fresh handle
    and anchors every payload read to it rather than trusting these scalars.
    ``current_registry`` is the registry fingerprint computed here, returned so the
    route can relabel ``cache_state`` against the marker it actually served without
    paying a second fingerprint pass.
    ``cache_state`` is diagnostic for the route timing log: ``"warm_fresh"`` (served
    cached, background revalidate), ``"bootstrapped"`` (blocked on a recompute that
    left a current-registry batch — cold-with-evidence or registry/schema drift,
    edges now present), ``"book_only"`` (``refresh_now`` reached quiescence but wrote
    no batch — a user with no evidence), or ``"bootstrap_timeout"`` (``refresh_now``
    timed out and the latest batch is still missing or registry-stale, so this one
    request degrades to a book-only tree while the background recompute finishes).

    A pathologically heavy user whose bootstrap ``refresh_now`` times out is served
    the registry-stale batch for that one request (the observed-edge prefetch finds no
    matching rows ⇒ book-only); the background recompute finishes and the next read
    is correct and fast. That rare, logged degradation is preferred over serving a
    wrong tree on every warm read.
    """
    _validate_player_color(player_color)
    # Lazy import mirrors load_cached_rows: opening_score_scheduler imports this
    # module at load, so a module-level import would create a cycle.
    from app.opening_score_scheduler import (
        OpeningScoreTrigger,
        refresh_now,
        request_recompute,
    )

    routing_snapshot = load_strict_densified_edges(graph)
    current_registry = opening_score_inputs_fingerprint(
        graph, roots, routing_snapshot
    )
    batch = get_latest_opening_score_batch(db, user_id, player_color)
    warm_fresh = batch is not None and batch.registry_fingerprint == current_registry
    if warm_fresh:
        request_recompute(
            user_id, player_color, source=OpeningScoreTrigger.TREE_READER_WARM
        )
        cache_state = "warm_fresh"
    elif batch is None and not has_opening_evidence(db, user_id, player_color):
        # A user with no opening evidence has no observed moves to hide, so a
        # book-only tree is the correct AND complete result — there is nothing to
        # bootstrap. Short-circuit to "book_only" WITHOUT refresh_now: a blocking
        # refresh_now here would enqueue an immediate recompute and AWAIT the single
        # serialized scheduler worker, so even though the no-evidence recompute is
        # itself a no-op, this read could still sit up to TREE_BOOTSTRAP_TIMEOUT
        # behind another user's in-flight recompute. This mirrors
        # resolve_tree_cache_state's no-evidence "warm" and keeps that path fast.
        cache_state = "book_only"
    else:
        refreshed = refresh_now(
            user_id,
            player_color,
            timeout=TREE_BOOTSTRAP_TIMEOUT,
            source=OpeningScoreTrigger.TREE_READER_BOOTSTRAP,
        )
        if not refreshed:
            logger.warning(
                "tree_cache_bootstrap_timeout user_id=%s player_color=%s",
                user_id,
                player_color,
            )
        batch = get_latest_opening_score_batch(db, user_id, player_color)
        # The bootstrap genuinely succeeded only if it left a batch whose registry
        # matches the current one (so it carries this read model's edge rows). A
        # timed-out refresh can leave the latest batch still registry-stale/edgeless
        # — that single request degrades to a book-only tree, so report it distinctly
        # ("bootstrap_timeout") rather than claiming a clean "bootstrapped" run. A
        # quiescent refresh that simply wrote no batch is a genuine no-evidence user
        # ("book_only").
        if batch is not None and batch.registry_fingerprint == current_registry:
            cache_state = "bootstrapped"
        elif refreshed:
            cache_state = "book_only"
        else:
            cache_state = "bootstrap_timeout"
    if batch is None:
        return None, None, cache_state, current_registry
    return batch.id, batch.computed_at, cache_state, current_registry


@dataclass(frozen=True, slots=True)
class TreeCacheStatus:
    """What the ``/api/openings/tree/status`` poll learns about the latest batch."""

    state: str
    scores_updating: bool
    batch_computed_at: datetime | None


def resolve_tree_cache_state(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    graph: OpeningGraph,
    roots: OpeningRoots,
) -> TreeCacheStatus:
    """Cheap, non-blocking cache-state probe for the ``/api/openings/tree/status``
    poll — the read-side signal that lets the UI show an explicit one-time
    "Setting up your opening tree…" state instead of a silent ~22s spinner.

    ``state`` is ``"warm"`` | ``"building"`` | ``"cold"``, from ONE indexed batch
    lookup plus one indexed counter read for ``scores_updating`` (or, only when there
    is no batch, one ``limit=1`` evidence existence check). It
    NEVER builds the evidence overlay and NEVER calls ``refresh_now``, so it cannot
    trigger the blocking bootstrap that ``ensure_tree_cache`` performs on the read
    path:

      - ``"warm"`` — a current-registry batch already exists (``/tree`` serves it
        and only background-revalidates), OR there is no batch and the user has no
        opening evidence at all. The latter's tree is correctly book-only and
        ``/tree`` is fast for them (``recompute_opening_scores_if_needed`` writes no
        batch for a no-evidence user, so a poll would otherwise never flip to warm);
        reporting warm lets the UI load ``/tree`` directly.
      - ``"cold"`` / ``"building"`` — no current-registry batch yet but a recompute
        WILL produce one (cold-with-evidence, or a registry/schema-stale batch that
        ``recompute_opening_scores_if_needed`` always rebuilds). Fire the BACKGROUND
        scheduler trigger (``request_recompute``, never ``refresh_now``) so the
        bootstrap runs off the request thread, and report ``"cold"`` when this poll
        just kicked it off or ``"building"`` when work was already scheduled. Firing
        only when nothing is scheduled avoids redundant coalesced re-enqueues, and a
        failed/lost recompute is simply re-fired by the next poll.

    ``scores_updating`` (see ``batch_misses_evidence``) is independent of ``state``: a
    warm batch can still miss the latest games. It requests a recompute under the same
    only-when-nothing-is-scheduled rule, so a run lost to a restart cannot leave the
    client polling for scores that never come.
    """
    _validate_player_color(player_color)
    # Lazy import mirrors ensure_tree_cache: opening_score_scheduler imports this
    # module at load, so a module-level import would create a cycle.
    from app.opening_score_scheduler import (
        OpeningScoreTrigger,
        is_recompute_scheduled,
        request_recompute,
    )

    routing_snapshot = load_strict_densified_edges(graph)
    current_registry = opening_score_inputs_fingerprint(
        graph, roots, routing_snapshot
    )
    batch = get_latest_opening_score_batch(db, user_id, player_color)
    scores_updating = batch_misses_evidence(db, batch)

    def status(state: str) -> TreeCacheStatus:
        return TreeCacheStatus(
            state=state,
            scores_updating=scores_updating,
            batch_computed_at=batch.computed_at if batch is not None else None,
        )

    if batch is not None and batch.registry_fingerprint == current_registry:
        if scores_updating and not is_recompute_scheduled(user_id, player_color):
            request_recompute(
                user_id, player_color, source=OpeningScoreTrigger.TREE_STATUS_WARM
            )
        return status("warm")
    if batch is None and not has_opening_evidence(db, user_id, player_color):
        return status("warm")
    already_scheduled = is_recompute_scheduled(user_id, player_color)
    if not already_scheduled:
        request_recompute(
            user_id, player_color, source=OpeningScoreTrigger.TREE_STATUS_BOOTSTRAP
        )
    return status("building" if already_scheduled else "cold")


def lookup_position_scores_for_batch(
    db: Session,
    handle: ScoreHandle,
    fens: Iterable[str],
) -> dict[str, CachedPositionScoreRow]:
    """Look up direct position rows for ``fens`` within one exact marker.

    Like ``lookup_position_scores`` but takes the already-resolved ``ScoreHandle``
    (the tree route resolves it once per attempt) instead of re-querying the latest
    batch, so it neither re-triggers the scheduler nor touches an ORM batch row
    after the route's ``db.rollback()``. Marker identity is joined into the SAME
    statement, so raising ``RetiredScoreHandle`` here is the reader's proof that a
    publication landed mid-read — never an empty result. Every incoming FEN is
    normalized to the 4-field read-model key before lookup; the returned map is
    keyed by normalized FEN and contains only FENs that have a persisted row.
    """
    normalized = {_normalize_lookup_fen(fen) for fen in fens}
    if not normalized:
        return {}
    rows = read_group(
        db,
        handle,
        "positions",
        on=lambda table: table.c.normalized_fen.in_(normalized),
    )
    snapshots = _snapshot_position_rows(rows)
    return {snapshot.normalized_fen: snapshot for snapshot in snapshots}


def _edge_evidence_from_row(row) -> EdgeEvidence:
    """Reconstruct an ``EdgeEvidence`` from one persisted edge row.

    The tree never reads quality, so the reconstructed ``EdgeEvidence`` carries
    ``quality_sum=0.0, quality_count=0`` (the columns are not persisted; see
    ``OpeningPositionEdge``). ``session_ids`` is not persisted either, so it is empty
    here whatever ``traversal_count`` says.
    """
    return EdgeEvidence(
        parent_fen=row.parent_fen,
        child_fen=row.child_fen,
        uci=row.uci,
        traversal_count=row.traversal_count,
        live_attempts=row.live_attempts,
        live_passes=row.live_passes,
        live_fails=row.live_fails,
        quality_sum=0.0,
        quality_count=0,
    )


def lookup_observed_edges_for_parent(
    db: Session,
    handle: ScoreHandle,
    parent_fen: str,
) -> list[EdgeEvidence]:
    """Observed edges out of ``parent_fen`` for one exact marker, as ``EdgeEvidence``.

    Reads via the identity index of whichever format the marker names — the legacy
    ``(batch_id, parent_fen)`` prefix or the current ``(user_id, player_color,
    parent_fen)`` prefix. ``parent_fen`` is the normalized 4-field key the edges
    were stored under, matching the builder's ``norm_fen``, so no renormalization.
    Raises ``RetiredScoreHandle`` if the marker retired mid-read.
    """
    rows = read_group(
        db, handle, "edges", on=lambda table: table.c.parent_fen == parent_fen
    )
    return [_edge_evidence_from_row(row) for row in rows]


# Max parents per ``parent_fen IN (...)`` chunk. The visible node set is small by
# construction (~tens), so a wave is normally a single chunk; this only splits the
# rare pathological wave, for SQLite's bound-parameter cap (tests run on SQLite;
# Postgres is unaffected). The marker-rooted read binds each chunk TWICE, once per
# format's ON clause, so a full chunk is ~1800 parameters: far under the 500k this
# SQLite is built with, but twice the headroom this number was originally chosen
# for against the historical 999 default. Exported so the tree builder can count
# the actual number of chunked SELECTs a wave issues (each chunk is one DB
# round-trip).
OBSERVED_EDGE_PARENT_CHUNK_SIZE = 900


def _chunked(items: list[str], size: int) -> Iterable[list[str]]:
    """Yield ``items`` in lists of at most ``size`` (defensive SQLite param cap)."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def observed_edge_parent_chunk_count(n_parents: int) -> int:
    """Number of chunked SELECTs ``lookup_observed_edges_for_parents`` issues for
    ``n_parents`` distinct parents (one DB round-trip per chunk). Zero for an empty
    set; the tree builder uses this to count actual queries, not waves."""
    if n_parents <= 0:
        return 0
    return -(-n_parents // OBSERVED_EDGE_PARENT_CHUNK_SIZE)


def lookup_observed_edges_for_parents(
    db: Session,
    handle: ScoreHandle,
    parent_fens: Iterable[str],
) -> dict[str, list[EdgeEvidence]]:
    """Observed edges for a SPECIFIC set of parents in one batch, indexed by
    normalized parent FEN.

    Bounded by the visible node set (line ∪ frontier) the tree builder will actually
    visit, so it fetches ~tens of rows instead of the whole batch (g-0qe6 Option B,
    superseding the whole-batch eager load that pulled a high-history user's ENTIRE
    edge history across the remote-DB RTT). Reads via the ``(batch_id, parent_fen)``
    left prefix of the unique index backing
    ``uq_opening_position_edges_batch_parent_child``, using ``parent_fen IN (...)``.

    Keys are the persisted ``parent_fen`` (normalized 4-field, matching the builder's
    ``norm_fen``). A requested parent with no observed edges is simply absent from the
    map, so callers should use ``.get(norm_fen, [])``.
    """
    fens = {f for f in parent_fens}
    if not fens:
        return {}
    edges_by_parent: dict[str, list[EdgeEvidence]] = {}
    # The set is small by construction (visible nodes), so this is usually a single
    # chunk; chunk defensively for SQLite's ~999-bound-parameter cap (see
    # OBSERVED_EDGE_PARENT_CHUNK_SIZE; tests run on SQLite, Postgres is unaffected).
    for chunk in _chunked(sorted(fens), OBSERVED_EDGE_PARENT_CHUNK_SIZE):
        rows = read_group(
            db, handle, "edges", on=lambda table: table.c.parent_fen.in_(chunk)
        )
        for row in rows:
            edges_by_parent.setdefault(row.parent_fen, []).append(
                _edge_evidence_from_row(row)
            )
    return edges_by_parent


def list_opening_score_candidate_pairs(
    db: Session,
    *,
    user_id: int | None = None,
    player_color: PlayerColor | None = None,
    limit: int | None = None,
) -> list[tuple[int, str]]:
    if player_color is not None:
        _validate_player_color(player_color)
    if limit is not None and limit < 0:
        raise ValueError("limit must be >= 0")

    # Session-scoped arms mirror the overlay/digest eligibility gate so that
    # "has evidence" ⇔ "the overlay would produce at least one row". Manual
    # blunders (no source session) are always eligible, matching the
    # ``gs.id IS NULL`` branch in the overlay/digest.
    sql_parts = [
        f"""
        SELECT pairs.user_id, pairs.player_color
        FROM (
            SELECT DISTINCT gs.user_id AS user_id, gs.player_color AS player_color
            FROM session_moves sm
            JOIN game_sessions gs ON gs.id = sm.session_id
            WHERE sm.fen_before IS NOT NULL
              AND gs.session_mode IN ('normal', 'drill')
              AND {SESSION_EVIDENCE_ELIGIBLE_SQL}

            UNION

            SELECT DISTINCT b.user_id AS user_id, p.active_color AS player_color
            FROM blunders b
            JOIN positions p ON p.id = b.position_id
            WHERE b.source_session_id IS NULL

            UNION

            SELECT DISTINCT b.user_id AS user_id, gs.player_color AS player_color
            FROM blunders b
            LEFT JOIN game_sessions gs ON gs.id = b.source_session_id
            WHERE gs.player_color IS NOT NULL
              AND gs.session_mode IN ('normal', 'drill')
              AND {SESSION_EVIDENCE_ELIGIBLE_SQL}
        ) pairs
    """
    ]
    filters: list[str] = []
    params: dict[str, int | str] = {}
    if user_id is not None:
        filters.append("pairs.user_id = :user_id")
        params["user_id"] = user_id
    if player_color is not None:
        filters.append("pairs.player_color = :player_color")
        params["player_color"] = player_color
    if filters:
        sql_parts.append("        WHERE " + "\n          AND ".join(filters))
    sql_parts.append("        ORDER BY pairs.user_id ASC, pairs.player_color ASC")
    if limit is not None:
        sql_parts.append("        LIMIT :limit")
        params["limit"] = limit

    rows = db.execute(text("\n".join(sql_parts)), params).fetchall()
    return [(int(row[0]), str(row[1])) for row in rows]


def has_opening_evidence(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> bool:
    return bool(
        list_opening_score_candidate_pairs(
            db,
            user_id=user_id,
            player_color=player_color,
            limit=1,
        )
    )


def recompute_opening_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    *,
    storage_format: StorageFormat | None = None,
    overlay: EvidenceOverlay | None = None,
    freshness: FreshnessSnapshot | None = None,
    computed_at: datetime | None = None,
    row_isolation: RowIsolationTelemetry | None = None,
    routing_snapshot: DensifiedEdges | None = None,
) -> OpeningScoreBatch:
    """Atomically publish one full score/position/edge generation.

    CPU scoring finishes before staging starts. Typed coverage failures are already
    represented as omitted rows by ``_build_cached_scores``; any other calculation
    or persistence failure keeps the previous generation visible and rolls back the
    new one. A generation with zero score rows is valid and current.
    """
    _validate_player_color(player_color)
    # Resolved in the BODY, not as a def-time default: a def-time default is bound
    # at import and no test fixture could reach it.
    if storage_format is None:
        storage_format = default_storage_format()
    if overlay is not None and freshness is None:
        # A prebuilt overlay reflects a specific raw-input snapshot. Deriving the
        # freshness bundle here — after the overlay was built elsewhere — could
        # stamp a signal NEWER than the scored overlay if evidence changed in
        # between, letting a later read fast-path over stale scores. Callers that
        # pass an overlay must pass the matching FreshnessSnapshot (sampled before
        # their overlay evidence read). Checked before any side effects
        # (generation reservation) so misuse cannot leave dangling state.
        raise ValueError("freshness snapshot is required when overlay is provided")
    graph = get_opening_graph()
    if routing_snapshot is None:
        routing_snapshot = load_strict_densified_edges(graph)
    roots = get_opening_roots()
    generation = reserve_opening_score_generation(db, user_id, player_color)
    if freshness is None:
        # Capture the freshness bundle BEFORE building the overlay so the stored
        # fingerprint/signal can never be newer than the scored inputs. If
        # evidence changes in the gap, the overlay is at-or-newer than the stamp,
        # so the next read recomputes (at most one redundant pass) rather than
        # fast-pathing over stale scores.
        freshness = capture_freshness_snapshot(
            db,
            user_id,
            player_color,
            routing_snapshot=routing_snapshot,
        )
    if overlay is None:
        overlay = overlay_evidence(db, user_id, player_color, graph)
    # Release the checked-out DB connection before the CPU-heavy scoring pass.
    # Without this, repeated requests can sit idle in transaction and exhaust
    # the pool while score computation is still running.
    db.rollback()
    # Sample computed_at AFTER the fingerprint + overlay reads (or the prebuilt
    # overlay the caller passed) so it remains an UPPER BOUND on the evidence
    # reflected in this batch, not a lower bound (g-mxeo). Session baselines no
    # longer infer freshness from this wall-clock value: g-f3m4 proves both batch
    # currency and session-start evidence identity with durable watermarks. A
    # caller that passes an explicit computed_at (tests / controlled ordering)
    # keeps its value.
    if computed_at is None:
        computed_at = _utcnow()
    if row_isolation is None:
        row_isolation = RowIsolationTelemetry()
    scores, position_scores = _build_cached_scores(
        player_color,
        graph,
        overlay,
        roots,
        computed_at,
        routing_snapshot,
        row_isolation=row_isolation,
    )

    batch = OpeningScoreBatch(
        user_id=user_id,
        player_color=player_color,
        generation=generation,
        registry_fingerprint=opening_score_inputs_fingerprint(
            graph, roots, routing_snapshot
        ),
        inputs_fingerprint=freshness.inputs_fingerprint,
        evidence_seq=freshness.evidence_seq,
        cache_epoch=freshness.cache_epoch,
        scoped_shared_digest=freshness.scoped_shared_digest,
        computed_at=computed_at,
    )

    payload = ScorePayload(
        roots=tuple(
            dict(
                opening_key=score.opening_key,
                opening_name=score.opening_name,
                opening_family=score.opening_family,
                opening_score=score.opening_score,
                confidence=score.confidence,
                coverage=score.coverage,
                weighted_depth=score.weighted_depth,
                sample_size=score.sample_size,
                game_count=score.game_count,
                last_practiced_at=score.last_practiced_at,
                strongest_branch_name=(
                    score.strongest_branch.opening_name if score.strongest_branch else None
                ),
                strongest_branch_key=(
                    score.strongest_branch.opening_key if score.strongest_branch else None
                ),
                strongest_branch_score=(
                    score.strongest_branch.value if score.strongest_branch else None
                ),
                weakest_branch_name=(
                    score.weakest_branch.opening_name if score.weakest_branch else None
                ),
                weakest_branch_key=(
                    score.weakest_branch.opening_key if score.weakest_branch else None
                ),
                weakest_branch_score=score.weakest_branch.value if score.weakest_branch else None,
                underexposed_branch_name=(
                    score.underexposed_branch.opening_name if score.underexposed_branch else None
                ),
                underexposed_branch_key=(
                    score.underexposed_branch.opening_key if score.underexposed_branch else None
                ),
                underexposed_branch_value=(
                    score.underexposed_branch.value if score.underexposed_branch else None
                ),
            )
            for score in scores
        ),
        positions=tuple(
            {
                "normalized_fen": position.normalized_fen,
                "in_book": position.in_book,
                "has_evidence": position.has_evidence,
                "opening_score": position.opening_score,
                "confidence": position.confidence,
                "coverage": position.coverage,
                "weighted_depth": position.weighted_depth,
                "sample_size": position.sample_size,
                "game_count": position.game_count,
                "last_practiced_at": position.last_practiced_at,
            }
            for position in position_scores
        ),
        edges=tuple(
            {
                "parent_fen": edge.parent_fen,
                "child_fen": edge.child_fen,
                "uci": edge.uci,
                "traversal_count": edge.traversal_count,
                "live_attempts": edge.live_attempts,
                "live_passes": edge.live_passes,
                "live_fails": edge.live_fails,
            }
            for edge in overlay.edges.values()
        ),
        scope=tuple(
            {"kind": kind, "fen": fen}
            for kind, fens in (("raw", freshness.shared_raw_fens),
                               ("norm", freshness.shared_norm_fens))
            for fen in sorted(set(fens))
        ),
    )
    return publish_scores(db, batch, payload, storage_format=storage_format)


def ensure_opening_scores(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> tuple[BatchView | None, list[CachedOpeningScoreRow]]:
    batch, rows = list_cached_opening_scores(db, user_id, player_color)
    if batch is not None:
        return batch, rows
    if not has_opening_evidence(db, user_id, player_color):
        return None, []
    try:
        recompute_opening_scores(db, user_id, player_color)
    except PublicationSuperseded:
        pass  # A covering publisher won; reload through the ordinary reader.
    return list_cached_opening_scores(db, user_id, player_color)


class RecomputeDisposition(str, Enum):
    """What ``recompute_opening_scores_if_needed`` actually DID — closed vocabulary.

    ``OpeningScoreBatch | None`` cannot distinguish a cached fast return from a real
    rebuild: both successful paths return a batch. The scheduler needs that
    distinction to label its run outcome and to decide whether the run is part of the
    worker-cost distribution (g-score-queue-timing), and inferring it from batch
    presence / generation / timing / "did the analytics event fire" is exactly the
    guesswork this enum removes.
    """

    REBUILT = "rebuilt"
    CACHED = "cached"
    SUPERSEDED = "superseded"
    NO_EVIDENCE = "no_evidence"


# Dominant trigger reasons for an actual rebuild, in the priority order
# ``recompute_opening_scores_if_needed`` resolves them. Also the closed set the
# ``reason`` property of ``opening_scores_recomputed`` can carry.
RecomputeReason = Literal[
    "cache_miss",
    "registry_drift",
    "stale_branch_keys",
    "evidence_change",
    "decay_staleness",
]
_REBUILD_REASONS: frozenset[str] = frozenset(
    {
        "cache_miss",
        "registry_drift",
        "stale_branch_keys",
        "evidence_change",
        "decay_staleness",
    }
)


@dataclass(frozen=True, slots=True)
class OpeningScoreRecomputeResult:
    """Explicit outcome of one ``recompute_opening_scores_if_needed`` call.

    Invariants (enforced in ``__post_init__``, so an impossible combination cannot
    be constructed and downstream readers never have to re-derive the outcome):

      - ``rebuilt``     → a batch, one of ``_REBUILD_REASONS``, and an isolation
        summary for the completed calculation;
      - ``cached`` / ``superseded`` → a batch, no reason, no isolation summary;
      - ``no_evidence`` → no batch, no reason, and no isolation summary.

    A ``failed`` run is NOT representable here: an exception stays exceptional and
    the scheduler maps it to its fourth operational outcome (see
    ``opening_score_scheduler._run_one``).
    """

    disposition: RecomputeDisposition
    batch: BatchView | None
    reason: RecomputeReason | None = None
    row_isolation: RowIsolationSummary | None = None

    def __post_init__(self) -> None:
        # Close the vocabulary before the per-disposition checks: without this an
        # unknown value would fall through every branch below and be accepted as if
        # it were ``no_evidence``, which is how a presence-inference bug re-enters.
        # Equivalent string values normalise so downstream ``is`` comparisons hold.
        try:
            disposition = RecomputeDisposition(self.disposition)
        except ValueError:
            raise ValueError(
                f"unknown recompute disposition {self.disposition!r}"
            ) from None
        if disposition is not self.disposition:
            object.__setattr__(self, "disposition", disposition)
        if self.disposition is RecomputeDisposition.REBUILT:
            if self.batch is None:
                raise ValueError("rebuilt recompute result requires a batch")
            if self.reason not in _REBUILD_REASONS:
                raise ValueError(
                    f"rebuilt recompute result requires a rebuild reason, got {self.reason!r}"
                )
            if self.row_isolation is None:
                raise ValueError("rebuilt recompute result requires row isolation")
            return
        if self.reason is not None:
            raise ValueError(
                f"{self.disposition.value} recompute result must carry no rebuild reason"
            )
        if self.row_isolation is not None:
            raise ValueError(
                f"{self.disposition.value} recompute result must carry no row isolation"
            )
        if self.disposition in {RecomputeDisposition.CACHED, RecomputeDisposition.SUPERSEDED}:
            if self.batch is None:
                raise ValueError(f"{self.disposition.value} recompute result requires the existing batch")
            return
        if self.batch is not None:
            raise ValueError("no_evidence recompute result must carry no batch")


def _emit_opening_scores_recomputed(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
    batch: OpeningScoreBatch,
    *,
    duration_ms: float,
    reason: str,
    cache_miss: bool,
    registry_drift: bool,
    stale_branch_keys: bool,
    evidence_change: bool,
    decay_staleness: bool,
    freshness_capture: FreshnessCapturePath,
    replay_cache_stats: ReplayCacheStats,
    row_isolation: RowIsolationSummary,
) -> None:
    """Emit the ``opening_scores_recomputed`` perf event for a real recompute.

    Fires ONLY for an actual rebuild — never for a ``cached``, ``superseded`` or ``no_evidence``
    disposition.

    ``duration_ms`` stays the narrow actual-rebuild span measured by the caller
    inside ``recompute_opening_scores_if_needed``. The scheduler-side queue/worker
    decomposition (g-score-queue-timing) is snapshotted here, at function ENTRY —
    before the analytics-only ``batch_size`` count query — so ``worker_compute_ms``
    covers worker start through a durable batch (commit + post-commit pruning) and
    excludes this function's own telemetry overhead.

    A direct/offline/test call has no scheduler run context: the event still fires,
    stamped ``scheduler_timed=False`` with no fabricated queue values, and
    production queries filter on ``scheduler_timed = true``.

    ``freshness_capture`` is always present and distinguishes the normal
    no-full-digest path from each conservative fallback reason. In particular,
    fallback runs pay both the full digest and (for drift) a discarded overlay,
    so this property is the production attribution for unexpected duration.

    Best-effort: a count/timing/analytics failure must never break the scheduler
    worker or alter the durable batch (``capture`` already swallows its own errors;
    the count query and the timing snapshot are guarded too). Runs only on the
    serialized recompute worker, off the request hot path.
    """
    # Function-local import: opening_score_scheduler imports THIS module at load,
    # so a module-level import would create a cycle (same lazy pattern as the
    # reader functions' scheduler imports above).
    try:
        from app.opening_score_scheduler import current_run_timing

        timing = current_run_timing()
    except Exception:
        logger.debug("opening_scores_recomputed timing snapshot failed", exc_info=True)
        timing = None
    try:
        # Marker-anchored, so the count belongs to THIS generation in either
        # storage format. Materializing the rows instead of COUNT(*) is deliberate:
        # the named-root set is bounded by the opening registry, this runs on the
        # serialized worker off the request path, and it keeps one reader shape.
        # A retired marker raises and is swallowed below, exactly like a failed
        # count was before.
        batch_size = len(read_group(db, ScoreHandle.from_batch(batch), "roots"))
    except Exception:
        logger.debug("opening_scores_recomputed batch_size query failed", exc_info=True)
        batch_size = None
    properties = {
        "duration_ms": duration_ms,
        "reason": reason,
        "cache_miss": cache_miss,
        "registry_drift": registry_drift,
        "stale_branch_keys": stale_branch_keys,
        "evidence_change": evidence_change,
        "decay_staleness": decay_staleness,
        "batch_size": batch_size,
        "player_color": player_color,
        "scheduler_timed": timing is not None,
        "freshness_capture": freshness_capture,
        "row_isolation_version": 1,
        "row_isolation_outcome": row_isolation.outcome,
        "omitted_root_row_count": row_isolation.omitted_root_row_count,
        "omitted_position_row_count": row_isolation.omitted_position_row_count,
        "opportunity_invariant_count": row_isolation.opportunity_invariant_count,
        "report_fold_bounds_count": row_isolation.report_fold_bounds_count,
    }
    properties.update(replay_cache_telemetry(replay_cache_stats))
    if timing is not None:
        properties.update(timing)
    capture(str(user_id), "opening_scores_recomputed", properties)


def _offer_history_check(
    user_id: int,
    player_color: PlayerColor,
    overlay: EvidenceOverlay,
    freshness: FreshnessSnapshot,
) -> None:
    """Let the in-memory opening history be compared with this full rebuild (g-6qwoj).

    Hands the finished overlay to a background worker and returns. The scoped lane scores
    from ``app.opening_history``; this recompute reads everything from the database, so it
    is the independent answer to compare with.
    """
    # Function-local import: opening_history_worker imports THIS module at load.
    from app.opening_history_worker import enqueue_history_check

    enqueue_history_check(
        user_id,
        player_color,
        overlay,
        evidence_seq=freshness.evidence_seq,
        cache_epoch=freshness.cache_epoch,
    )


def recompute_opening_scores_if_needed(
    db: Session,
    user_id: int,
    player_color: PlayerColor,
) -> OpeningScoreRecomputeResult:
    """Single recompute-decision function — the only reader-driven path that may
    write a batch, run exclusively on the scheduler's serialized worker.

    Returns an explicit ``OpeningScoreRecomputeResult``, never a bare batch: the
    scheduler and the analytics surface must be able to tell a real rebuild from a
    cached fast return without inferring it from batch presence (see
    ``RecomputeDisposition``). Every normal exit constructs one; an exception stays
    exceptional and the scheduler labels it ``failed``.

    Recomputes when any of the following holds, else reuses the current batch:
      - cache miss (no batch) and the user has opening evidence,
      - the cheap evidence signal reports a change (``_cheap_evidence_fresh``:
        per-user seq / shared epoch / scoped shared digest — g-jact), gated by
        the time-decay interval when nothing else changed,
      - the ``registry_fingerprint`` drifted (graph/roots/config/model/evidence
        versions),
      - the batch has legacy/stale branch-key rows.

    Actual rebuilds normally capture the overlay against the partitioned
    freshness signal and leave the optional full raw ``inputs_fingerprint``
    NULL. They pay the O(evidence) raw digest only as a conservative fallback
    when the shared epoch is unavailable or the operational capture drifts.
    The fast cached-batch return pays neither capture.

    Emits ``opening_scores_recomputed`` (with timing + the trigger reason) ONLY
    when an actual recompute runs — never on the fast cached-batch return.
    """
    now = datetime.now(timezone.utc)
    graph = get_opening_graph()
    routing_snapshot = load_strict_densified_edges(graph)
    registry_fingerprint = opening_score_inputs_fingerprint(
        graph, get_opening_roots(), routing_snapshot
    )

    batch, rows = list_cached_opening_scores(db, user_id, player_color)

    if batch is None:
        if not has_opening_evidence(db, user_id, player_color):
            return OpeningScoreRecomputeResult(
                disposition=RecomputeDisposition.NO_EVIDENCE, batch=None
            )
        started = time.monotonic()
        # Capture one matched overlay + lower-bound operational freshness proof.
        # The stable path skips the redundant full raw-evidence digest; a race
        # falls back to the legacy full-snapshot-before-overlay sequence.
        freshness, overlay, freshness_capture = _capture_operational_rebuild_inputs(
            db, user_id, player_color, graph, routing_snapshot
        )
        # Do NOT pass computed_at=now: the writer samples it AFTER the freshness
        # + overlay reads above so it stays an upper bound on the batch's evidence
        # (g-mxeo). ``now`` is kept only for the decay-staleness gate below.
        row_isolation = RowIsolationTelemetry()
        try:
            result = recompute_opening_scores(
                db,
                user_id,
                player_color,
                overlay=overlay,
                freshness=freshness,
                row_isolation=row_isolation,
                routing_snapshot=routing_snapshot,
            )
        except PublicationSuperseded as exc:
            return OpeningScoreRecomputeResult(
                disposition=RecomputeDisposition.SUPERSEDED,
                batch=BatchView.from_batch(exc.batch),
            )
        isolation_summary = row_isolation.snapshot()
        _emit_opening_scores_recomputed(
            db,
            user_id,
            player_color,
            result,
            duration_ms=round((time.monotonic() - started) * 1000, 3),
            reason="cache_miss",
            cache_miss=True,
            registry_drift=False,
            stale_branch_keys=False,
            evidence_change=False,
            decay_staleness=False,
            freshness_capture=freshness_capture,
            replay_cache_stats=overlay.replay_cache_stats,
            row_isolation=isolation_summary,
        )
        _offer_history_check(user_id, player_color, overlay, freshness)
        return OpeningScoreRecomputeResult(
            disposition=RecomputeDisposition.REBUILT,
            batch=BatchView.from_batch(result),
            reason="cache_miss",
            row_isolation=isolation_summary,
        )

    registry_drift = batch.registry_fingerprint != registry_fingerprint
    stale_branch_keys = _batch_has_stale_branch_keys(rows)
    # Cheap partitioned signal in place of the old unconditional raw-digest
    # fast-gate (g-jact). Skipped when registry/branch-key drift already forces
    # a rebuild: under shared-cache churn the check's scoped-digest tier is real
    # work, and its verdict would be moot. The analytics flag then reports False
    # — "not the trigger", matching the reason priority — rather than "checked
    # and changed".
    evidence_change = (
        not registry_drift
        and not stale_branch_keys
        and not _cheap_evidence_fresh(db, batch)
    )
    decay_staleness = False

    if not registry_drift and not stale_branch_keys and not evidence_change:
        # Inputs/registry/config unchanged → overlay provably identical. Serve the
        # cached batch WITHOUT building the overlay, unless the batch is stale
        # enough that wall-clock time decay should be re-applied. Reuse
        # empty-but-valid snapshots too, else they re-append on every refresh.
        computed_at = batch.computed_at
        if computed_at.tzinfo is None:
            computed_at = computed_at.replace(tzinfo=timezone.utc)
        decay_staleness = computed_at < now - OPENING_SCORE_DECAY_RECOMPUTE_INTERVAL
        if not decay_staleness:
            return OpeningScoreRecomputeResult(
                disposition=RecomputeDisposition.CACHED, batch=batch
            )

    # Trigger reason in priority order (the dominant cause of THIS recompute).
    if registry_drift:
        reason = "registry_drift"
    elif stale_branch_keys:
        reason = "stale_branch_keys"
    elif evidence_change:
        reason = "evidence_change"
    else:
        reason = "decay_staleness"

    # Change / registry drift / stale branch keys / decay-staleness: capture one
    # matched overlay + lower-bound operational freshness proof. The stable path
    # skips the redundant full raw-evidence digest; a race falls back to it.
    started = time.monotonic()
    freshness, overlay, freshness_capture = _capture_operational_rebuild_inputs(
        db, user_id, player_color, graph, routing_snapshot
    )
    # As in the cache-miss branch: let the writer sample computed_at after these
    # reads so it remains an evidence-read upper bound (g-mxeo). ``now`` above is
    # for the decay-staleness gate only.
    row_isolation = RowIsolationTelemetry()
    try:
        result = recompute_opening_scores(
            db,
            user_id,
            player_color,
            overlay=overlay,
            freshness=freshness,
            row_isolation=row_isolation,
            routing_snapshot=routing_snapshot,
        )
    except PublicationSuperseded as exc:
        return OpeningScoreRecomputeResult(
            disposition=RecomputeDisposition.SUPERSEDED,
            batch=BatchView.from_batch(exc.batch),
        )
    isolation_summary = row_isolation.snapshot()
    _emit_opening_scores_recomputed(
        db,
        user_id,
        player_color,
        result,
        duration_ms=round((time.monotonic() - started) * 1000, 3),
        reason=reason,
        cache_miss=False,
        registry_drift=registry_drift,
        stale_branch_keys=stale_branch_keys,
        evidence_change=evidence_change,
        decay_staleness=decay_staleness,
        freshness_capture=freshness_capture,
        replay_cache_stats=overlay.replay_cache_stats,
        row_isolation=isolation_summary,
    )
    _offer_history_check(user_id, player_color, overlay, freshness)
    return OpeningScoreRecomputeResult(
        disposition=RecomputeDisposition.REBUILT,
        batch=BatchView.from_batch(result),
        reason=reason,
        row_isolation=isolation_summary,
    )
