from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql import func
from sqlalchemy.sql.functions import FunctionElement


class statement_timestamp(FunctionElement):  # noqa: N801 (renders as a SQL function)
    """Wall-clock time of the CURRENT STATEMENT, as a dialect-portable DDL default.

    Postgres' ``now()`` is TRANSACTION-start time, so a row inserted by a request
    that waited on a row lock would be stamped seconds before the insert actually
    happened. This renders ``statement_timestamp()`` on Postgres and falls back to
    ``CURRENT_TIMESTAMP`` elsewhere (SQLite has no ``statement_timestamp``), so the
    same metadata emits valid, equivalent DDL on both dialects.
    """

    type = DateTime(timezone=True)
    name = "statement_timestamp"
    inherit_cache = True


@compiles(statement_timestamp)
def _compile_statement_timestamp_default(element, compiler, **kw) -> str:
    return "CURRENT_TIMESTAMP"


@compiles(statement_timestamp, "postgresql")
def _compile_statement_timestamp_postgresql(element, compiler, **kw) -> str:
    return "statement_timestamp()"


def encode_uci_line(line: list[str] | None) -> str | None:
    """Serialize a UCI move list to the space-joined storage form."""
    if not line:
        return None
    return " ".join(line)


def decode_uci_line(value: str | None) -> list[str] | None:
    """Deserialize the space-joined storage form back to a UCI move list."""
    if not value:
        return None
    moves = value.split()
    return moves or None


class Base(DeclarativeBase):
    pass


BIGINT_SQLITE = BigInteger().with_variant(Integer, "sqlite")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", name="uq_users_username"),)

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    username: Mapped[str | None] = mapped_column(String(50))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    is_anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Written once, at registration. NULL means unknown, not "direct".
    first_touch_source: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (
        UniqueConstraint("user_id", "fen_hash", name="uq_positions_user_fen_hash"),
        CheckConstraint("active_color in ('white','black')", name="ck_positions_active_color"),
        Index("idx_positions_user", "user_id"),
        Index("idx_positions_user_active_color", "user_id", "active_color"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    fen_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fen_raw: Mapped[str] = mapped_column(Text, nullable=False)
    active_color: Mapped[str] = mapped_column(String(5), nullable=False)
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Blunder(Base):
    __tablename__ = "blunders"
    __table_args__ = (
        UniqueConstraint("user_id", "position_id", name="uq_blunders_user_position"),
        Index("idx_blunders_user", "user_id"),
        Index("idx_blunders_position_user", "position_id", "user_id"),
        Index("idx_blunders_due", "user_id", "pass_streak", "last_reviewed_at"),
        Index("idx_blunders_source_session", "source_session_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    position_id: Mapped[int] = mapped_column(BIGINT_SQLITE, ForeignKey("positions.id"), nullable=False)
    bad_move_san: Mapped[str] = mapped_column(String(10), nullable=False)
    best_move_san: Mapped[str] = mapped_column(String(10), nullable=False)
    eval_loss_cp: Mapped[int] = mapped_column(Integer, nullable=False)
    pass_streak: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_reviewed_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    source_session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("game_sessions.id"), nullable=True)
    opening_family: Mapped[str | None] = mapped_column(Text)


class BlunderOpportunityEvent(Base):
    __tablename__ = "blunder_opportunity_events"
    __table_args__ = (
        UniqueConstraint("session_id", "blunder_id", name="uq_blunder_opportunity_session_blunder"),
        # Reaching a position IS the strongest opportunity at it, so a reach without an
        # opportunity is not a stricter row — it is an incoherent one, and it would land
        # in a p_reach numerator whose denominator excludes it. The writer already sets
        # opportunity = reached OR forward_reachable; this makes that structural.
        CheckConstraint(
            "reached = false or opportunity = true",
            name="ck_blunder_opportunity_reached_implies_opportunity",
        ),
        Index("idx_blunder_opportunity_blunder_time", "blunder_id", "occurred_at"),
        Index("idx_blunder_opportunity_session", "session_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    blunder_id: Mapped[int] = mapped_column(BIGINT_SQLITE, ForeignKey("blunders.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    occurred_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    opportunity: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reached: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class BlunderReview(Base):
    __tablename__ = "blunder_reviews"
    __table_args__ = (
        # reviewed_at is DESC to match the DDL in 20260208_01 (latest-review-first
        # lookup per blunder). Declared as an expression rather than a plain column
        # so autogenerate compares equal against the live index instead of emitting
        # a permanent spurious drop/create pair.
        Index("idx_blunder_reviews_blunder", "blunder_id", text("reviewed_at DESC")),
        Index("idx_blunder_reviews_session", "session_id"),
        # Partial unique index: the WHERE clause excludes NULL keys from
        # uniqueness, so two keyless reviews of the same blunder are both
        # permitted while a supplied key dedupes retries.
        Index(
            "uq_blunder_reviews_idempotency",
            "blunder_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    blunder_id: Mapped[int] = mapped_column(BIGINT_SQLITE, ForeignKey("blunders.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("game_sessions.id"), nullable=False)
    reviewed_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    move_played_san: Mapped[str] = mapped_column(String(10), nullable=False)
    eval_delta_cp: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # pass_streak value AFTER this review was applied. Captured so an idempotent
    # retry can reconstruct the exact original response even if later reviews have
    # since mutated the blunder. NULL on pre-migration rows.
    pass_streak_after: Mapped[int | None] = mapped_column(Integer, nullable=True)


class OpportunityRetentionPolicy(Base):
    """The ONE global SRS opportunity retention policy row (g-srs-retention-state).

    M (``mutation_window_days``) and G (``grace_seconds``) are global on purpose.
    A per-user copy would let two users disagree about which raw rows are
    foldable while sharing one blunder's summary arithmetic, and a summary is
    per blunder, not per user. ``version`` increments on every policy change so
    one fold operation can snapshot exactly one policy version.

    ``readiness`` is the eager-backfill gate, not an activation switch: before
    it flips, a missing per-blunder summary is a tolerated rollout gap that a
    review may initialize; after it flips, a missing summary means folded
    evidence was lost and readers must fail loudly.

    ``freeze_enabled`` and ``cleanup_enabled`` are deliberately SEPARATE
    switches, not one. Freezing (old sessions stop accepting evidence writes) is
    the user-visible immutability policy and needs P0-B approval on its own;
    cleanup (raw rows are physically deleted) needs writers drained behind that
    freeze first. Both stay false for this bead — g-srs-retain-rollout owns
    activation — and the check constraints below forbid ever inverting the
    order. Neither switch governs the fold PREFIX: evidence that was actually
    folded stays frozen even if both are turned back off, because its raw rows
    are gone and nothing may recreate them.
    """

    __tablename__ = "opportunity_retention_policy"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_opportunity_retention_policy_singleton"),
        CheckConstraint(
            "mutation_window_days > 0",
            name="ck_opportunity_retention_policy_window",
        ),
        CheckConstraint(
            "grace_seconds >= 0", name="ck_opportunity_retention_policy_grace"
        ),
        CheckConstraint(
            "version >= 1", name="ck_opportunity_retention_policy_version"
        ),
        # Strict ladder: readiness (the backfill is complete) gates freezing
        # (old sessions stop accepting evidence writes), which gates cleanup
        # (raw rows are physically deleted). Each step needs its own approval,
        # and each is useless or unsafe without the one below it — folding
        # evidence that writers can still rewrite would lose writes, and
        # freezing before every summary exists would freeze undetectable holes.
        CheckConstraint(
            "freeze_enabled = false or readiness = true",
            name="ck_opportunity_retention_policy_ready_before_freeze",
        ),
        CheckConstraint(
            "cleanup_enabled = false or freeze_enabled = true",
            name="ck_opportunity_retention_policy_freeze_before_cleanup",
        ),
    )

    # No autoincrement: the singleton check constrains the value, and an
    # identity column would happily hand out a second key that the constraint
    # then rejects at insert time instead of at design time.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # M = 60 days, G = 1 hour: the decided horizon, mirrored from
    # app.opportunity_retention.DEFAULT_MUTATION_WINDOW_DAYS/_GRACE_SECONDS.
    # Literals, not an import: opportunity_retention imports this module. The
    # migration test asserts the seeded row equals those constants, so the two
    # cannot drift silently.
    mutation_window_days: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="60"
    )
    grace_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="3600"
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    freeze_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    cleanup_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    readiness: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # When the FIRST batch of raw rows was physically deleted, anywhere, for any
    # user. Stamped by that fold's own transaction and guarded in the WHERE
    # (``first_fold_committed_at IS NULL``), so two first folds racing cannot both
    # write it and no later fold can move it forward.
    #
    # Seven days after this instant, a raw-history schema downgrade stops being a
    # possible rollback target: the exports that could have refilled those rows
    # are gone. It lives on the singleton rather than being derived from
    # MIN(committed_at) over the manifests precisely because those rows are
    # deleted at expiry, and a deadline that recedes as its evidence is cleaned
    # up is not a deadline.
    #
    # It is cleared in exactly one case: a restore INSIDE the window that leaves
    # no unrestored manifest, which means no raw row is deleted anywhere and
    # there is nothing left for the deadline to protect. Without that, a rollback
    # rehearsal would spend the only window the real rollout needs. NULL means
    # nothing is folded right now — which is why every fold re-stamps this
    # unconditionally rather than deciding from a value it read earlier: a
    # restore can clear it mid-fold, and a batch that committed into the gap
    # would be deleted rows with no deadline at all.
    first_fold_committed_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True)
    )
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserOpportunityRetentionState(Base):
    """Per-user fold prefix and operational watermarks. No policy copy lives here.

    ``folded_through_started_at`` is the PERMANENT inclusive freeze boundary:
    MAX(game_sessions.started_at) over pairs actually folded for this user. It
    advances atomically with a summary increment plus the matching raw deletion,
    and a rolled-back fold advances nothing. It is conservative, not a proof
    that every older pair was folded — targeted and legacy pins leave holes
    behind it — so it may only ever FORBID mutation, never authorize it.

    ``targeted_discarded_max_served_at`` bounds historical targeted-window
    availability only; untargeted folding must not advance it.
    ``sweep_progress_started_at`` is operational progress only. It cannot
    authorize a mutation and it cannot license skipping old retained pins: a
    repeated sweep still queries remaining eligible raw rows behind it.
    """

    __tablename__ = "user_opportunity_retention_state"

    user_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    folded_through_started_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True)
    )
    targeted_discarded_max_served_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True)
    )
    sweep_progress_started_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True)
    )


class OpportunityFoldBatch(Base):
    """One committed fold: what it deleted, where the exact facts went, when it expires.

    The manifest is written INSIDE the fold's critical transaction, alongside the
    summary increments, the raw deletion and the prefix advance. That is what makes
    "rows were deleted" and "a verified export of exactly those rows exists" a single
    fact. A batch that was exported and then rolled back leaves no row here at all,
    and its file on disk is an ORPHAN — cleaned up by the same expiry sweep, on age
    alone, because nothing else will ever claim it.

    ``contributions`` is the per-blunder ledger of what was ADDED to each summary,
    with the review basis it was added under. Restoration subtracts it back, and the
    basis is what makes that exact across an intervening review: a review resets the
    since-review counters to zero and moves the basis, so a restore that finds a
    different basis subtracts only the lifetime total, which no review ever resets.
    Recomputing the deltas from the restored rows instead would be wrong for exactly
    the same case, and silently so.

    Rows here are operational bookkeeping with a finite life: ``expires_at`` is seven
    days after the commit, and expiry deletes the row and its artifact together. It
    is not an archive. A permanent one would be unbounded raw history wearing a
    different name, which is the thing this epic exists to remove.
    """

    __tablename__ = "opportunity_fold_batches"
    __table_args__ = (
        CheckConstraint("row_count > 0", name="ck_opportunity_fold_batch_rows"),
        CheckConstraint(
            "expires_at > committed_at", name="ck_opportunity_fold_batch_expiry"
        ),
        # The expiry sweep's only access path, and it runs on a schedule against a
        # table that is almost entirely unexpired. Ordered by expiry, not by user.
        Index("idx_opportunity_fold_batches_expiry", "expires_at"),
        Index("idx_opportunity_fold_batches_user", "user_id", "committed_at"),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, autoincrement=False
    )
    user_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Where the verified export landed. An opaque locator, resolved by
    # app.opportunity_fold_export; the row records it so an operator can find the
    # file from the database rather than by guessing a naming scheme.
    artifact_uri: Mapped[str] = mapped_column(Text, nullable=False)
    # sha256 of the artifact BYTES (is this the file we wrote?) and of the canonical
    # rowset (are these the rows we deleted?). Two different questions: a file can be
    # intact and describe the wrong batch, or hold the right rows and be truncated.
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    rowset_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Which canonical serialization produced rowset_hash. A future field addition
    # changes the hash of identical rows, and a restore must refuse a hash it cannot
    # reproduce rather than compare two incomparable digests.
    hash_version: Mapped[int] = mapped_column(Integer, nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    committed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=statement_timestamp(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # MAX(game_sessions.started_at) over the pairs this batch actually deleted: the
    # value it advanced the user's prefix to. Kept so a restore can prove which
    # batch owns a prefix before moving it back.
    max_session_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # NULL unless this batch discarded a pair that had been targeted. Untargeted
    # folding must not advance the targeted watermark, so the common case stores
    # nothing rather than a value that would narrow targeted availability for free.
    targeted_discarded_max_served_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    contributions: Mapped[list] = mapped_column(JSON, nullable=False)


class BlunderOpportunitySummary(Base):
    """Exactly what was PHYSICALLY deleted from blunder_opportunity_events.

    One eagerly created row per blunder. Eager creation is what makes loss
    detectable: lazy creation with COALESCE 0 cannot tell "never folded" from
    "summary lost after the raw rows were deleted" without another durable
    marker.

    These are never hypothetical shadow totals. ``folded_eligible_count`` folds
    the same broad eligibility predicate that ``OpportunityCounters.event_count``
    counts; the two ``*_since_review`` counters fold the same predicate under the
    since-review window and reset to zero when a NEW review lands, because every
    already-folded event necessarily predates that review. The reached counter is
    required, not optional — it is the surviving broad reach diagnostic after
    g-srs-api-counters removed the rolling pair.

    ``latest_review_*`` records the review basis the since-review counters were
    folded against, so a reader can prove the live latest review still agrees.
    They are plain columns, not foreign keys: the basis is a snapshot of what was
    folded, and a SET NULL on review deletion would silently erase the evidence
    that the counters need explaining.
    """

    __tablename__ = "blunder_opportunity_summaries"
    __table_args__ = (
        CheckConstraint(
            "folded_eligible_count >= 0"
            " and folded_opportunities_since_review >= 0"
            " and folded_reached_since_review >= 0",
            name="ck_blunder_opportunity_summary_nonnegative",
        ),
        # reached ⊆ opportunity and since-review ⊆ lifetime, mirroring
        # ck_blunder_opportunity_reached_implies_opportunity and the broad
        # predicate nesting on the raw rows these totals replaced.
        CheckConstraint(
            "folded_reached_since_review <= folded_opportunities_since_review",
            name="ck_blunder_opportunity_summary_reached_within_opportunities",
        ),
        CheckConstraint(
            "folded_opportunities_since_review <= folded_eligible_count",
            name="ck_blunder_opportunity_summary_since_review_within_lifetime",
        ),
    )

    blunder_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("blunders.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    folded_eligible_count: Mapped[int] = mapped_column(
        BIGINT_SQLITE, nullable=False, server_default="0"
    )
    folded_opportunities_since_review: Mapped[int] = mapped_column(
        BIGINT_SQLITE, nullable=False, server_default="0"
    )
    folded_reached_since_review: Mapped[int] = mapped_column(
        BIGINT_SQLITE, nullable=False, server_default="0"
    )
    latest_review_id: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    latest_review_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True)
    )
    latest_review_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True)
    )
    policy_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )


class GameSession(Base):
    __tablename__ = "game_sessions"
    __table_args__ = (
        CheckConstraint("player_color in ('white','black')", name="ck_game_sessions_player_color"),
        CheckConstraint("session_mode in ('normal','drill')", name="ck_game_sessions_session_mode"),
        CheckConstraint(
            "drill_state is null or drill_state in ('active','root_reached','failed','abandoned','converted')",
            name="ck_game_sessions_drill_state",
        ),
        CheckConstraint(
            "drill_strictness is null or drill_strictness in ('lenient','standard','strict')",
            name="ck_game_sessions_drill_strictness",
        ),
        CheckConstraint(
            "drill_strictness_cp is null or (drill_strictness_cp >= 0 and drill_strictness_cp <= 50)",
            name="ck_game_sessions_drill_strictness_cp",
        ),
        CheckConstraint(
            "drill_terminal_reason is null or drill_terminal_reason in ('off_route','accuracy','natural_end')",
            name="ck_game_sessions_drill_terminal_reason",
        ),
        CheckConstraint(
            "((session_mode = 'normal' and drill_state is null) "
            "or (session_mode = 'drill' and drill_state is not null))",
            name="ck_game_sessions_mode_drill_state",
        ),
        CheckConstraint(
            "drill_route_mode in ('auto','prefer_line')",
            name="ck_game_sessions_drill_route_mode",
        ),
        CheckConstraint(
            "drill_route_mode != 'prefer_line' or (session_mode = 'drill' and drill_line is not null)",
            name="ck_game_sessions_prefer_line_requires_drill_line",
        ),
        CheckConstraint("rated_start_ply is null or rated_start_ply >= 0", name="ck_game_sessions_rated_start_ply"),
        CheckConstraint(
            "drill_root_reached_ply is null or drill_root_reached_ply >= 0",
            name="ck_game_sessions_drill_root_reached_ply",
        ),
        CheckConstraint(
            "drill_root_reached_ply is null or session_mode = 'drill'",
            name="ck_game_sessions_root_ply_requires_drill",
        ),
        CheckConstraint(
            "drill_cleared_at is null or "
            "(session_mode = 'drill' and drill_root_reached_ply is not null)",
            name="ck_game_sessions_drill_cleared_requires_root",
        ),
        CheckConstraint(
            "drill_accepted_ply is null or session_mode = 'drill'",
            name="ck_game_sessions_accepted_ply_requires_drill",
        ),
        CheckConstraint(
            "drill_miss_loss_cp is null or "
            "(session_mode = 'drill' and drill_miss_loss_cp >= 0)",
            name="ck_game_sessions_drill_miss_loss_cp",
        ),
        CheckConstraint(
            "drill_replay_line is null or session_mode = 'drill'",
            name="ck_game_sessions_replay_line_requires_drill",
        ),
        CheckConstraint(
            "player_accuracy is null or (player_accuracy >= 0 and player_accuracy <= 100)",
            name="ck_game_sessions_player_accuracy",
        ),
        CheckConstraint(
            "derived_tail_rows is null or derived_tail_rows > 0",
            name="ck_game_sessions_derived_tail_rows",
        ),
        CheckConstraint(
            "move_line_revision >= 0",
            name="ck_game_sessions_move_line_revision",
        ),
        CheckConstraint(
            "opening_phase_protocol_version is null or opening_phase_protocol_version = 1",
            name="ck_game_sessions_opening_phase_protocol",
        ),
        CheckConstraint(
            "opening_phase_probe_ply is null or opening_phase_probe_ply > 0",
            name="ck_game_sessions_opening_probe_ply",
        ),
        CheckConstraint(
            "opening_middle_candidate_ply is null or opening_middle_candidate_ply > 0",
            name="ck_game_sessions_opening_candidate_ply",
        ),
        CheckConstraint(
            "opening_middle_ply is null or opening_middle_ply > 0",
            name="ck_game_sessions_opening_middle_ply",
        ),
        CheckConstraint(
            "opening_phase_probe_verdict is null or opening_phase_probe_verdict in "
            "('passed','wrong_row_count','coordinate_mismatch','nonstandard_start',"
            "'illegal_or_discontinuous_line','exhausted','capped')",
            name="ck_game_sessions_opening_probe_verdict",
        ),
        CheckConstraint(
            "opening_middle_ready_at is null or "
            "(opening_middle_candidate_ply is not null and opening_score_baseline is not null)",
            name="ck_game_sessions_opening_ready_requires_candidate_baseline",
        ),
        CheckConstraint(
            "opening_middle_ply is null or "
            "(opening_score_baseline is not null and opening_middle_ply = opening_middle_candidate_ply)",
            name="ck_game_sessions_opening_marker_requires_baseline",
        ),
        CheckConstraint(
            "not opening_phase_exhausted or "
            "(opening_phase_probe_ply is null and opening_middle_candidate_ply is null "
            "and opening_middle_ready_at is null and opening_middle_ply is null "
            "and opening_phase_probe_verdict = 'exhausted')",
            name="ck_game_sessions_opening_exhausted_clears_state",
        ),
        CheckConstraint(
            "opening_boundary_shadow_terminal_at is null or "
            "opening_phase_protocol_version = 1",
            name="ck_game_sessions_opening_shadow_requires_protocol",
        ),
        CheckConstraint(
            "(baseline_watermark_seq is null and baseline_watermark_epoch is null "
            "and baseline_watermark_fingerprint is null) or "
            "(baseline_watermark_seq is not null and baseline_watermark_epoch is not null "
            "and baseline_watermark_fingerprint is not null)",
            name="ck_game_sessions_baseline_watermark_complete",
        ),
        CheckConstraint(
            "session_mode = 'normal' "
            "or (drill_state = 'converted' and is_rated = true and normal_started_at is not null "
            "and converted_at is not null and rated_start_ply is not null) "
            "or (drill_state in ('active','root_reached','failed','abandoned') and is_rated = false and rated_start_ply is null)",
            name="ck_game_sessions_drill_rating_boundary",
        ),
        CheckConstraint("source in ('ghostreplay','lichess')", name="ck_game_sessions_source"),
        CheckConstraint(
            "source <> 'ghostreplay' or engine_elo is not null",
            name="ck_game_sessions_played_requires_engine_elo",
        ),
        # is_rated is left out on purpose: an import with a rated opponent counts toward
        # the Elo, and the opponent's rating is in imported_games.
        CheckConstraint(
            "source = 'ghostreplay' or "
            "(session_mode = 'normal' and status = 'ended' and ended_at is not null)",
            name="ck_game_sessions_import_is_ended_normal",
        ),
        Index("idx_game_sessions_user", "user_id"),
        Index("idx_game_sessions_status", "status"),
        Index("idx_game_sessions_user_started", "user_id", "started_at"),
        Index("idx_game_sessions_user_activity", "user_id", "last_activity_at"),
        Index("idx_game_sessions_user_mode_status", "user_id", "session_mode", "status"),
        Index("idx_game_sessions_drill_state", "drill_state"),
        Index(
            "idx_game_sessions_user_history",
            "user_id",
            text("coalesce(ended_at, started_at) DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    started_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_activity_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    # Expansion only: initialized/enforced by the subsequent expiry release.
    opponent_decisions_expires_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    result: Mapped[str | None] = mapped_column(String(20))
    # 'ghostreplay' for a game or drill played here, else where it was imported from.
    # An import is a 'normal' session, so every reader includes it unless it filters on
    # this (app.session_contracts.played_session_filter).
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ghostreplay", server_default="ghostreplay",
    )
    # NULL only for an import, whose opponent is described in imported_games.
    engine_elo: Mapped[int | None] = mapped_column(Integer)
    blunder_recorded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    is_rated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    player_color: Mapped[str] = mapped_column(String(5), nullable=False, server_default="white")
    pgn: Mapped[str | None] = mapped_column(Text)
    session_mode: Mapped[str] = mapped_column(String(10), nullable=False, server_default="normal")
    drill_state: Mapped[str | None] = mapped_column(String(12))
    drill_opening_key: Mapped[str | None] = mapped_column(Text)
    # Space-joined UCI route: strict for off-book auto, preferred for prefer_line.
    # Registered auto drills have no saved line (encode_uci_line / decode_uci_line).
    drill_line: Mapped[str | None] = mapped_column(Text)
    drill_route_mode: Mapped[str] = mapped_column(
        String(12), nullable=False, default="auto", server_default="auto",
    )
    drill_strictness: Mapped[str | None] = mapped_column(String(12))
    drill_strictness_cp: Mapped[int | None] = mapped_column(Integer)
    drill_terminal_reason: Mapped[str | None] = mapped_column(String(20))
    normal_started_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    converted_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    rated_start_ply: Mapped[int | None] = mapped_column(Integer)
    # The drill's EVIDENCE BOUNDARY: the ply at which the opening root was CONFIRMED
    # reached (g-root-confirm-api). Write-once and never re-derived at runtime — the
    # opening graph is an input to FEN reconstruction, so a graph change could move or
    # erase a historical boundary and make the same session account differently at two
    # different times.
    #
    # Stamped ONLY by the drill route-check confirmation, which proves the arrival
    # against a server-recorded opponent decision (or, for a player-reached root, against
    # the decision two plies earlier) before writing. Serving the route move that WOULD
    # reach the root deliberately does not stamp it: a response lost after commit would
    # otherwise make a root no client ever applied durable.
    #
    # NULL means "no confirmed root", including for legacy 'root_reached' drills that
    # predate confirmation. That is a real, expected residue, not a defect: a drill with
    # no boundary contributes no reach evidence, while its targeted attempts survive
    # independently in opponent_decisions.
    #
    # NOT the same as rated_start_ply (the CONVERSION boundary) and NOT SessionMove.
    # segment — a drill can reach root, play on, and convert much later.
    drill_root_reached_ply: Mapped[int | None] = mapped_column(Integer)
    # The finish (g-drill-line-clear): when the player's third accepted move after the
    # target was saved. Write-once, and a milestone rather than an outcome: drill_state,
    # status and evidence eligibility never depend on it, and a later miss keeps it.
    drill_cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last player ply graded pass on the line as it stood when the drill ended.
    # NULL when unknown (older drills, a closed tab, or a line that was not saved).
    drill_accepted_ply: Mapped[int | None] = mapped_column(Integer)
    # The loss the drill grader measured on the move that failed the drill, for retry
    # feedback and scheduling only. NULL when the grade needed no loss (exact-best) or
    # none was available. Never a substitute for session_moves.eval_delta.
    drill_miss_loss_cp: Mapped[int | None] = mapped_column(Integer)
    # "Retry this line": the earlier drill's moves up to its last opponent reply, in the
    # drill_line encoding. Copied so it survives pruning of that drill's decisions.
    drill_replay_line: Mapped[str | None] = mapped_column(Text)
    # Idempotency bookkeeping for the first-blunder recording decision. Plain
    # (non-FK) columns: recorded_blunder_id mirrors Blunder.id so retries can
    # echo back the recorded id; blunder_idempotency_key is the decision key.
    recorded_blunder_id: Mapped[int | None] = mapped_column(BIGINT_SQLITE, nullable=True)
    blunder_idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Per-session snapshot of the user's opening scores, as a JSON-encoded
    # {opening_key: opening_score} map (Text, JSON-as-string per the repo
    # convention), so end-of-session opening-score deltas have a stable "before" to
    # diff against (live games feed request_recompute incrementally, so the cached
    # score already reflects most of the game by the time it ends). Captured
    # ASYNCHRONOUSLY shortly after session start by the OpeningBaselineScheduler.
    # Persistence requires a current-state batch freshness proof plus the
    # historical watermark proof below; wall-clock order is not the authority.
    # NULL (legacy session, best-effort skip/race, or an unprovable start state)
    # omits the delta; an empty ``scores`` envelope means "captured, user had no
    # scored openings yet". See app/opening_score_delta.py.
    opening_score_baseline: Mapped[str | None] = mapped_column(Text)
    # Durable start-state watermark (g-f3m4). All three columns are written in the
    # initial session transaction or all remain NULL, enforced by the named CHECK
    # above. The tuple lets a later batch prove that its per-user evidence, shared
    # evidence scope, and scorer registry still represent this session's start.
    baseline_watermark_seq: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    baseline_watermark_epoch: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    baseline_watermark_fingerprint: Mapped[str | None] = mapped_column(Text)
    # Cached session accuracy. An integer 0..100 or NULL for sessions not yet
    # scored, guarded by the named range CHECK ck_game_sessions_player_accuracy.
    # player_accuracy_algo_version records which accuracy algorithm produced the
    # cached value so a future algo bump can invalidate/recompute selectively.
    # Release A's serving write hooks (g-accuracy-hooks) populate both on game
    # end and post-end move uploads for ended, VISIBLE sessions (normal games and
    # converted drills); active sessions and ended failed/abandoned drills stay
    # NULL. After Release B's read switch (g-b-cache-reads), /api/stats/summary
    # and /api/history READ player_accuracy through
    # app.accuracy.accuracy_for_sessions and compute nothing; those readers never
    # look at player_accuracy_algo_version, whose currency the backfill's
    # invalidation predicate owns. /api/session/{id}/analysis still computes live
    # through game_accuracy_for_rows. No read path ever WRITES either column.
    player_accuracy: Mapped[int | None] = mapped_column(Integer)
    player_accuracy_algo_version: Mapped[int | None] = mapped_column(SmallInteger)
    # Durable terminal-reconcile marker (g-short-move-rows): how many tail rows
    # were derived from the terminal PGN — at /end or by the historical repair —
    # because the client's final upload never committed them. NULL means the
    # reconcile never derived here (including every pre-feature session). It
    # records that derivation FIRED, not the provenance of the current rows: a
    # late full-history upsert may overwrite derived rows with the client's
    # richer record without clearing it. The fire-and-forget ``game_ended``
    # analytics props carry the same count but may drop; this column is what
    # makes recurrence measurable in the database itself. It is written by the
    # terminal transaction alongside status/pgn and is NOT part of
    # ``session_upload_receipt`` semantics — no receipt is ever derived.
    derived_tail_rows: Mapped[int | None] = mapped_column(Integer)
    # Server-owned monotonic token for the canonical session_moves branch. Every
    # truncation advances it, including an empty deletion, so stale/frozen uploads
    # can never resurrect an abandoned tail.
    move_line_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # Observation-only opening-boundary rollout (g-je81 Stage 0). The explicit
    # protocol stamp supplies the updated-client denominator. A raw probe is only
    # a scheduling hint; candidate is written solely after complete-line proof.
    # ``opening_middle_ply`` remains NULL while promotion is disabled.
    opening_phase_protocol_version: Mapped[int | None] = mapped_column(SmallInteger)
    opening_phase_probe_ply: Mapped[int | None] = mapped_column(Integer)
    opening_phase_probe_verdict: Mapped[str | None] = mapped_column(String(40))
    opening_middle_candidate_ply: Mapped[int | None] = mapped_column(Integer)
    opening_middle_ready_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    opening_middle_ply: Mapped[int | None] = mapped_column(Integer)
    opening_phase_exhausted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # Durable once-per-session claim for the first delta-bearing observation.
    # Analytics delivery remains best-effort; the marker prevents a continued
    # accuracy-failed drill from emitting again at its later game end.
    opening_boundary_shadow_terminal_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # Fresh opening replay enforces the PGN-backed complete-line proof only
    # after a terminal writer has run reconciliation. Historical rows default
    # false so a cache-version rollout cannot silently reclassify sessions the
    # reconcile boundary never covered.
    terminal_line_reconciled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class ImportedGame(Base):
    """Where an imported session came from and who the opponent was.

    One row per session whose ``source`` is not 'ghostreplay'. The unique key stops a
    user importing the same game twice.
    """

    __tablename__ = "imported_games"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "external_id", name="uq_imported_games_user_source_external"
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    external_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_username: Mapped[str] = mapped_column(String(64), nullable=False)
    opponent_name: Mapped[str] = mapped_column(String(64), nullable=False)
    opponent_rating: Mapped[int | None] = mapped_column(Integer)
    player_rating: Mapped[int | None] = mapped_column(Integer)
    speed: Mapped[str] = mapped_column(String(16), nullable=False)
    termination: Mapped[str] = mapped_column(String(32), nullable=False)
    # The nearest book family before the import's target, for display in the blunder
    # library only. Ghost selection reads blunders.opening_family, which stays exact.
    target_opening_family: Mapped[str | None] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DrillVariationClear(Base):
    """Permanent record that one drill cleared one book variation.

    A variation is the position after an opponent book reply. A takeback deletes
    session_moves rows, so a clear cannot be derived from them later; this row is the
    record. Strictness is read from the session. ``cleared_at`` is NULL only for rows
    reconstructed from history whose time is unknown, and must never be filled from the
    session end, last activity or the backfill time.
    """

    __tablename__ = "drill_variation_clears"
    __table_args__ = (
        CheckConstraint(
            "player_color in ('white','black')",
            name="ck_drill_variation_clears_player_color",
        ),
        CheckConstraint("cleared_ply > 0", name="ck_drill_variation_clears_cleared_ply"),
        UniqueConstraint(
            "session_id", "position_fen", name="uq_drill_variation_clears_session_position"
        ),
        Index(
            "idx_drill_variation_clears_user_position",
            "user_id",
            "player_color",
            "position_fen",
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    position_fen: Mapped[str] = mapped_column(Text, nullable=False)
    cleared_ply: Mapped[int] = mapped_column(Integer, nullable=False)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DrillAssignment(Base):
    """What a scheduled drill was assigned to practise, and why (g-acsr).

    Written with the session and never updated. The anchor is the opening the player
    chose; the assigned edge is the opponent reply this drill is routed through, and
    ``position_fen`` is the target it leads to. All three edge columns are NULL when there
    was nothing to assign and the anchor or focus itself was drilled; ``fallback_reason``
    says why, and a retry of such a drill repeats it. Whether the target
    was reached, cleared or missed is on the session. The complete route is the session's
    ``drill_line``.
    """

    __tablename__ = "drill_assignments"
    __table_args__ = (
        CheckConstraint(
            "player_color in ('white','black')", name="ck_drill_assignments_player_color"
        ),
        CheckConstraint(
            "kind in ('next','retry','explicit')", name="ck_drill_assignments_kind"
        ),
        CheckConstraint(
            "(kind = 'next' and draw is not null and draw in ('weighted','review','fallback')) "
            "or (kind <> 'next' and draw is null)",
            name="ck_drill_assignments_draw",
        ),
        CheckConstraint(
            "(fallback_reason is null and (draw is null or draw <> 'fallback')) "
            "or (fallback_reason is not null and fallback_reason in "
            "('no_book_replies','no_known_move','anchor_off_book','no_valid_route') "
            "and position_fen is null "
            "and (kind = 'retry' or (draw is not null and draw = 'fallback')))",
            name="ck_drill_assignments_fallback_reason",
        ),
        CheckConstraint(
            "anchor_route_mode in ('auto','prefer_line')",
            name="ck_drill_assignments_anchor_route_mode",
        ),
        CheckConstraint(
            "(focus_fen is null) = (focus_line is null)", name="ck_drill_assignments_focus"
        ),
        CheckConstraint(
            "(parent_fen is null) = (reply_uci is null) "
            "and (parent_fen is null) = (position_fen is null)",
            name="ck_drill_assignments_edge",
        ),
        Index(
            "idx_drill_assignments_anchor",
            "user_id",
            "player_color",
            "anchor_fen",
            "created_at",
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    draw: Mapped[str | None] = mapped_column(String(10))
    fallback_reason: Mapped[str | None] = mapped_column(String(20))
    anchor_fen: Mapped[str] = mapped_column(Text, nullable=False)
    # Lines are in the drill_line encoding and start from the standard position.
    anchor_line: Mapped[str | None] = mapped_column(Text)
    anchor_route_mode: Mapped[str] = mapped_column(String(12), nullable=False)
    focus_fen: Mapped[str | None] = mapped_column(Text)
    focus_line: Mapped[str | None] = mapped_column(Text)
    parent_fen: Mapped[str | None] = mapped_column(Text)
    reply_uci: Mapped[str | None] = mapped_column(String(5))
    position_fen: Mapped[str | None] = mapped_column(Text)
    # Targets Next variation could choose from. NULL for a retry or an explicit pick.
    candidate_count: Mapped[int | None] = mapped_column(Integer)
    scheduler_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Move(Base):
    __tablename__ = "moves"
    __table_args__ = (Index("idx_moves_to_position_id", "to_position_id"),)

    from_position_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("positions.id"),
        primary_key=True,
        nullable=False,
    )
    move_san: Mapped[str] = mapped_column(String(10), primary_key=True, nullable=False)
    to_position_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("positions.id"),
        nullable=False,
    )


class RatingHistory(Base):
    __tablename__ = "rating_history"
    __table_args__ = (
        Index("idx_rating_history_user_timestamp", "user_id", "recorded_at"),
        # Idempotency boundary for concurrent /api/game/end attempts. The session
        # row lock lets one request insert; the loser observes status='ended' and
        # returns the route's 400, while uniqueness prevents a second rating row.
        Index("uq_rating_history_game_session", "game_session_id", unique=True),
        # Durable-head index (Release A). Serves the "latest rated row for a user"
        # lookup ordered by games_played first: WHERE user_id = ? ORDER BY
        # games_played DESC, recorded_at DESC, id DESC LIMIT 1. The DESC ordering
        # on every trailing column lets Postgres satisfy that ORDER BY straight
        # from the index with no Sort node. The (user_id, recorded_at) index above
        # remains for chronological history reads.
        Index(
            "idx_rating_history_user_chain",
            "user_id",
            text("games_played DESC"),
            text("recorded_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, ForeignKey("users.id"), nullable=False)
    game_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("game_sessions.id"), nullable=False
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    is_provisional: Mapped[bool] = mapped_column(Boolean, nullable=False)
    games_played: Mapped[int] = mapped_column(Integer, nullable=False)
    chesscom_rating: Mapped[float | None] = mapped_column(Float)
    chesscom_rd: Mapped[float | None] = mapped_column(Float)
    lichess_rating: Mapped[float | None] = mapped_column(Float)
    lichess_rd: Mapped[float | None] = mapped_column(Float)
    lichess_volatility: Mapped[float | None] = mapped_column(Float)
    recorded_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SessionMove(Base):
    __tablename__ = "session_moves"
    __table_args__ = (
        CheckConstraint("color in ('white','black')", name="ck_session_moves_color"),
        CheckConstraint(
            "decision_source is null or decision_source in ('ghost_path','backend_engine','local_fallback')",
            name="ck_session_moves_decision_source",
        ),
        CheckConstraint("segment in ('drill','normal')", name="ck_session_moves_segment"),
        UniqueConstraint("session_id", "move_number", "color", name="uq_session_moves_session_move_color"),
        Index("idx_session_moves_session", "session_id"),
        Index("idx_session_moves_session_segment", "session_id", "segment"),
        # Deleting a target looks for the moves that still name it.
        Index(
            "idx_session_moves_target",
            "target_blunder_id",
            postgresql_where=text("target_blunder_id IS NOT NULL"),
            sqlite_where=text("target_blunder_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    move_number: Mapped[int] = mapped_column(Integer, nullable=False)
    color: Mapped[str] = mapped_column(String(5), nullable=False)
    move_san: Mapped[str] = mapped_column(String(10), nullable=False)
    fen_after: Mapped[str] = mapped_column(Text, nullable=False)
    eval_cp: Mapped[int | None] = mapped_column(Integer)
    eval_mate: Mapped[int | None] = mapped_column(Integer)
    best_move_san: Mapped[str | None] = mapped_column(String(10))
    best_move_eval_cp: Mapped[int | None] = mapped_column(Integer)
    eval_delta: Mapped[int | None] = mapped_column(Integer)
    classification: Mapped[str | None] = mapped_column(String(20))
    fen_before: Mapped[str | None] = mapped_column(Text)
    best_move_uci: Mapped[str | None] = mapped_column(String(5))
    # Space-joined UCI moves of the root best-move principal variation.
    best_line_uci: Mapped[str | None] = mapped_column(Text)
    decision_source: Mapped[str | None] = mapped_column(String(20))
    target_blunder_id: Mapped[int | None] = mapped_column(BIGINT_SQLITE, ForeignKey("blunders.id"))
    segment: Mapped[str] = mapped_column(String(10), nullable=False, server_default="normal")
    # JSON-encoded browser-game-v2 DYNAMIC provenance for this move's own local
    # search (the seven self-reported engine/search values), or NULL for legacy,
    # cache-sourced, reconciled, malformed, or no-provenance rows (g-mk1d).
    #
    # Read at exactly one place: GET /{session_id}/analysis, to build the LIVE
    # operand for a REQUIRES_COMPARISON overlay decision — "is this stored
    # cross-user browser row stronger than what this session already computed?".
    # Never filtered, joined, or indexed, hence one opaque Text column rather than
    # seven typed ones. The FIXED identity half is deliberately NOT stored: it is
    # reconstructed from the server registry at read time so a hand-edited row
    # cannot claim an identity it did not earn.
    browser_provenance: Mapped[str | None] = mapped_column(Text)


class OpeningSessionReplayCache(Base):
    """Durable L2 for the graph-independent per-session opening replay product.

    One replaceable row per source session. The source-content hash and explicit
    semantic/payload versions are validated before the JSON payload is decoded;
    stale or malformed rows are ordinary misses and are repaired from
    authoritative ``session_moves`` rows.
    """

    __tablename__ = "opening_session_replay_cache"
    __table_args__ = (
        CheckConstraint(
            "move_count >= 0",
            name="ck_opening_session_replay_cache_move_count",
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    content_hash: Mapped[str] = mapped_column(String(40), nullable=False)
    divider_version: Mapped[str] = mapped_column(Text, nullable=False)
    inputs_version: Mapped[str] = mapped_column(Text, nullable=False)
    payload_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    move_count: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=statement_timestamp(),
        nullable=False,
    )


class SessionUploadReceipt(Base):
    """Durable, transactional receipt of a final full move-history upload (g-upload-observe).

    Written inside the SAME transaction as the moves for a ``final_full`` upload
    (the end-of-session upload identified by a client-sent ``terminal_action``),
    keyed by the middleware-normalized ``client_request_id``. It is the join
    target that turns an observed client timeout into an exact commit
    classification: a receipt present ⇒ the final payload committed; a receipt
    absent (past the adjudication horizon) ⇒ the final request did NOT commit.
    Unlike the fire-and-forget ``session_moves_uploaded`` PostHog event, its
    presence/absence does not depend on analytics delivery — it is durable state.

    Append-only sink: ``session_id`` is a PLAIN column (NO FK) so the insert takes
    no ``KEY SHARE`` lock on ``game_sessions`` and cannot perturb the writer-lock
    DAG. The insert is flushed BEFORE the ``evidence_seq`` cursor bump,
    so it never lands after the transaction's final blocking statement.
    ``client_request_id`` is NOT NULL: a ``final_full`` upload lacking a valid
    client id is rejected 400 before any writes, so a null-id receipt (which would
    falsely read as loss against the client's id) can never exist.
    """

    __tablename__ = "session_upload_receipt"
    __table_args__ = (
        Index("idx_session_upload_receipt_session", "session_id"),
        Index("idx_session_upload_receipt_user", "user_id"),
        Index("idx_session_upload_receipt_client_request_id", "client_request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    # Middleware-normalized (canonical lowercase) client-generated id; the join key.
    client_request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # Middleware's server-generated request id, to cross-join api_request for
    # server-side timing. Text (not FK) — api_request lives in analytics, not the DB.
    server_request_id: Mapped[str | None] = mapped_column(Text)
    # The g-y90g finality flag as sent for this upload (final_full sends true).
    recompute_opportunity: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Server-side cross-check from game_session.session_mode ('normal'|'drill') for
    # MATCHED receipts only; the missing-receipt cohort is classified by the client
    # event's terminal_action instead (it has no receipt to read this from).
    session_mode: Mapped[str | None] = mapped_column(Text)
    # Client-sent, allowlisted terminal action that identified this as final_full.
    terminal_action: Mapped[str | None] = mapped_column(Text)
    # CLIENT-DECLARED Content-Length (validated int), named so it is never conflated
    # with the client event's payload_bytes (actual serialized bytes).
    content_length_bytes: Mapped[int | None] = mapped_column(Integer)
    # Nullable for legacy clients. These are observational except for the
    # server-computed proof verdict, which suppresses evidence side effects for
    # this upload without rolling back otherwise-valid move persistence.
    move_line_revision: Mapped[int | None] = mapped_column(Integer)
    line_proof_verdict: Mapped[str | None] = mapped_column(Text)
    # INSERT time (pre-commit, before the cursor bump), NOT commit-completion time.
    # Stamped APP-SIDE at flush rather than by ``now()``: Postgres defines now() as
    # TRANSACTION-start time, so a request that waited seconds on the session row
    # lock would be stamped seconds before its receipt was actually inserted — the
    # one thing this column must not do. The DDL default is the statement-clock
    # backstop for any non-ORM insert (never ``now()``, for the same reason), and
    # matches the migration on both dialects. Coarse adjudication ordering only;
    # server-commit TIMING comes from the joined api_request, not this column.
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=statement_timestamp(),
        nullable=False,
    )


class OpponentTargetFact(Base):
    """Latest winning server target per session, independent of replay envelopes.

    Reached evidence stays mutable in BlunderOpportunityEvent. Only a newly
    inserted decision (or the historical MAX backfill) may advance this fact.
    """

    __tablename__ = "opponent_target_facts"
    __table_args__ = (
        Index("idx_opponent_target_facts_target_served", "blunder_id", "last_served_at"),
        Index("idx_opponent_target_facts_expiry", "last_served_at", "session_id", "blunder_id"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("game_sessions.id", ondelete="CASCADE"), primary_key=True,
    )
    blunder_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE, ForeignKey("blunders.id"), primary_key=True,
    )
    last_served_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), nullable=False)


class OpponentDecision(Base):
    """Authoritative, replayable record of one served opponent decision
    (g-ghost-target-server-record).

    Before this table the decision was computed, returned and forgotten: the only
    server-side trace was a fire-and-forget PostHog ``opponent_move_served``, and
    ``session_moves.target_blunder_id`` reached the database solely as a CLIENT echo
    (``SessionMoveInput``). That is unusable as the denominator of a targeted
    p_reach: a session that never uploads silently drops a FAILED steer, biasing the
    ratio upward, and a client-controlled denominator gates ghost eligibility.

    **Grain.** Opaque ``decision_id`` PK; ``UNIQUE (session_id, request_fingerprint)``
    is the replay key. ``(session_id, ply_before)`` is NOT a safe unique grain:
    ``rewindBoardLocally`` truncates history and the revert flow continues on the
    SAME session, and the endpoint validates only existence and ownership (never
    status), so a post-revert branch legitimately asks for a decision at the same ply
    from a different position and history. Replaying the old row could return a move
    that is illegal in the new branch, and a mismatched-FEN check on such a row would
    turn legitimate continuation into a conflict instead.

    **Envelope, not response.** ``served_at`` is not a ``NextOpponentMoveResponse``
    field, so this row cannot be an extracted copy of one. ``response_payload`` is the
    serialized response; ``target_blunder_id`` / ``resulting_fen`` /
    ``reaches_drill_root`` are extracted off it for indexing and validation;
    ``decision_id`` and ``served_at`` are envelope-level and stamped at construction.
    The payload is stored rather than reconstructed because UCI + SAN + resulting FEN
    cannot replay a response verbatim: ``target_blunder_id IS NULL`` cannot
    distinguish a pre-root route ghost move from an engine move (so ``mode`` and
    ``decision_source`` are unrecoverable), and ``target_blunder_srs`` snapshots
    counters that move between the original request and its retry.

    **FK to game_sessions, unlike SessionUploadReceipt.** That receipt keeps a plain
    FK-free ``session_id`` so it stays a pure sink alongside the ``evidence_seq``
    cursor bump. ``next-opponent-move`` never writes the cursor, and
    ``session_moves`` / ``blunder_opportunity_events`` already carry FK-CASCADE to
    ``game_sessions`` from cursor-bumping paths. The route branch already holds
    ``FOR NO KEY UPDATE`` on this very row, so the insert's ``KEY SHARE`` is a
    same-transaction no-op; the ghost/engine branches hold no lock at all and take
    ``KEY SHARE`` on ``game_sessions`` then ``blunders`` — FK-check order matches
    ``record_blunder``'s session-then-blunder order, and ``KEY SHARE`` conflicts only
    with ``FOR UPDATE``, deletes and key-column updates. On these two tables only the two
    paths that delete targets (below) do that. They lock the user's retention state first,
    and a targeted decision takes that row before its insert
    (``app.srs_target_admission``), so the two meet there. The FK is
    load-bearing: retention is session-lifetime via ``ON DELETE CASCADE``, with no
    independent TTL (the 30-day p_reach window is a QUERY concern, not a storage one).

    ``target_blunder_id`` deliberately has no ``ondelete``, mirroring
    ``session_moves.target_blunder_id``: ``CASCADE`` would delete decision rows that root
    confirmation still needs, and ``SET NULL`` would hide that a target was deleted. The
    two paths that delete targets (``app.import_removal``, ``app.opportunity_purge``)
    clear the column themselves. ``response_payload`` keeps the id it was served with, so
    a replayed decision can name a target that is gone; its review then answers 404 and
    the upload stores no target.
    """

    __tablename__ = "opponent_decisions"
    __table_args__ = (
        # The replay key AND the concurrency arbiter: the normal ghost/engine path
        # holds no row lock (the pre-root branch rolls it back before falling
        # through), so two concurrent identical requests can both miss the lookup and
        # both compute. find_ghost_move is randomized, so their moves need not agree;
        # this constraint — not a lock — decides which one is served.
        UniqueConstraint(
            "session_id", "request_fingerprint", name="uq_opponent_decisions_session_fingerprint"
        ),
        # The targeted-counters aggregate (per-decision served_at cutoff + after-created
        # predicate, before any (session_id, target_blunder_id) grouping).
        Index("idx_opponent_decisions_target_served", "target_blunder_id", "served_at"),
        CheckConstraint("ply_before >= 0", name="ck_opponent_decisions_ply_before"),
        # No separate session_id index: the unique index's leading column already
        # answers "every decision for this session".
    )

    # Allocated APPLICATION-side (uuid4) and stamped into response_payload BEFORE the
    # insert, so the payload always carries the decision_id of the row it is stored
    # in. A server default is unknown until after the INSERT, which would force either
    # a post-insert payload rewrite or a payload disagreeing with its own row.
    decision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("game_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    # sha256 over scheme version + NORMALIZED request FEN + the full UCI history.
    # History is part of the key because Maia consumes NextOpponentMoveRequest.moves
    # and two transpositions can share a FEN and a ply while being different inputs.
    request_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    # app.fen.fen_hash(request.fen) — the FEN half on its own, queryable without
    # reparsing the fingerprint.
    request_fen_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # The full UCI history the client sent, as a canonical JSON array (JSON-as-string
    # per the repo convention). NOT the space-joined ``encode_uci_line`` form used by
    # ``drill_line``: that is lossy over what this endpoint accepts, since
    # ``NextOpponentMoveRequest.moves`` is ``list[str]`` with no per-element
    # validation — ``["e2e4 e7e5", "g1f3"]`` and ``["e2e4", "e7e5 g1f3"]`` would store
    # identical text AND share a ``ply_before``, so neither column could separate
    # them. NOT NULL: ``[]`` is a real empty history (legitimate at ply 0 for a
    # black-playing user), never an absent one.
    uci_history: Mapped[str] = mapped_column(Text, nullable=False)
    # len(request.moves). VALIDATED METADATA, not part of any key: root confirmation
    # checks current_ply == ply_before + 1.
    ply_before: Mapped[int] = mapped_column(Integer, nullable=False)
    # IS the targeted timeline — the 30-day cutoff and after-created predicate read
    # this column. blunder_opportunity_events stamps session.started_at instead, which
    # would assign a late-session decision the session's opening time and silently
    # drop targeting of any blunder created during that same session. Stamped app-side
    # at envelope construction; the DDL default is the statement clock, never now()
    # (transaction-start time would predate a lock wait).
    served_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=statement_timestamp(),
        nullable=False,
    )
    # The canonical serialized NextOpponentMoveResponse (Text, JSON-as-string per the
    # repo convention). Replay returns THIS, verbatim — no business logic, no re-query
    # of mutable state.
    response_payload: Mapped[str] = mapped_column(Text, nullable=False)
    target_blunder_id: Mapped[int | None] = mapped_column(
        BIGINT_SQLITE, ForeignKey("blunders.id")
    )
    # FEN after the served move. Route and ghost decisions always have one; the engine
    # branch derives it by applying the controller's UCI and stores NULL (with a
    # warning) if that move is not legal here, since nothing validates the controller
    # today. Engine decisions are never root decisions, so root confirmation's
    # resulting_fen check never reads a NULL.
    resulting_fen: Mapped[str | None] = mapped_column(Text)
    reaches_drill_root: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class AnalysisCache(Base):
    __tablename__ = "analysis_cache"
    __table_args__ = (
        UniqueConstraint("fen_before", "move_uci", name="uq_analysis_cache_fen_move"),
        Index("idx_analysis_cache_fen", "fen_before"),
        Index("idx_analysis_cache_norm_move", "normalized_fen_before", "move_uci"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    fen_before: Mapped[str] = mapped_column(Text, nullable=False)
    # Normalized 4-field FEN of fen_before (see app.fen.normalize_fen). Derived from
    # the immutable key, indexed with move_uci so the opening tree can resolve an
    # eval via transposition fallback without scanning. NULL on rows whose FEN
    # failed to parse during backfill.
    normalized_fen_before: Mapped[str | None] = mapped_column(Text)
    move_uci: Mapped[str] = mapped_column(String(5), nullable=False)
    move_san: Mapped[str] = mapped_column(String(10), nullable=False)
    best_move_uci: Mapped[str | None] = mapped_column(String(5))
    best_move_san: Mapped[str | None] = mapped_column(String(10))
    # Space-joined UCI moves of the root best-move principal variation.
    best_line_uci: Mapped[str | None] = mapped_column(Text)
    played_eval: Mapped[int | None] = mapped_column(Integer)
    # White-relative mate count for the played move (NULL when not a mate).
    played_eval_mate: Mapped[int | None] = mapped_column(Integer)
    best_eval: Mapped[int | None] = mapped_column(Integer)
    # White-relative mate count for the best move (NULL when not a mate).
    best_eval_mate: Mapped[int | None] = mapped_column(Integer)
    eval_delta: Mapped[int | None] = mapped_column(Integer)
    classification: Mapped[str | None] = mapped_column(String(20))
    source: Mapped[str] = mapped_column(String(20), nullable=False, server_default="game")
    # Provenance / quality metadata (see app/analysis_profiles.py). NULL on
    # legacy rows, which are treated as untrusted/unidentified.
    analysis_profile_id: Mapped[str | None] = mapped_column(String(64))
    engine_name: Mapped[str | None] = mapped_column(String(64))
    engine_version: Mapped[str | None] = mapped_column(String(64))
    engine_build: Mapped[str | None] = mapped_column(String(128))
    network_id: Mapped[str | None] = mapped_column(String(128))
    search_limit_type: Mapped[str | None] = mapped_column(String(16))
    search_limit_value: Mapped[int | None] = mapped_column(Integer)
    threads: Mapped[int | None] = mapped_column(Integer)
    hash_mb: Mapped[int | None] = mapped_column(Integer)
    multipv: Mapped[int | None] = mapped_column(Integer)
    # Full NNUE network identities "<filename>:<hash>" (two embedded SF18 nets).
    eval_file_id: Mapped[str | None] = mapped_column(Text)
    eval_file_small_id: Mapped[str | None] = mapped_column(Text)
    # Version of the analyzer output contract that produced this row.
    analyzer_protocol_version: Mapped[str | None] = mapped_column(String(64))
    # Digest of the immutable analysis-identity bits of the producing profile.
    profile_manifest_digest: Mapped[str | None] = mapped_column(String(64))
    evidence_contract_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AnalysisCacheSubmission(Base):
    """(analysis_cache row, user) submitter-eligibility association (g-v21l).

    ONE row means exactly: *this user independently submitted a tuple consistent
    with this stored row*. It is NOT ownership, confers NO write rights, and is
    never exposed in an API response, log line, or metric dimension.

    Why an association and not a ``submitted_by_user_id`` column on
    ``analysis_cache``: a single column cannot express either case this bead must
    handle.

    * ``browser-analysis-multipv-v2`` is a FIXED profile
      (``dynamic_fields=frozenset()``), so ``_same_profile_strength_decision``
      returns ``None`` on its first branch and there is NO same-profile REPLACE
      path. Rows already stored by g-reuse-d21-search would migrate with a null
      owner and could never acquire one — an identical resubmission decides
      ``SAME_PROFILE_IDEMPOTENT`` and writes nothing. Every pre-existing key would
      be permanently dead for reuse. With an association, that same idempotent
      branch grants eligibility without touching an evidence column.
    * If users A and B independently submit the same tuple, one column records only
      one of them. First-wins denies B; ownership transfer denies A. Both are
      ordinary outcomes for a shared opening position.

    ``(analysis_cache_id, user_id)`` is the COMPOSITE PRIMARY KEY — the pair's
    uniqueness IS the table's identity — with no surrogate id. The separate
    reverse-order index serves the viewer-scoped read
    (``WHERE user_id = :viewer AND analysis_cache_id IN :ids``), whose leading
    column the primary key does not serve.

    Both FKs are ``ON DELETE CASCADE``: deleting an ``analysis_cache`` row drops
    its associations, and deleting a user cannot strand eligibility rows that a
    recycled id would inherit.

    The table is in :data:`EVIDENCE_EPOCH_SHARED_TABLES`, so association writes
    bump ``evidence_epoch`` through the same per-dialect triggers as evidence
    writes — associations are an input to the OPENING_EVIDENCE trust filter, so an
    association-only mutation must invalidate opening-score batches exactly as an
    evidence mutation does.
    """

    __tablename__ = "analysis_cache_submission"
    __table_args__ = (
        Index(
            "idx_analysis_cache_submission_user",
            "user_id",
            "analysis_cache_id",
        ),
    )

    analysis_cache_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("analysis_cache.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )


class PositionAnalysisRow(Base):
    """Single trusted position winner keyed by ``normalized_fen`` (position grain).

    DISTINCT from the ``PositionAnalysis`` pydantic model + ``position_analysis:
    dict[str, PositionAnalysis]`` session response field in ``app/api/session.py``.
    That map is full-``fen_before``-keyed *wire* grain (one entry per played
    position in a game); this is normalized-FEN-keyed *storage* grain (one winning
    analysis per canonical position). The two share a name on purpose to mark the
    boundary — a storage row must NEVER be returned as the session map directly; an
    adapter is required. See epic g-position-analysis.

    Column conventions mirror :class:`AnalysisCache`, but this table is keyed by the
    normalized FEN (not ``(fen_before, move_uci)``) and is replaced over time rather
    than append-only, so it carries ``updated_at``. No Phase-1 code writes this
    table; Phase 2 backfill and Phase 3 winner-replacement do.
    """

    __tablename__ = "position_analysis"
    __table_args__ = (
        UniqueConstraint("normalized_fen", name="uq_position_analysis_normalized_fen"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    # Canonical 4-field FEN (see app.fen.normalize_fen) — the single lookup key and
    # the column the uniqueness winner-per-position invariant is enforced on.
    normalized_fen: Mapped[str] = mapped_column(Text, nullable=False)
    # Representative full FEN of the winning run, kept for provenance/sampling only.
    # NEVER used for lookup or uniqueness (that is normalized_fen's job).
    fen: Mapped[str] = mapped_column(Text, nullable=False)
    # A stored winner without a best move is meaningless, so this is NOT NULL.
    best_move_uci: Mapped[str] = mapped_column(String(5), nullable=False)
    best_move_san: Mapped[str | None] = mapped_column(String(10))
    # Space-joined UCI moves of the best-move principal variation.
    best_line_uci: Mapped[str | None] = mapped_column(Text)
    best_eval: Mapped[int | None] = mapped_column(Integer)
    # White-relative mate count for the best move (NULL when not a mate). First-class
    # / unconditional: omitting it would silently lose forced-mate preference when
    # Phase 4 cuts the tree root/move sort keys over to this table.
    best_eval_mate: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="precomputed"
    )
    # Provenance / quality metadata (mirrors AnalysisCache; see app/analysis_profiles.py).
    analysis_profile_id: Mapped[str | None] = mapped_column(String(64))
    engine_name: Mapped[str | None] = mapped_column(String(64))
    engine_version: Mapped[str | None] = mapped_column(String(64))
    engine_build: Mapped[str | None] = mapped_column(String(128))
    network_id: Mapped[str | None] = mapped_column(String(128))
    search_limit_type: Mapped[str | None] = mapped_column(String(16))
    search_limit_value: Mapped[int | None] = mapped_column(Integer)
    threads: Mapped[int | None] = mapped_column(Integer)
    hash_mb: Mapped[int | None] = mapped_column(Integer)
    multipv: Mapped[int | None] = mapped_column(Integer)
    eval_file_id: Mapped[str | None] = mapped_column(Text)
    eval_file_small_id: Mapped[str | None] = mapped_column(Text)
    analyzer_protocol_version: Mapped[str | None] = mapped_column(String(64))
    profile_manifest_digest: Mapped[str | None] = mapped_column(String(64))
    evidence_contract_id: Mapped[str | None] = mapped_column(String(64))
    # The analysis_cache.id the winner was projected/backfilled from (Phase 2 audit
    # trail). Plain nullable bigint, no FK, to keep backfill/delete ordering simple.
    source_cache_id: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # CONTRACT FOR PHASES 2/3: ``onupdate=func.now()`` fires only on ORM-flush
    # UPDATE and Core ``update()``. It does NOT fire on
    # ``insert().on_conflict_do_update()`` / bulk upserts — the likely
    # winner-replacement path. Any Core upsert/replacement MUST set ``updated_at``
    # explicitly in its conflict-update set (or add a DB trigger / server_onupdate)
    # so winner-replacement audit time is never silently stale.
    updated_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class PositionAnalysisConflict(Base):
    """Append-only audit sink for backfill/recompute disagreements at a position.

    A real storage table (never logs/comments): when Phase 2 backfill sees
    candidate ``analysis_cache`` rows that disagree on the winner for a
    ``normalized_fen``, it records the candidates and the per-axis disagreement
    here. Many records may accrue per FEN across recomputes, so ``normalized_fen``
    is indexed but NOT unique and there is no ``updated_at``. Only Phase 2 writes
    this; Phase 1 just creates it.
    """

    __tablename__ = "position_analysis_conflicts"
    __table_args__ = (
        Index("idx_position_analysis_conflicts_norm", "normalized_fen"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    normalized_fen: Mapped[str] = mapped_column(Text, nullable=False)
    # The selected winner's position_analysis.id when one was chosen. Plain nullable
    # bigint, no FK, to keep backfill/delete ordering simple in both Postgres and
    # the FK-off SQLite test schema.
    position_analysis_id: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    # JSON array of disagreeing analysis_cache.id values.
    candidate_cache_ids: Mapped[str | None] = mapped_column(Text)
    # JSON array of {cache_id, source, profile, contract, best_move_uci,
    # best_line_uci, best_eval, best_eval_mate} candidate summaries.
    candidate_summaries: Mapped[str | None] = mapped_column(Text)
    # Per-axis disagreement: JSON array of the distinct candidate values for that
    # axis, NULL when the axis agreed. Separate columns (not one blob) so Phase 2
    # audits can filter by axis; mate disagreement is captured first-class.
    best_move_disagreement: Mapped[str | None] = mapped_column(Text)
    pv_disagreement: Mapped[str | None] = mapped_column(Text)
    best_eval_disagreement: Mapped[str | None] = mapped_column(Text)
    best_eval_mate_disagreement: Mapped[str | None] = mapped_column(Text)
    # e.g. selected_dominant, conflict_quarantine, conflict_best_known_kept.
    policy_reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OpeningScoreBatch(Base):
    __tablename__ = "opening_score_batches"
    __table_args__ = (
        CheckConstraint("player_color in ('white','black')", name="ck_opening_score_batches_player_color"),
        UniqueConstraint("user_id", "player_color", "generation", name="uq_opening_score_batches_user_color_generation"),
        Index("idx_opening_score_batches_user_color", "user_id", "player_color", "generation"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    registry_fingerprint: Mapped[str | None] = mapped_column(Text)
    # Optional full content fingerprint over consumed evidence + registry/config.
    # Direct/release captures retain it for audit and raw-mutation checks; ordinary
    # scheduler batches leave it NULL and use the complete cheap signal below.
    inputs_fingerprint: Mapped[str | None] = mapped_column(Text)
    # Cheap freshness signal (g-jact), stamped at build time and SAMPLED BEFORE the
    # evidence read so each is a lower bound on the evidence in the batch:
    # - evidence_seq: the (user_id, player_color) OpeningScoreCursor.evidence_seq at
    #   build (per-user surfaces: session_moves / eligibility / blunders / reviews);
    # - cache_epoch: the global evidence_epoch value at build (shared surfaces:
    #   analysis_cache / position_analysis, advanced by DB triggers);
    # - scoped_shared_digest: hash over ONLY the shared digest lines (AC|/PA|/ACP|)
    #   at this batch's stored shared-FEN scope (opening_score_batch_shared_scope),
    #   so an epoch drift can be resolved without re-scanning session moves.
    # All NULL on pre-migration batches -> the cheap check reports stale -> rebuild.
    evidence_seq: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    cache_epoch: Mapped[int | None] = mapped_column(BIGINT_SQLITE)
    scoped_shared_digest: Mapped[str | None] = mapped_column(Text)
    computed_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    storage_format: Mapped[str] = mapped_column(String(16), nullable=False, server_default="legacy")


class EvidenceEpoch(Base):
    """Single-row global change counter for the SHARED evidence tables (g-jact).

    ``value`` is advanced by mandatory database triggers on every mutation of the
    three shared evidence surfaces. Proofs compare numerical order, so the
    singleton is fail-closed and monotonic: it cannot be deleted, truncated, or
    moved sideways/backward, and a shared write is rejected if the row is absent.
    A NULL epoch on a legacy/partial batch still fails freshness closed, but a live
    database may no longer silently continue through a missing singleton.
    """

    __tablename__ = "evidence_epoch"
    __table_args__ = (CheckConstraint("id = 1", name="ck_evidence_epoch_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False, server_default="0")


class SharedEvidenceScopeVersion(Base):
    """Last global shared-evidence change for one exact raw/normalized FEN.

    Source deletes update these rows rather than deleting them, preserving a
    tombstone for change-and-revert and delete history used by the session-start
    baseline proof.
    """

    __tablename__ = "shared_evidence_scope_versions"
    __table_args__ = (
        CheckConstraint(
            "kind in ('raw','norm')",
            name="ck_shared_evidence_scope_versions_kind",
        ),
    )

    kind: Mapped[str] = mapped_column(String(4), primary_key=True)
    fen: Mapped[str] = mapped_column(Text, primary_key=True)
    last_changed_epoch: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)


class SharedEvidenceScopeInvalidation(Base):
    """Last wholesale invalidation epoch for one shared-scope kind."""

    __tablename__ = "shared_evidence_scope_invalidations"
    __table_args__ = (
        CheckConstraint(
            "kind in ('raw','norm')",
            name="ck_shared_evidence_scope_invalidations_kind",
        ),
    )

    kind: Mapped[str] = mapped_column(String(4), primary_key=True)
    last_changed_epoch: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)


# Tables whose writes must advance EvidenceEpoch. ``20260708_01`` introduced the
# legacy triggers for the first two tables, ``20260727_01`` extended them to
# submissions, and ``20260809_01`` carries the current frozen ``SHARED_TABLES`` /
# per-event trigger generation. Keep that migration copy and this list in sync.
#
# ``analysis_cache_submission`` (g-v21l) is here for the same reason the evidence
# tables are: submitter associations gate the OPENING_EVIDENCE trust filter, so an
# association-only write changes which rows a user may read even though every
# evidence column stays byte-identical. Without the bump the cheap freshness check
# would re-arm a batch computed when its user could not read evidence they can now
# read.
EVIDENCE_EPOCH_SHARED_TABLES = (
    "analysis_cache",
    "position_analysis",
    "analysis_cache_submission",
)


def ensure_evidence_epoch_infrastructure(
    bind,
    *,
    assume_new_schema: bool = False,
) -> None:
    """Install the fail-closed epoch and scoped last-change trigger generation.

    ``Base.metadata.create_all`` creates tables but not triggers or singleton
    rows. Callers may opt into ``assume_new_schema`` only immediately after
    creating a known-empty schema. Established mode never heals missing proof
    state: row 1 and both invalidation rows must already exist or installation
    aborts. The drop/recreate runs inside one transaction/savepoint.
    """
    from sqlalchemy import text as _text
    from sqlalchemy.engine import Connection as _Connection

    events = ("INSERT", "UPDATE", "DELETE", "TRUNCATE")

    def _postgres_scope_select(table: str, event: str) -> str:
        if table == "analysis_cache":
            aliases = {
                "INSERT": ("new_rows",),
                "UPDATE": ("old_rows", "new_rows"),
                "DELETE": ("old_rows",),
            }[event]
            parts: list[str] = []
            for alias in aliases:
                parts.extend(
                    [
                        f"SELECT 'raw'::varchar(4) AS kind, fen_before AS fen FROM {alias}",
                        f"SELECT 'norm'::varchar(4) AS kind, normalized_fen_before AS fen "
                        f"FROM {alias} WHERE normalized_fen_before IS NOT NULL",
                    ]
                )
            return "\nUNION\n".join(parts)
        if table == "position_analysis":
            aliases = {
                "INSERT": ("new_rows",),
                "UPDATE": ("old_rows", "new_rows"),
                "DELETE": ("old_rows",),
            }[event]
            return "\nUNION\n".join(
                f"SELECT 'norm'::varchar(4) AS kind, normalized_fen AS fen FROM {alias}"
                for alias in aliases
            )
        id_sources = {
            "INSERT": "SELECT analysis_cache_id FROM new_rows",
            "UPDATE": (
                "SELECT analysis_cache_id FROM old_rows "
                "UNION SELECT analysis_cache_id FROM new_rows"
            ),
            "DELETE": "SELECT analysis_cache_id FROM old_rows",
        }
        return f"""
            WITH affected_ids AS ({id_sources[event]})
            SELECT 'raw'::varchar(4) AS kind, cache.fen_before AS fen
            FROM analysis_cache AS cache
            JOIN affected_ids ON affected_ids.analysis_cache_id = cache.id
            UNION
            SELECT 'norm'::varchar(4) AS kind, cache.normalized_fen_before AS fen
            FROM analysis_cache AS cache
            JOIN affected_ids ON affected_ids.analysis_cache_id = cache.id
            WHERE cache.normalized_fen_before IS NOT NULL
        """

    def _postgres_install(conn) -> None:
        conn.execute(_text("""
            CREATE OR REPLACE FUNCTION guard_evidence_epoch_mutation()
            RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'evidence_epoch singleton cannot be deleted';
                END IF;
                IF NEW.value <= OLD.value THEN
                    RAISE EXCEPTION 'evidence_epoch value must increase';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """))
        conn.execute(_text("""
            CREATE OR REPLACE FUNCTION reject_evidence_epoch_truncate()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'evidence_epoch singleton cannot be truncated';
            END;
            $$ LANGUAGE plpgsql
        """))
        conn.execute(_text(
            "DROP TRIGGER IF EXISTS trg_evidence_epoch_monotonic ON evidence_epoch"
        ))
        conn.execute(_text(
            "DROP TRIGGER IF EXISTS trg_evidence_epoch_no_truncate ON evidence_epoch"
        ))
        conn.execute(_text("""
            CREATE TRIGGER trg_evidence_epoch_monotonic
            BEFORE UPDATE OR DELETE ON evidence_epoch
            FOR EACH ROW EXECUTE FUNCTION guard_evidence_epoch_mutation()
        """))
        conn.execute(_text("""
            CREATE TRIGGER trg_evidence_epoch_no_truncate
            BEFORE TRUNCATE ON evidence_epoch
            FOR EACH STATEMENT EXECUTE FUNCTION reject_evidence_epoch_truncate()
        """))

        for table in EVIDENCE_EPOCH_SHARED_TABLES:
            conn.execute(_text(
                f"DROP TRIGGER IF EXISTS trg_{table}_evidence_epoch ON {table}"
            ))
            for event in events:
                event_lower = event.lower()
                trigger = f"trg_{table}_evidence_epoch_{event_lower}"
                function = f"track_{table}_evidence_{event_lower}"
                conn.execute(_text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
                if event == "TRUNCATE":
                    kinds = "('norm')" if table == "position_analysis" else "('raw','norm')"
                    body = f"""
                        UPDATE shared_evidence_scope_invalidations
                        SET last_changed_epoch = new_epoch
                        WHERE kind IN {kinds};
                    """
                else:
                    scope_select = _postgres_scope_select(table, event)
                    body = f"""
                        INSERT INTO shared_evidence_scope_versions
                            (kind, fen, last_changed_epoch)
                        SELECT affected.kind, affected.fen, new_epoch
                        FROM ({scope_select}) AS affected
                        WHERE affected.fen IS NOT NULL
                        GROUP BY affected.kind, affected.fen
                        ORDER BY affected.kind, affected.fen
                        ON CONFLICT (kind, fen) DO UPDATE
                        SET last_changed_epoch = EXCLUDED.last_changed_epoch;
                    """
                conn.execute(_text(f"""
                    CREATE OR REPLACE FUNCTION {function}() RETURNS trigger AS $$
                    DECLARE
                        new_epoch bigint;
                    BEGIN
                        IF (
                            SELECT count(*)
                            FROM shared_evidence_scope_invalidations
                            WHERE kind IN ('raw', 'norm')
                        ) <> 2 THEN
                            RAISE EXCEPTION 'shared evidence invalidation rows missing';
                        END IF;
                        UPDATE evidence_epoch
                        SET value = value + 1
                        WHERE id = 1
                        RETURNING value INTO new_epoch;
                        IF NOT FOUND THEN
                            RAISE EXCEPTION 'evidence_epoch singleton missing';
                        END IF;
                        {body}
                        RETURN NULL;
                    END;
                    $$ LANGUAGE plpgsql
                """))
                if event == "INSERT":
                    referencing = "REFERENCING NEW TABLE AS new_rows"
                elif event == "UPDATE":
                    referencing = (
                        "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows"
                    )
                elif event == "DELETE":
                    referencing = "REFERENCING OLD TABLE AS old_rows"
                else:
                    referencing = ""
                conn.execute(_text(f"""
                    CREATE TRIGGER {trigger}
                    AFTER {event} ON {table}
                    {referencing}
                    FOR EACH STATEMENT EXECUTE FUNCTION {function}()
                """))

    def _sqlite_version_statements(table: str, event: str) -> list[str]:
        aliases = {
            "INSERT": ("NEW",),
            "UPDATE": ("OLD", "NEW"),
            "DELETE": ("OLD",),
        }[event]
        statements: list[str] = []
        if table == "analysis_cache":
            for alias in aliases:
                statements.append(f"""
                    INSERT INTO shared_evidence_scope_versions
                        (kind, fen, last_changed_epoch)
                    VALUES ('raw', {alias}.fen_before,
                        (SELECT value FROM evidence_epoch WHERE id = 1))
                    ON CONFLICT(kind, fen) DO UPDATE SET
                        last_changed_epoch = excluded.last_changed_epoch;
                """)
                statements.append(f"""
                    INSERT INTO shared_evidence_scope_versions
                        (kind, fen, last_changed_epoch)
                    SELECT 'norm', {alias}.normalized_fen_before,
                        (SELECT value FROM evidence_epoch WHERE id = 1)
                    WHERE {alias}.normalized_fen_before IS NOT NULL
                    ON CONFLICT(kind, fen) DO UPDATE SET
                        last_changed_epoch = excluded.last_changed_epoch;
                """)
        elif table == "position_analysis":
            for alias in aliases:
                statements.append(f"""
                    INSERT INTO shared_evidence_scope_versions
                        (kind, fen, last_changed_epoch)
                    VALUES ('norm', {alias}.normalized_fen,
                        (SELECT value FROM evidence_epoch WHERE id = 1))
                    ON CONFLICT(kind, fen) DO UPDATE SET
                        last_changed_epoch = excluded.last_changed_epoch;
                """)
        else:
            for alias in aliases:
                statements.append(f"""
                    INSERT INTO shared_evidence_scope_versions
                        (kind, fen, last_changed_epoch)
                    SELECT 'raw', fen_before,
                        (SELECT value FROM evidence_epoch WHERE id = 1)
                    FROM analysis_cache
                    WHERE id = {alias}.analysis_cache_id
                    ON CONFLICT(kind, fen) DO UPDATE SET
                        last_changed_epoch = excluded.last_changed_epoch;
                """)
                statements.append(f"""
                    INSERT INTO shared_evidence_scope_versions
                        (kind, fen, last_changed_epoch)
                    SELECT 'norm', normalized_fen_before,
                        (SELECT value FROM evidence_epoch WHERE id = 1)
                    FROM analysis_cache
                    WHERE id = {alias}.analysis_cache_id
                      AND normalized_fen_before IS NOT NULL
                    ON CONFLICT(kind, fen) DO UPDATE SET
                        last_changed_epoch = excluded.last_changed_epoch;
                """)
        return statements

    def _sqlite_install(conn) -> None:
        conn.execute(_text("DROP TRIGGER IF EXISTS trg_evidence_epoch_monotonic"))
        conn.execute(_text("DROP TRIGGER IF EXISTS trg_evidence_epoch_no_delete"))
        conn.execute(_text("""
            CREATE TRIGGER trg_evidence_epoch_monotonic
            BEFORE UPDATE ON evidence_epoch
            WHEN NEW.value <= OLD.value
            BEGIN
                SELECT RAISE(ABORT, 'evidence_epoch value must increase');
            END
        """))
        conn.execute(_text("""
            CREATE TRIGGER trg_evidence_epoch_no_delete
            BEFORE DELETE ON evidence_epoch
            BEGIN
                SELECT RAISE(ABORT, 'evidence_epoch singleton cannot be deleted');
            END
        """))
        for table in EVIDENCE_EPOCH_SHARED_TABLES:
            for event in ("INSERT", "UPDATE", "DELETE"):
                trigger = f"trg_{table}_evidence_epoch_{event.lower()}"
                conn.execute(_text(f"DROP TRIGGER IF EXISTS {trigger}"))
                version_sql = "\n".join(
                    _sqlite_version_statements(table, event)
                )
                conn.execute(_text(f"""
                    CREATE TRIGGER {trigger}
                    AFTER {event} ON {table}
                    BEGIN
                        SELECT CASE WHEN NOT EXISTS (
                            SELECT 1 FROM evidence_epoch WHERE id = 1
                        ) THEN RAISE(ABORT, 'evidence_epoch singleton missing') END;
                        SELECT CASE WHEN (
                            SELECT count(*)
                            FROM shared_evidence_scope_invalidations
                            WHERE kind IN ('raw', 'norm')
                        ) <> 2 THEN RAISE(
                            ABORT, 'shared evidence invalidation rows missing'
                        ) END;
                        UPDATE evidence_epoch SET value = value + 1 WHERE id = 1;
                        {version_sql}
                    END
                """))

    def _install(conn) -> None:
        dialect = conn.dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError(f"unsupported evidence epoch dialect: {dialect}")

        if assume_new_schema:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS shared_evidence_scope_versions (
                    kind VARCHAR(4) NOT NULL,
                    fen TEXT NOT NULL,
                    last_changed_epoch BIGINT NOT NULL,
                    PRIMARY KEY (kind, fen),
                    CONSTRAINT ck_shared_evidence_scope_versions_kind
                        CHECK (kind IN ('raw','norm'))
                )
            """))
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS shared_evidence_scope_invalidations (
                    kind VARCHAR(4) PRIMARY KEY,
                    last_changed_epoch BIGINT NOT NULL,
                    CONSTRAINT ck_shared_evidence_scope_invalidations_kind
                        CHECK (kind IN ('raw','norm'))
                )
            """))
            epoch = conn.execute(_text(
                "SELECT value FROM evidence_epoch WHERE id = 1"
            )).scalar_one_or_none()
            if epoch is None:
                has_shared_rows = any(
                    conn.execute(_text(f"SELECT 1 FROM {table} LIMIT 1")).first()
                    is not None
                    for table in EVIDENCE_EPOCH_SHARED_TABLES
                )
                if has_shared_rows:
                    raise RuntimeError(
                        "cannot seed evidence_epoch after shared evidence exists"
                    )
                conn.execute(_text(
                    "INSERT INTO evidence_epoch (id, value) VALUES (1, 0)"
                ))
                epoch = 0
            if dialect == "postgresql":
                insert_invalidation = _text("""
                    INSERT INTO shared_evidence_scope_invalidations
                        (kind, last_changed_epoch)
                    VALUES ('raw', :epoch), ('norm', :epoch)
                    ON CONFLICT (kind) DO NOTHING
                """)
            else:
                insert_invalidation = _text("""
                    INSERT OR IGNORE INTO shared_evidence_scope_invalidations
                        (kind, last_changed_epoch)
                    VALUES ('raw', :epoch), ('norm', :epoch)
                """)
            conn.execute(insert_invalidation, {"epoch": int(epoch)})

        epoch = conn.execute(_text(
            "SELECT value FROM evidence_epoch WHERE id = 1"
        )).scalar_one_or_none()
        invalidation_count = conn.execute(_text("""
            SELECT count(*)
            FROM shared_evidence_scope_invalidations
            WHERE kind IN ('raw', 'norm')
        """)).scalar_one()
        if epoch is None or invalidation_count != 2:
            raise RuntimeError("established evidence epoch infrastructure is incomplete")

        if dialect == "postgresql":
            _postgres_install(conn)
        else:
            _sqlite_install(conn)

    def _run_transaction(conn) -> None:
        transaction = conn.begin_nested() if conn.in_transaction() else conn.begin()
        with transaction:
            _install(conn)

    if isinstance(bind, _Connection):
        _run_transaction(bind)
    else:
        with bind.connect() as conn:
            _run_transaction(conn)


class OpeningScoreBatchSharedScope(Base):
    """Per-batch shared-FEN scope for the scoped shared freshness digest (g-jact).

    Captured at build time from the raw-input digest derivation itself (the BROAD
    candidate set — every eligible player-color move lacking a primary eval — NOT
    the overlay's narrower fallback candidates): ``kind='raw'`` rows hold the raw
    candidate ``fen_before`` set (exact ``analysis_cache`` move-grain lookups),
    ``kind='norm'`` rows the normalized-FEN set (``position_analysis`` + legacy
    ``analysis_cache`` position lookups). When the global ``evidence_epoch`` has
    drifted past the batch's stamp, freshness re-hashes only the shared digest
    lines over this stored scope instead of re-deriving it from session moves.

    Cascades on batch delete so retention pruning removes scope rows through the
    same generation-retention path as the other per-batch read models.
    """

    __tablename__ = "opening_score_batch_shared_scope"
    __table_args__ = (
        CheckConstraint("kind in ('raw','norm')", name="ck_opening_score_batch_shared_scope_kind"),
        Index("idx_opening_score_batch_shared_scope_batch", "batch_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("opening_score_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    fen: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(4), nullable=False)


class OpeningPositionScore(Base):
    """Generation-scoped direct position-score read model for the opening tree.

    Sibling of :class:`UserOpeningScore`, persisted under the same
    ``opening_score_batches`` generation but keyed by ``(batch_id, normalized_fen)``
    instead of a named-root contract. Holds direct per-position metrics for the
    horizontal move tree so the tree read path never runs ``compute_root_score``
    once per visible card.

    Only rows the database actually needs are written (see
    ``opening_rootcalc.compute_position_scores``):

    - in-book positions with mastery evidence at/below the FEN (``has_evidence``);
    - connected observed off-book positions (``in_book`` is false), which may carry
      no-data metrics so the API can tell a navigable observed off-book node from
      an arbitrary unknown FEN.

    Static in-book positions with no evidence below are intentionally NOT
    materialized — they are already represented by ``OpeningGraph``; the API returns
    no-data for an in-graph FEN that is absent from the latest position batch. The
    four metric columns are nullable: ``has_evidence`` false means no-data (null
    score/confidence/coverage/weighted_depth, zero sample/game counts).

    ``batch_id`` cascades on delete from ``opening_score_batches`` exactly like
    ``user_opening_scores`` so retention pruning removes direct rows through the
    same generation-retention path.
    """

    __tablename__ = "opening_position_scores"
    __table_args__ = (
        CheckConstraint(
            "player_color in ('white','black')",
            name="ck_opening_position_scores_player_color",
        ),
        UniqueConstraint(
            "batch_id", "normalized_fen", name="uq_opening_position_scores_batch_fen"
        ),
        Index(
            "idx_opening_position_scores_user_color", "user_id", "player_color"
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("opening_score_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    # Normalized 4-field FEN — the position-score identity. Transpositions that
    # differ only in halfmove/fullmove clocks collapse to one row here.
    normalized_fen: Mapped[str] = mapped_column(Text, nullable=False)
    # True when the FEN is a reference OpeningGraph position. A persisted row with
    # in_book=False is a connected observed off-book node.
    in_book: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # True when mastery evidence exists at/below the FEN. False => no-data row:
    # the four metric columns are null and sample/game counts are zero.
    has_evidence: Mapped[bool] = mapped_column(Boolean, nullable=False)
    opening_score: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float | None] = mapped_column(Float)
    coverage: Mapped[float | None] = mapped_column(Float)
    weighted_depth: Mapped[float | None] = mapped_column(Float)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Distinct games over the reachable subtree (see RootScore.game_count).
    game_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_practiced_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    computed_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class OpeningPositionEdge(Base):
    """Generation-scoped observed-edge read model for the opening tree.

    Sibling of :class:`OpeningPositionScore`, persisted under the same
    ``opening_score_batches`` generation but keyed by ``(batch_id, parent_fen,
    child_fen)`` — mirroring the ``EvidenceOverlay`` edge key. It materializes the
    observed move edges (structural shape plus the ``traversal_count`` /
    ``live_attempts`` / ``live_passes`` counters) the ``/api/openings/tree`` builder
    needs, so the tree read path no longer rebuilds ``overlay_evidence`` (a full
    session-history replay) on the request thread. The builder loads rows lazily by
    ``(batch_id, parent_fen)`` so a warm read costs only bounded per-parent indexed
    lookups for the visible line and its rendered frontier.

    ``quality_sum`` / ``quality_count`` are deliberately OMITTED: the tree never
    reads them, and the scorer builds its own in-memory overlay during recompute.
    Edges are reconstructed for the tree as ``EdgeEvidence(..., quality_sum=0.0,
    quality_count=0)``. If the scorer is ever changed to read scores from this table
    instead of its own overlay, the two quality columns must be added here.

    ``batch_id`` cascades on delete from ``opening_score_batches`` exactly like
    ``opening_position_scores`` so retention pruning removes edge rows through the
    same generation-retention path.
    """

    __tablename__ = "opening_position_edges"
    __table_args__ = (
        CheckConstraint(
            "player_color in ('white','black')",
            name="ck_opening_position_edges_player_color",
        ),
        UniqueConstraint(
            "batch_id", "parent_fen", "child_fen",
            name="uq_opening_position_edges_batch_parent_child",
        ),
        Index(
            "idx_opening_position_edges_user_color", "user_id", "player_color"
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("opening_score_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    # Normalized 4-field FENs — the EvidenceOverlay edge identity. Transpositions
    # that differ only in clocks collapse to the same parent/child keys.
    parent_fen: Mapped[str] = mapped_column(Text, nullable=False)
    child_fen: Mapped[str] = mapped_column(Text, nullable=False)
    uci: Mapped[str] = mapped_column(Text, nullable=False)
    traversal_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    live_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    live_passes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # EdgeEvidence parity; not read by the tree.
    live_fails: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    computed_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class OpeningScoreCursor(Base):
    __tablename__ = "opening_score_cursors"
    __table_args__ = (
        CheckConstraint("player_color in ('white','black')", name="ck_opening_score_cursors_player_color"),
    )

    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True)
    player_color: Mapped[str] = mapped_column(String(5), primary_key=True)
    latest_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Per-(user,color) change counter over the PER-USER evidence surfaces the
    # opening-score digest consumes: session_moves content, game_sessions evidence
    # eligibility (SESSION_EVIDENCE_ELIGIBLE_SQL truth value), ghost-target blunders,
    # and blunder_reviews. Advanced by ``opening_cache.bump_evidence_seq`` at the
    # app-level choke-points, in the SAME transaction as the write it accounts for,
    # via an atomic in-DB column expression (never read-modify-write).
    #
    # OUT-OF-BAND-WRITER CONTRACT: any migration or maintenance script that mutates
    # session_moves, game_sessions (eligibility columns), blunders, or
    # blunder_reviews WITHOUT going through the app choke-points MUST either bump
    # OPENING_EVIDENCE_INPUTS_VERSION (globally invalidates every batch via the
    # registry fingerprint — the simplest safe hammer) or advance evidence_seq for
    # every affected (user_id, player_color) in the same migration. Otherwise a
    # stale batch is served as fresh FOREVER (the counter never advances).
    #
    # NOTE: this row is also upserted by ``reserve_opening_score_generation``; each
    # upsert's DO-UPDATE set_ must stay SINGLE-COLUMN (it owns latest_generation,
    # bump_evidence_seq owns evidence_seq) so neither clobbers the other.
    evidence_seq: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False, server_default="0")


class UserOpeningScore(Base):
    __tablename__ = "user_opening_scores"
    __table_args__ = (
        CheckConstraint("player_color in ('white','black')", name="ck_user_opening_scores_player_color"),
        UniqueConstraint("batch_id", "opening_key", name="uq_user_opening_scores_batch_opening"),
        Index("idx_user_opening_scores_batch", "batch_id"),
        Index("idx_user_opening_scores_user_color", "user_id", "player_color"),
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        BIGINT_SQLITE,
        ForeignKey("opening_score_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    opening_key: Mapped[str] = mapped_column(Text, nullable=False)
    opening_name: Mapped[str] = mapped_column(Text, nullable=False)
    opening_family: Mapped[str] = mapped_column(Text, nullable=False)
    opening_score: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    coverage: Mapped[float] = mapped_column(Float, nullable=False)
    weighted_depth: Mapped[float] = mapped_column(Float, nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    # Distinct games over the opening's reachable subtree (see RootScore.game_count).
    # server_default backfills batches written before this column existed; they
    # repopulate on the next recompute (forced by the OPENING_EVIDENCE_INPUTS_VERSION bump).
    game_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_practiced_at: Mapped[DateTime | None] = mapped_column(DateTime(timezone=True))
    strongest_branch_name: Mapped[str | None] = mapped_column(Text)
    strongest_branch_key: Mapped[str | None] = mapped_column(Text)
    strongest_branch_score: Mapped[float | None] = mapped_column(Float)
    weakest_branch_name: Mapped[str | None] = mapped_column(Text)
    weakest_branch_key: Mapped[str | None] = mapped_column(Text)
    weakest_branch_score: Mapped[float | None] = mapped_column(Float)
    underexposed_branch_name: Mapped[str | None] = mapped_column(Text)
    underexposed_branch_key: Mapped[str | None] = mapped_column(Text)
    underexposed_branch_value: Mapped[float | None] = mapped_column(Float)
    computed_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# Storage identity is independent of score-model identity. Current payload rows
# have stable IDs and no publication metadata. Their unique keys serve prefix reads.
MACHINE_KEY = Text(collation="C").with_variant(Text(collation="BINARY"), "sqlite")


class CurrentOpeningRoot(Base):
    __tablename__ = "opening_current_roots"
    __table_args__ = (
        UniqueConstraint("user_id", "player_color", "opening_key", name="uq_opening_current_roots_identity"),
        CheckConstraint("player_color in ('white','black')", name="ck_opening_current_roots_color"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    opening_key: Mapped[str] = mapped_column(MACHINE_KEY, nullable=False)
    opening_name: Mapped[str] = mapped_column(Text, nullable=False)
    opening_family: Mapped[str] = mapped_column(Text, nullable=False)
    opening_score: Mapped[float] = mapped_column(Float, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    coverage: Mapped[float] = mapped_column(Float, nullable=False)
    weighted_depth: Mapped[float] = mapped_column(Float, nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    game_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_practiced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    strongest_branch_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    strongest_branch_key: Mapped[str | None] = mapped_column(MACHINE_KEY, nullable=True)
    strongest_branch_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    weakest_branch_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    weakest_branch_key: Mapped[str | None] = mapped_column(MACHINE_KEY, nullable=True)
    weakest_branch_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    underexposed_branch_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    underexposed_branch_key: Mapped[str | None] = mapped_column(MACHINE_KEY, nullable=True)
    underexposed_branch_value: Mapped[float | None] = mapped_column(Float, nullable=True)


class CurrentOpeningPosition(Base):
    __tablename__ = "opening_current_positions"
    __table_args__ = (
        UniqueConstraint("user_id", "player_color", "normalized_fen", name="uq_opening_current_positions_identity"),
        CheckConstraint("player_color in ('white','black')", name="ck_opening_current_positions_color"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    normalized_fen: Mapped[str] = mapped_column(MACHINE_KEY, nullable=False)
    in_book: Mapped[bool] = mapped_column(Boolean, nullable=False)
    has_evidence: Mapped[bool] = mapped_column(Boolean, nullable=False)
    opening_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    coverage: Mapped[float | None] = mapped_column(Float, nullable=True)
    weighted_depth: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    game_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_practiced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CurrentOpeningEdge(Base):
    __tablename__ = "opening_current_edges"
    __table_args__ = (
        UniqueConstraint("user_id", "player_color", "parent_fen", "child_fen", name="uq_opening_current_edges_identity"),
        CheckConstraint("player_color in ('white','black')", name="ck_opening_current_edges_color"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, nullable=False)
    player_color: Mapped[str] = mapped_column(String(5), nullable=False)
    parent_fen: Mapped[str] = mapped_column(MACHINE_KEY, nullable=False)
    child_fen: Mapped[str] = mapped_column(MACHINE_KEY, nullable=False)
    uci: Mapped[str] = mapped_column(MACHINE_KEY, nullable=False)
    traversal_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    live_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    live_passes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    live_fails: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class CurrentOpeningScope(Base):
    __tablename__ = "opening_current_scope"
    __table_args__ = (
        CheckConstraint("player_color in ('white','black')", name="ck_opening_current_scope_color"),
        CheckConstraint("kind in ('raw','norm')", name="ck_opening_current_scope_kind"),
    )

    user_id: Mapped[int] = mapped_column(BIGINT_SQLITE, primary_key=True)
    player_color: Mapped[str] = mapped_column(String(5), primary_key=True)
    kind: Mapped[str] = mapped_column(MACHINE_KEY, primary_key=True)
    fen: Mapped[str] = mapped_column(MACHINE_KEY, primary_key=True)


# PostgreSQL table storage settings are DDL, not a SQLAlchemy Table dialect option.
# Install on model-driven schemas as well as in the frozen Alembic migration.
from sqlalchemy import DDL, event as schema_event  # noqa: E402

for _score_table in (CurrentOpeningRoot.__table__, CurrentOpeningPosition.__table__):
    schema_event.listen(
        _score_table, "after_create",
        DDL("ALTER TABLE %(fullname)s SET (fillfactor = 50)").execute_if(dialect="postgresql"),
    )
