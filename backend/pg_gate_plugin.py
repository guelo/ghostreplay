"""PostgreSQL test gate + fixtures (g-accuracy-schema).

Importable pytest plugin that owns everything PostgreSQL-backed tests need:

- the ``pg_gate`` marker (aliased as ``pg_required``) and its skip/fail gate,
- the fixed ``REQUIRED_PG_GATE_TESTS`` / ``REQUIRED_PG_GATE_PARAM_CASES``
  manifests plus the required-mode collection guards and skip-promotion
  hookwrapper that make the gate fail closed rather than pass with missing
  coverage,
- the shared migrated-schema fixtures (``pg_engine`` / ``pg_session_factory`` /
  ``pg_client``), protected by a database-scoped lease for the whole pytest
  invocation, and
- ``pg_migration_db``, a disposable-database fixture for migration tests that
  need to upgrade a fresh database from base.

All environment reads happen at fixture / collection call time (never frozen at
import) so a test can monkeypatch the relevant variables and the gate reacts.

Gate policy (see ``_pg_url`` / ``_require_pg``):

- Developer default (no URL, ``GHOSTREPLAY_REQUIRE_PG_TESTS`` unset): PG-backed
  tests SKIP cleanly.
- Required mode (``GHOSTREPLAY_REQUIRE_PG_TESTS=1``): a missing URL FAILS instead
  of skipping, so CI cannot silently drop PostgreSQL coverage.

``conftest.py`` activates this via ``pytest_plugins`` and re-exports
``pg_required`` / ``pg_gate`` so ``from conftest import pg_required`` keeps
working.

The required PostgreSQL gate command (CI and the release rehearsal) is::

    GHOSTREPLAY_REQUIRE_PG_TESTS=1 \\
    GHOSTREPLAY_TEST_PG_URL="postgresql://.../ghostreplay_test" \\
    GHOSTREPLAY_TEST_PG_MAINT_URL="postgresql://.../postgres" \\
    pytest -m pg_gate --strict-markers -rs

The require flag and a narrowed selection are mutually exclusive by design: the
flag asserts that the COMPLETE manifest ran, which a node id, ``-k`` or single-file
selection cannot satisfy, so the collection guards reject it. To run a subset (to
retry one failed test, say), unset the flag and keep both database URLs::

    env -u GHOSTREPLAY_REQUIRE_PG_TESTS \\
    GHOSTREPLAY_TEST_PG_URL="postgresql://.../ghostreplay_test" \\
    GHOSTREPLAY_TEST_PG_MAINT_URL="postgresql://.../postgres" \\
    pytest -rs path/to/test_file.py::test_name

Leave out ``-m pg_gate`` there, because it deselects a test that does not carry the
marker (the gate's own self-tests in ``test_pg_gate_plugin.py``, for example). A
subset run is not gate evidence, and without the flag a missing URL skips again.

Every invocation that selects either an ``@pg_gate`` test or one of the known
shared-schema PostgreSQL fixtures takes a session-scoped, two-key advisory lock when
the test URL is configured. The fixture check includes the deliberately unmarked
legacy analysis-cache and position-analysis PostgreSQL suites; SQLite-only selections
do not connect merely because an ambient URL exists. The lock is held across Alembic
setup, every per-test TRUNCATE or legacy-fixture write, and engine disposal, so two
pytest processes pointed at the same database serialize instead of resetting one
another's state. A contender immediately and periodically reports the holder from
``pg_locks`` / ``pg_stat_activity``. The dedicated lease session is labelled
``ghostreplay_pytest_schema_lease``, and PostgreSQL releases the lock automatically
if the pytest process dies.
"""

from __future__ import annotations

import os
import pathlib
import re
import time
import uuid
from collections.abc import Callable

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# Environment reads (always call-time, never module-level constants).
# ---------------------------------------------------------------------------


# How long ``_pg_pool_leak_guard`` waits for an in-flight connection to find its way
# back to the pool before calling it stranded. Generous enough that a thread finishing
# its return path is never mistaken for a leak, short enough that a real leak is
# reported against the test that caused it.
_POOL_DRAIN_GRACE_SECONDS = 5.0

# Ceiling on the per-test all-table TRUNCATE's wait for its ACCESS EXCLUSIVE locks.
# Nothing the suite itself owns is running when it fires, so waiting longer only
# converts an attributable failure into a hung run.
_TRUNCATE_LOCK_TIMEOUT = "20s"

# One fixed two-key advisory lock per DATABASE. PostgreSQL includes the current
# database in an advisory-lock tag, so runs against different disposable databases
# remain independent while every run sharing one GHOSTREPLAY_TEST_PG_URL contends on
# this key. The two-key space cannot collide with the one-key per-user graph locks.
_PG_SCHEMA_LEASE_CLASSID = 1_734_239_597
_PG_SCHEMA_LEASE_OBJID = 2
_PG_SCHEMA_LEASE_APP_NAME = "ghostreplay_pytest_schema_lease"
_PG_SCHEMA_LEASE_POLL_SECONDS = 0.25
_PG_SCHEMA_LEASE_REPORT_SECONDS = 30.0

# Selected items expose their transitive fixture closure through ``fixturenames``.
# Most shared-schema users carry ``@pg_gate``, but these names also cover the
# plugin fixtures and the two deliberately unmarked legacy PostgreSQL suites:
# ``pg_db`` in test_analysis_cache_repo.py and ``pg_pos_factory`` in
# test_position_analysis_write_policy.py. Keep this explicit rather than treating
# every configured run as PostgreSQL-backed; an ambient stale URL must remain inert
# for a genuinely SQLite-only selection.
_SHARED_PG_FIXTURE_NAMES = frozenset({
    "pg_client",
    "pg_db",
    "pg_engine",
    "pg_pos_factory",
    "pg_session_factory",
})

# The live ``pg_engine`` for this run, published by the fixture so the autouse pool
# leak guard can read it WITHOUT requesting the fixture (which would build an engine —
# or skip — for tests that never wanted one). ``None`` whenever no engine exists.
_LIVE_PG_ENGINE: dict[str, object] = {"engine": None}


def _pg_url() -> str | None:
    """URL of the shared PostgreSQL test database, or None when unset."""
    return os.getenv("GHOSTREPLAY_TEST_PG_URL") or os.getenv("TEST_DATABASE_URL_PG")


def _pg_maint_url() -> str | None:
    """Maintenance URL used ONLY to CREATE/DROP disposable databases.

    Deliberately separate from the app/test URL: authority to create and drop
    databases must come from an explicitly-provisioned maintenance connection,
    never from the connection the tests run their queries on.
    """
    return os.getenv("GHOSTREPLAY_TEST_PG_MAINT_URL")


def _require_pg() -> bool:
    """True when missing PostgreSQL URLs must FAIL rather than skip."""
    return os.getenv("GHOSTREPLAY_REQUIRE_PG_TESTS") == "1"


# Closing line of every required-mode collection error. The guards are right to
# reject a narrowed selection; this says what to do instead of doubting them.
# Conditional, because the same errors fire on a complete run when a gated test was
# renamed, deleted or left unmarked, and unsetting the flag is the wrong fix there.
_SUBSET_HINT = (
    "\nIf you meant to run a subset, unset GHOSTREPLAY_REQUIRE_PG_TESTS, set "
    "GHOSTREPLAY_TEST_PG_URL and GHOSTREPLAY_TEST_PG_MAINT_URL, and select by node "
    "id without -m pg_gate; the flag means the complete manifest ran."
)


# ---------------------------------------------------------------------------
# Marker + gate.
#
# ``pg_gate`` is the Release-A PostgreSQL gate marker: it identifies exactly the
# migration and concurrency proofs that the required-mode CI command
# (``GHOSTREPLAY_REQUIRE_PG_TESTS=1 pytest -m pg_gate``) must run against a real
# PostgreSQL. ``pg_required`` is a backward-compatible alias so the many
# ``from conftest import pg_required`` / ``@pg_required`` call sites keep applying
# this same marker object. The pre-existing analysis-cache and position-analysis
# PostgreSQL suites deliberately do NOT use this marker (they define their own
# module-local ``skipif``), so they stay out of the Release-A gate and keep their
# own skip behaviour.
# ---------------------------------------------------------------------------

pg_gate = pytest.mark.pg_gate
pg_required = pg_gate  # alias: both apply the pg_gate marker object.


# Fixed manifest of every Release-A PostgreSQL gate test, keyed by node identity
# (``path::function`` with any parametrization stripped). In required mode the
# collection guard fails hard if any identity here is absent from the gated
# selection, so a deleted / renamed / accidentally-unmarked invariant cannot
# silently drop out of CI coverage. Keep in lockstep with the ``@pg_gate``
# decorations across the Release-A test files.
REQUIRED_PG_GATE_TESTS = frozenset({
    "test_history_pg.py::test_pg_history_pages_return_every_game_once",
    "test_srs_retention_integration_pg.py::test_pg_state_creation_failure_rolls_back_before_legal_fallback",
    "test_srs_retention_integration_pg.py::test_pg_missing_state_is_created_before_target_publication",
    "test_srs_retention_integration_pg.py::test_pg_evidence_worker_commit_outliving_grace_is_not_lost",
    "test_srs_retention_gates.py::test_pg_randomized_commits_preserve_the_raw_oracle",
    "test_srs_retention_gates.py::test_pg_two_turnovers_account_for_net_storage",
    "test_srs_retention_integration_pg.py::test_pg_final_stamp_interlocks_with_real_fold_past_grace",
    "test_srs_retention_integration_pg.py::test_pg_computation_outliving_grace_falls_back_after_real_fold",
    "test_srs_retention_integration_pg.py::test_pg_endpoint_waits_for_actual_fold_then_rechecks_or_degrades",
    "test_srs_retention_integration_pg.py::test_pg_missing_authority_serves_legal_replay_without_maia",
    "test_srs_retention_integration_pg.py::test_pg_retention_cutoffs_are_exact_in_a_daylight_saving_session_zone",
    "test_opportunity_cleanup_pg.py::test_pg_activity_hint_is_database_stamped_coalesced_and_never_waits_for_upload",
    "test_opportunity_cleanup_pg.py::test_pg_activity_arriving_during_export_defers_normal_but_not_forced_transfer",
    "test_opportunity_cleanup_pg.py::test_pg_backlog_age_uses_same_pin_and_legacy_predicates_as_fold",
    "test_opportunity_cleanup_pg.py::test_pg_activity_migration_is_nullable_indexed_and_reversible",
    "test_compare_srs_reader_parity.py::test_pg_comparison_runs_in_one_read_only_repeatable_read_snapshot",

    "test_opponent_session_expiry.py::test_pg_default_start_and_fresh_database_publication",
    "test_opponent_session_expiry.py::test_pg_enforcement_uses_real_clock_after_transaction_start",
    "test_opponent_session_expiry.py::test_pg_replay_deleted_before_lookup_cannot_publish_replacement",
    "test_opponent_session_expiry.py::test_pg_conflict_winner_deleted_before_reselect_returns_503_then_410",
    "test_opponent_session_expiry.py::test_pg_deleted_root_proof_fails_closed",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock",
    "test_opponent_session_expiry.py::test_pg_replay_and_normal_record_do_not_wait_for_upload_lock",
    "test_opponent_session_expiry.py::test_pg_expiry_arithmetic_is_exact_in_a_daylight_saving_session_zone",

    "test_opening_score_storage_pg.py::test_pg_current_schema_model_and_migration_parity",
    "test_opening_score_storage_pg.py::test_pg_conversion_retirement_and_downgrade_guard",
    "test_opening_score_storage_pg.py::test_pg_atomic_failure_boundaries_and_commit_recovery",
    "test_opening_score_storage_pg.py::test_pg_publication_serialization_supersession_and_evidence_order",
    "test_opening_score_storage_pg.py::test_pg_lock_namespaces_colors_and_collision_isolation",
    "test_opening_score_storage_pg.py::test_pg_exact_diff_ids_collation_and_snapshot_rollback",

    # Reader publication boundaries (g-score-store-readers). Each one needs a
    # SECOND committing connection (SQLite's StaticPool has none) or the
    # REPEATABLE READ level the snapshot fallback falls back to, so none of them
    # can be stood in for by the SQLite suite.
    "test_opening_score_reader_pg.py::test_pg_a_publication_between_bounded_reads_is_retried_not_spliced",
    "test_opening_score_reader_pg.py::test_pg_a_retirement_before_the_first_query_is_retried",
    "test_opening_score_reader_pg.py::test_pg_a_publication_after_the_fence_is_served_as_read",
    "test_opening_score_reader_pg.py::test_pg_a_first_publication_invalidates_the_book_only_attempt",
    "test_opening_score_reader_pg.py::test_pg_a_retry_resets_every_attempt_and_never_re_enqueues",
    "test_opening_score_reader_pg.py::test_pg_a_neighbours_publication_never_invalidates_this_read",
    "test_opening_score_reader_pg.py::test_pg_a_cold_bootstrap_timeout_with_no_batch_stays_book_only",
    "test_opening_score_reader_pg.py::test_pg_two_invalidated_attempts_fall_back_to_a_coherent_snapshot",
    "test_opening_score_reader_pg.py::test_pg_the_snapshot_fallback_returns_the_connection_clean",
    "test_opening_score_reader_pg.py::test_pg_an_exact_retired_marker_never_resolves_current_rows",
    "test_opening_score_reader_pg.py::test_pg_mixed_format_pairs_read_side_by_side",
    "test_opening_score_reader_pg.py::test_pg_bounded_reads_never_scan_the_unmatched_table",
    "test_opening_score_reader_pg.py::test_pg_the_tree_read_takes_no_advisory_locks_and_waits_on_none",
    "test_opening_score_reader_pg.py::test_pg_the_session_start_proof_never_scans_global_shared_evidence",
    "test_drill_route_mode_migration.py::test_pg_route_mode_migration_constraints",
    "test_drill_line_clear_migration.py::test_pg_line_clear_migration_constraints",
    "test_drill_assignments_migration.py::test_pg_drill_assignments_migration",
    "test_drill_scheduler_pg.py::test_pg_starts_at_once_get_different_targets",
    "test_imported_games_migration.py::test_pg_imported_games_migration",
    "test_import_removal_pg.py::test_pg_the_delete_guard_lets_only_imports_go",
    "test_import_removal_pg.py::test_pg_a_review_on_its_way_is_seen",
    "test_import_removal_pg.py::test_pg_a_target_published_first_is_removed_with_its_facts",
    "test_import_removal_pg.py::test_pg_writers_that_wait_for_a_removal_do_without_the_target",
    "test_import_removal_pg.py::test_pg_a_game_that_ends_meanwhile_is_rated_from_the_remaining_games",
    "test_lichess_import_pg.py::test_pg_two_imports_of_one_game_store_it_once",
    "test_lichess_import_pg.py::test_pg_games_can_be_imported_again_after_a_purge",
    # Compact decision targeting: migration, counter parity and snapshot/upsert races.
    "test_opponent_decision_retention_migration.py::test_pg_backfill_command_refuses_initialized_deadlines",
    "test_opponent_decision_record.py::test_pg_conflicting_decisions_publish_only_winning_fact",
    "test_opponent_decision_retention_migration.py::test_pg_verification_uses_readonly_repeatable_snapshot",
    "test_opponent_decision_retention_migration.py::test_pg_fact_expansion_populated_upgrade",
    "test_opponent_decision_retention_migration.py::test_pg_backfill_cannot_overwrite_concurrent_winning_fact",
    "test_opponent_decision_retention_migration.py::test_pg_target_fact_reached_join_has_one_snapshot",
    "test_srs_opportunity.py::test_pg_target_fact_counters_match_raw_decisions",
    # Bounded decision cleanup (g-decision-cleanup). Every one of these is a
    # PostgreSQL-only guarantee: SKIP LOCKED, row-level FOR UPDATE OF that
    # deliberately excludes the parent, clock_timestamp() advancing inside a
    # transaction where now() cannot, a fact upsert racing its own deletion, and
    # the access paths that keep the sweep off the session history. SQLite
    # compiles the locking away and has no second committing connection.
    "test_opponent_decision_retention.py::test_pg_a_locked_envelope_is_skipped_and_taken_on_the_next_run",
    "test_opponent_decision_retention.py::test_pg_cleanup_never_locks_the_parent_session",
    "test_opponent_decision_retention.py::"
    "test_pg_deletion_authorizes_on_the_statement_clock_not_transaction_start",
    "test_opponent_decision_retention.py::test_pg_an_advancing_fact_upsert_survives_the_deleting_batch",
    "test_opponent_decision_retention.py::test_pg_targeted_counters_keep_one_snapshot_while_cleanup_deletes",
    "test_opponent_decision_retention.py::test_pg_replay_and_drill_proof_still_fail_closed_after_pruning",
    "test_opponent_decision_retention.py::test_pg_the_sweep_plans_never_scan_the_session_history",

    # SRS opportunity retention lifecycle (g-srs-retention-state). Every one of
    # these proves a PostgreSQL-only guarantee — a trigger, a transaction-local
    # custom setting, a deferred constraint trigger or clock_timestamp() inside
    # PL/pgSQL — that SQLite cannot stand in for.
    "test_opportunity_lifecycle_pg.py::test_deleting_a_session_below_the_fold_prefix_is_rejected",
    "test_opportunity_lifecycle_pg.py::test_the_prefix_guard_survives_turning_the_policy_back_off",
    "test_opportunity_lifecycle_pg.py::test_an_old_session_is_deletable_until_freezing_is_approved",
    "test_opportunity_lifecycle_pg.py::test_an_old_session_delete_is_rejected_once_freezing_is_enabled",
    "test_opportunity_lifecycle_pg.py::test_a_recent_session_delete_still_succeeds_under_freezing",
    "test_opportunity_lifecycle_pg.py::test_the_session_guard_uses_the_database_clock_not_transaction_start",
    "test_opportunity_lifecycle_pg.py::test_the_freeze_boundary_is_exact_elapsed_time_in_a_daylight_saving_zone",
    "test_opportunity_lifecycle_pg.py::test_deleting_a_frozen_event_row_directly_is_rejected",
    "test_opportunity_lifecycle_pg.py::test_the_fold_transfer_marker_allows_the_controlled_deletion",
    "test_opportunity_lifecycle_pg.py::test_deleting_the_parent_blunder_cascades_through_the_frozen_guard",
    "test_opportunity_lifecycle_pg.py::test_purge_deletes_every_piece_of_a_frozen_users_training_state",
    "test_opportunity_lifecycle_pg.py::test_a_purge_makes_opening_scores_built_before_it_stale",
    "test_opportunity_lifecycle_pg.py::test_a_partial_purge_fails_at_commit_and_rolls_back",
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match",
    "test_opportunity_lifecycle_pg.py::test_the_purge_marker_does_not_survive_the_transaction",
    "test_opportunity_lifecycle_pg.py::test_a_rolled_back_purge_leaves_the_escape_disarmed",
    "test_opportunity_lifecycle_pg.py::test_purge_rejects_an_unvalidated_owner",
    "test_opportunity_lifecycle_pg.py::test_a_user_with_no_retention_row_still_gets_the_completeness_check",
    "test_opportunity_lifecycle_pg.py::test_a_clean_purge_of_a_user_with_no_retention_row_commits",
    "test_opportunity_lifecycle_pg.py::test_the_guards_take_no_advisory_lock",
    "test_opportunity_compaction_migration.py::test_retention_storage_migration_backfills_zero_rows",
    "test_opportunity_compaction_migration.py::test_the_backfill_stamps_the_review_basis_of_already_reviewed_blunders",
    "test_opportunity_compaction_migration.py::test_the_backfill_never_overwrites_a_concurrent_writers_values",
    "test_opportunity_compaction_migration.py::test_downgrade_refuses_to_destroy_folded_evidence",
    "test_opportunity_lifecycle_pg.py::test_a_review_succeeds_while_an_unrelated_evidence_user_lock_is_held",
    "test_opportunity_lifecycle_pg.py::test_a_review_is_stamped_with_the_database_clock",
    "test_opportunity_lifecycle_pg.py::test_a_policy_change_commits_while_a_user_lock_is_held",
    "test_opportunity_lifecycle_pg.py::test_both_m_directions_leave_the_fold_prefix_alone",

    # Target publication against folding (g-srs-target-publish). FOR SHARE /
    # FOR UPDATE NOWAIT contention, the 750 ms acquisition budget, a clock
    # sampled after a wait and a transaction a lock timeout has ABORTED: SQLite
    # renders none of them, so these are the only proof the interlock holds.
    "test_srs_target_publication_pg.py::test_pg_a_fold_is_skipped_while_a_publication_holds_the_share_lock",
    "test_srs_target_publication_pg.py::test_pg_a_skipped_fold_leaves_the_sweep_transaction_usable",
    "test_srs_target_publication_pg.py::test_pg_publication_waits_for_a_short_fold_then_rechecks_the_prefix",
    "test_srs_target_publication_pg.py::test_pg_a_long_fold_times_the_publication_out_and_leaks_no_lock",
    "test_srs_target_publication_pg.py::test_pg_the_freeze_check_reads_the_clock_after_the_wait",
    "test_srs_target_publication_pg.py::test_pg_a_rolled_back_publication_publishes_nothing_and_frees_the_row",
    "test_srs_target_publication_pg.py::test_pg_a_suppressed_publication_replays_a_committed_targeted_winner",
    "test_srs_target_publication_pg.py::test_pg_a_suppressed_target_is_refused_before_anything_is_written",
    "test_srs_target_publication_pg.py::test_pg_two_publications_for_one_user_do_not_block_each_other",
    "test_srs_target_publication_pg.py::test_pg_the_endpoint_targets_normally_when_nothing_holds_the_row",
    "test_srs_target_publication_pg.py::test_pg_the_endpoint_serves_a_persisted_legal_move_under_contention",
    "test_srs_target_publication_pg.py::test_pg_a_contended_insert_is_bounded_and_degrades",
    "test_srs_target_publication_pg.py::test_pg_a_disconnected_publisher_holds_nothing",
    "test_srs_target_publication_pg.py::test_pg_an_idle_publication_is_terminated_and_frees_the_row",
    "test_srs_target_publication_pg.py::test_pg_publication_does_not_contend_with_a_session_row_lock",
    "test_srs_target_publication_pg.py::test_pg_a_first_publication_creates_the_row_and_a_racing_one_degrades",

    # The compactor itself (g-srs-fold-recovery). Every acquisition is try-/NOWAIT,
    # every way a batch can end has to leave the user's locks behind it, and a
    # backend terminated mid-transaction has to give them back. None of that is a
    # SQLite property: the deterministic suite proves the arithmetic, and these
    # prove the lock manager agrees.
    "test_opportunity_compaction_pg.py::test_pg_a_review_holding_the_blunder_row_defers_the_fold_immediately",
    "test_opportunity_compaction_pg.py::test_pg_a_publication_holding_the_state_row_skips_only_this_user",
    "test_opportunity_compaction_pg.py::test_pg_an_evidence_writer_holding_the_user_lock_skips_the_fold",
    "test_opportunity_compaction_pg.py::test_pg_a_batch_that_overruns_its_deadline_rolls_back_and_frees_its_locks",
    "test_opportunity_compaction_pg.py::test_pg_a_cancelled_statement_rolls_back_and_frees_its_locks",
    "test_opportunity_compaction_pg.py::test_pg_a_stalled_client_is_terminated_and_its_locks_are_released",
    "test_opportunity_compaction_pg.py::test_pg_a_connection_whose_rollback_fails_is_discarded_and_frees_its_locks",
    "test_opportunity_compaction_pg.py::test_pg_only_the_fold_transfer_may_delete_a_frozen_event_row",
    "test_opportunity_compaction_pg.py::test_pg_a_committed_fold_leaves_a_manifest_and_a_verified_artifact",
    "test_opportunity_compaction_pg.py::test_pg_restoring_one_batch_leaves_the_generator_for_the_batches_behind_it",
    "test_opportunity_compaction_pg.py::test_pg_a_generator_behind_the_restored_ids_refuses_instead_of_colliding",
    "test_opportunity_compaction_pg.py::test_pg_a_cancelled_interlock_acquisition_is_not_a_publication_skip",
    "test_opportunity_compaction_pg.py::test_pg_a_fold_in_flight_cannot_commit_into_a_window_a_restore_just_cleared",
    "test_opportunity_compaction_pg.py::test_pg_the_anchor_clear_waits_for_a_manifest_that_has_not_committed",
    "test_opportunity_compaction_pg.py::test_pg_a_training_history_purge_takes_the_fold_manifest_and_its_export",
    # The fold manifest, the recovery-window anchor and the seven-day rollback
    # rehearsal, on the real migrated schema and its delete guards.
    "test_opportunity_compaction_migration.py::test_the_manifest_migration_is_additive_and_leaves_the_anchor_null",
    "test_opportunity_compaction_migration.py::test_a_full_rollback_restores_raw_history_alongside_later_writes",
    "test_opportunity_compaction_migration.py::test_the_downgrade_refuses_while_rows_are_deleted_and_after_the_window",
    # game-end / post-end /moves cached-accuracy write hooks (g-accuracy-hooks)
    "test_accuracy_hooks.py::test_pg_game_end_first_then_late_moves_heals",
    "test_accuracy_hooks.py::test_pg_game_end_lock_serializes_concurrent_late_moves",
    "test_accuracy_hooks.py::test_pg_moves_first_then_game_end_sees_committed_inputs",
    "test_accuracy_hooks.py::test_pg_moves_lock_serializes_concurrent_game_end",
    # checkmate final-ply eval backfill: Phase A REPEATABLE READ read-only snapshot,
    # parent-session FOR NO KEY UPDATE lock, and cached-accuracy recompute on the
    # migrated schema (g-eh2w data repair for g-hs78)
    "test_backfill_checkmate_final_ply_evals.py::test_pg_run_recomputes_accuracy_and_bumps_under_real_locks",
    # draw final-ply eval backfill: same Phase A REPEATABLE READ read-only snapshot,
    # parent-session FOR NO KEY UPDATE lock, and cached-accuracy recompute on the
    # migrated schema (g-c60b data repair, sibling of the checkmate backfill above)
    "test_backfill_draw_final_ply_evals.py::test_pg_run_recomputes_accuracy_and_bumps_under_real_locks",
    # Session-start baseline migration/trigger contract (g-f3m4): exact scope
    # tracking, monotonic singleton guards, TRUNCATE invalidation, downgrade
    # restoration, and deterministic multi-row version lock order.
    "test_baseline_watermark_pg.py::test_pg_baseline_watermark_migration_cycle_and_truncate_contract",
    "test_baseline_watermark_pg.py::test_pg_submission_multirow_opposite_orders_do_not_deadlock",
    # blunder NKU idempotency (g-writer-locks)
    "test_blunder_api.py::test_record_blunder_concurrent_same_key_records_once",
    # advisory lock before the first graph write + cursor-is-last on the
    # first-blunder path (g-n6c2). Postgres-only by necessity: the lock is a no-op
    # off Postgres, so the SQLite suite is blind to its position.
    "test_blunder_api.py::test_pg_blunder_advisory_lock_precedes_writes_and_cursor_is_last",
    # Avg CPL aggregates reach round_half_up_cpl as a Decimal, un-cast (g-22t8.5).
    # SQLite's AVG already returns a float, so this cast guard only bites on the real
    # dialect — it is the one check a float() regression cannot pass.
    "test_centipawn_loss.py::test_pg_cpl_aggregates_reach_helper_as_decimal",
    # branch-scoped route / next-opponent stale-write locks (g-branch-locks)
    "test_branch_locks.py::test_next_opponent_releases_lock_before_post_root_steering_so_moves_commits",
    "test_branch_locks.py::test_next_opponent_stale_converted_falls_through",
    "test_branch_locks.py::test_next_opponent_stale_failed_returns_400",
    "test_branch_locks.py::test_route_check_off_route_yields_to_concurrent_root_reached",
    "test_branch_locks.py::test_route_check_root_reached_snapshot_preserves_concurrent_failure",
    "test_branch_locks.py::test_route_check_target_reached_yields_to_concurrent_failure",
    # write-once drill evidence boundary under real row-lock contention
    # (g-root-confirm-api). The single-connection SQLite engine cannot stage the race
    # that decides which of two confirmations stamps the ply.
    "test_drill_root_confirmation.py::test_concurrent_confirmations_converge_on_one_ply",
    # per-user graph-write advisory lock (g-graph-lock)
    "test_graph_write_lock.py::test_recording_times_out_and_persists_nothing_when_lock_held",
    "test_graph_write_lock.py::test_recording_vs_recording_serialize",
    "test_graph_write_lock.py::test_reverted_lock_reproduces_opposite_order_deadlock",
    "test_graph_write_lock.py::test_worker_vs_recording_serialize",
    # rated game-end users-row lock + games_played-first durable head (g-rating-serial)
    "test_rating_serialize.py::test_concurrent_double_end_one_session_loser_gets_400",
    "test_rating_serialize.py::test_cursor_writer_completes_while_end_paused_in_rating",
    "test_rating_backfill.py::test_pg_script_waits_for_a_rebuild_in_progress",
    "test_rating_serialize.py::test_pg_failed_rebuild_statement_never_stops_a_rated_end",
    "test_rating_serialize.py::test_pg_rebuild_and_rated_end_leave_one_chain",
    "test_rating_serialize.py::test_same_user_distinct_session_ends_chain_cleanly",
    "test_rating_serialize.py::test_users_lock_prevents_lost_games_played_update",
    # session /moves shared-graph advisory serialization (g-graph-lock)
    "test_session_graph_lock.py::test_moves_concurrent_same_opening_serialize",
    "test_session_graph_lock.py::test_moves_does_not_block_on_held_lock_production_shape",
    "test_session_graph_lock.py::test_moves_graph_lock_retry_succeeds",
    "test_session_graph_lock.py::test_moves_graph_lock_timeout_degrades",
    # SRS review NKU idempotency (g-writer-locks)
    "test_srs_api.py::test_srs_review_concurrent_same_key_single_row",
    # Five retained SRS counters and scoring after API removal (g-srs-api-counters)
    "test_srs_opportunity.py::test_five_counter_contract_postgres",
    # Private evidence completion observations and original-table retention census.
    "test_srs_write_telemetry_pg.py::test_completion_bound_uses_post_commit_database_time",
    "test_srs_write_telemetry_pg.py::test_census_original_pairs_pins_storage_and_aggregate_privacy",
    "test_srs_write_telemetry_pg.py::test_empty_census_and_invalid_candidates",
    # SRS/moves cross-root deadlock matrix (g-writer-locks); param cases pinned below
    "test_writer_locks.py::test_srs_moves_cross_root_lock_matrix",
    # Release-A schema migration on a disposable PostgreSQL DB (g-accuracy-schema)
    "test_release_a_migrations.py::test_pg_disposable_release_a_migration",
    # Revision-fenced move-line migration: constant default, statement-clock
    # receipt, FK/uniques/checks, invalid writes, and downgrade/re-upgrade.
    "test_session_move_line_migration.py::"
    "test_pg_move_line_migration_catalog_defaults_and_constraints",
    # Observation-only opening-boundary additions: all named PostgreSQL checks
    # are installed validated and reject invalid direct writes.
    "test_opening_boundary_migration.py::test_pg_boundary_migration_constraints",
    # Release-B backfill/repair correctness core (g-b-backfill-core). The
    # NOT VALID -> validated CHECK transition, the frozen visibility predicate's
    # parity with app/session_contracts.py, and the ply-coordinate detectors'
    # parity with the frozen validator. None of the three is observable from the
    # SQLite migration suite: the CHECK has no NOT VALID state there, the ORM
    # predicate is never exercised against the frozen SQL copy, and
    # PLY_DETECTOR_ONE_PG differs from its SQLite twin by exactly the
    # CAST(:sid AS uuid) that fails when the bind arrives as text.
    "test_release_b_pg_matrix.py::test_pg_release_b_validates_the_not_valid_check",
    "test_release_b_pg_matrix.py::test_pg_population_parity_matrix",
    # The guarded update's typed arrays across an all-NULL / mixed / all-scored
    # batch, plus the one-server-statement property. SQLite's guarded update is a
    # per-row statement with no arrays, so it cannot express any of this.
    "test_release_b_pg_matrix.py::"
    "test_pg_guarded_update_typed_arrays_all_null_mixed_and_all_scored",
    # The nil UUID is a schema-valid session ID; a sentinel-cursor keyset sweep
    # would skip it and then fail to converge.
    "test_release_b_pg_matrix.py::test_pg_nil_uuid_session_is_backfilled",
    "test_release_b_pg_matrix.py::test_pg_detector_parity",
    "test_release_b_pg_matrix.py::test_pg_integer_division_floors_like_the_validator",
    # The sizing harness's empty teardown point. Only reachable on PostgreSQL:
    # the failure needs PLY_DETECTOR_SQL over uuid session ids against a row that
    # already carries a served value on a broken grid.
    "test_release_b_pg_matrix.py::"
    "test_pg_synthesize_stamped_empties_both_populations_with_broken_grids_present",
    # The two dimension readings the synthesis moves between
    # (g-b-size-harness-defects). PostgreSQL-only for the same reason: the
    # displacement is produced by synthesize_repair, whose candidate selection and
    # ply deletion run through PLY_DETECTOR_SQL over uuid session ids.
    "test_release_b_pg_matrix.py::test_pg_the_harness_records_the_reading_its_synthesis_moved",
    # Release-B runtime envelope (g-b-runtime-envelope). Every one of these is
    # structurally invisible to the SQLite suite: SQLite has no statement_timeout
    # and no lock_timeout, no FOR NO KEY UPDATE SKIP LOCKED, no second writer to
    # stall, no pg_stat_activity/pg_locks to observe, and no per-batch transactions
    # on an independent connection.
    #
    # The VALIDATE lock-timeout leak (SET LOCAL is transaction-scoped and env.py
    # opens one transaction around the whole run).
    "test_release_b_pg_runtime.py::test_pg_validate_lock_timeout_does_not_leak_into_the_row_locks",
    # The arming rule, in both modes: the armed value is the LEAST of every budget
    # the statement spends from, and a scan never receives a batch allowance.
    "test_release_b_pg_runtime.py::"
    "test_pg_per_batch_arming_is_non_increasing_and_never_a_fresh_batch_allowance",
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_arming_draws_on_the_residual_stall_budget_from_the_first_lock",
    "test_release_b_pg_runtime.py::"
    "test_pg_the_materialization_and_the_assertions_never_get_a_batch_allowance",
    # Scan accounting: the per-path counts under lock, the zero-population path, the
    # already-stamped boundary, and one scan per PASS rather than per batch.
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_scans_under_lock_is_a_bound_and_each_path_is_exact",
    "test_release_b_pg_runtime.py::test_pg_both_populations_zero_takes_no_row_lock_and_scans_twice",
    "test_release_b_pg_runtime.py::test_pg_one_scan_per_pass_not_one_per_batch",
    "test_release_b_pg_runtime.py::"
    "test_pg_backfill_issues_one_selection_sweep_and_one_convergence_count_per_pass",
    # The sweep model (g-b-sweep-batch-cost): the page formula against the
    # runner's actual paging, the frozen pair against a real fixture-scale sweep,
    # and the stale-population postcondition of the row-cloning helper.
    "test_release_b_pg_runtime.py::test_pg_sweep_page_count_matches_the_model",
    "test_release_b_pg_runtime.py::test_pg_frozen_sweep_model_covers_a_live_sweep",
    "test_release_b_pg_runtime.py::"
    "test_pg_synthesize_sessions_establishes_the_stale_population_it_promises",
    # The materialization's transaction contract is MODE-SPLIT, and the one
    # invariant both modes share is that it takes no row lock of its own.
    "test_release_b_pg_runtime.py::"
    "test_pg_materialization_commits_before_the_batch_loop_in_per_batch_mode",
    "test_release_b_pg_runtime.py::"
    "test_pg_materialization_runs_inside_alembics_transaction_in_atomic_mode",
    "test_release_b_pg_runtime.py::"
    "test_pg_materialization_takes_no_row_lock_of_its_own_in_either_mode",
    # The per-batch runner: its own labelled connection with an explicitly closed
    # setup transaction, SKIP LOCKED convergence, the exhaustion template, and
    # durability of committed batches across a failure.
    "test_release_b_pg_runtime.py::"
    "test_pg_per_batch_runner_labels_its_own_connection_and_commits_the_setup_first",
    "test_release_b_pg_runtime.py::"
    "test_pg_skipped_rows_converge_across_passes_and_a_zero_row_pass_is_never_success",
    "test_release_b_pg_runtime.py::"
    "test_pg_a_permanently_locked_row_exhausts_the_pass_bound_with_the_exact_template",
    "test_release_b_pg_runtime.py::test_pg_earlier_batches_stay_durable_when_a_later_one_fails",
    # Enforcement, for slow SQL as well as slow Python, plus budget carry-over.
    "test_release_b_pg_runtime.py::"
    "test_pg_a_slow_statement_is_cancelled_at_its_armed_timeout_and_rolls_back",
    "test_release_b_pg_runtime.py::test_pg_the_guarded_update_inherits_only_what_the_load_left",
    "test_release_b_pg_runtime.py::test_pg_slow_python_compute_rolls_the_batch_back",
    "test_release_b_pg_runtime.py::test_pg_repair_batches_obey_the_same_budget",
    # The observed-lock-hold tripwire is PER-BATCH MODE ONLY. The atomic negative is
    # what forbids the revision from claiming a measurement it cannot make.
    "test_release_b_pg_runtime.py::"
    "test_pg_the_observed_lock_hold_tripwire_fires_after_teardown_and_raises",
    "test_release_b_pg_runtime.py::test_pg_atomic_mode_has_no_lock_hold_tripwire_to_fire",
    # A per-wait cap bounds one wait and never their sum; the residual stall budget
    # bounds the sum. The companion negative is what makes it a proof of a budget.
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_cumulative_lock_waits_breach_the_residual_budget",
    "test_release_b_pg_runtime.py::"
    "test_pg_the_same_waits_complete_cleanly_under_a_budget_that_absorbs_them",
    # The env.py stall probe: it measures THROUGH the commit, on both paths.
    "test_release_b_pg_runtime.py::test_pg_the_stall_probe_measures_through_the_commit",
    "test_release_b_pg_runtime.py::test_pg_the_stall_probe_still_reports_on_a_failing_upgrade",
    # Relation growth that leaves BOTH populations bit-for-bit unchanged.
    "test_release_b_pg_runtime.py::"
    "test_pg_growth_in_neither_population_still_moves_the_growth_factors",
    # The probe is armed, so its cancellation must reach the frozen template.
    "test_release_b_pg_runtime.py::"
    "test_pg_a_cancelled_dimension_probe_arrives_as_the_frozen_template",
    # The six interleavings, split by mode — live-first is reachable only in atomic
    # mode, because per-batch selection locks at selection time.
    "test_release_b_pg_runtime.py::test_pg_atomic_backfill_yields_to_a_hook_that_wrote_first",
    "test_release_b_pg_runtime.py::"
    "test_pg_per_batch_selection_skips_a_row_a_hook_holds_and_the_hook_wins",
    "test_release_b_pg_runtime.py::"
    "test_pg_per_batch_migration_first_blocks_the_writer_until_the_batch_commits",
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_repair_re_read_skips_a_grid_the_hook_already_repaired",
    "test_release_b_pg_runtime.py::test_pg_the_repair_nulls_a_broken_row_when_no_hook_intervenes",
    "test_release_b_pg_runtime.py::"
    "test_pg_per_batch_repair_selection_already_holds_the_lock_the_hook_needs",
    # The Phase 3 fixture digest, moved one bound column at a time against a real
    # database (g-b-sizing-harness). The static test beside it says the digest is
    # SCOPED to the revision's input columns; only this one says the SQL built from
    # them actually varies with each — in both directions, so an unbound column may
    # not move it either. PostgreSQL-only by construction: the digest runs over uuid
    # session ids, and the run drops and restores `ck_game_sessions_mode_drill_state`
    # / `ck_game_sessions_drill_rating_boundary` by reading their definitions back
    # from `pg_get_constraintdef`, so that `session_mode` and `drill_state` can each
    # be moved ALONE. Pinned because the digest is the whole expiry rule for the
    # sizing artifacts: uncollected, the fixture claim silently weakens to row counts.
    "test_release_b_sizing.py::"
    "test_the_fixture_digest_moves_for_every_input_and_for_nothing_else",
    # Release-B single-runner guard + stall observation (g-b-runner-guard). The
    # session-scoped two-key advisory guard on a dedicated connection, its survival
    # across 20260709_02's autocommit-block commit, cross-process serialization
    # proven exactly-once by audit counters, the Config.attributes acquisition
    # timeout, fail-safe release, the "Alembic owns the migration transaction"
    # ordering, and the migration connection's in-flight application_name. None is
    # observable from the SQLite suite: SQLite has no advisory locks, no
    # autocommit-block commit to survive, no cross-process migration proxy, and no
    # pg_stat_activity/pg_locks to observe.
    "test_migration_guard.py::test_pg_guard_held_across_the_whole_chain_from_base",
    "test_migration_guard.py::test_pg_seeded_concurrent_backfill_is_applied_exactly_once",
    "test_migration_guard.py::test_pg_acquisition_timeout_raises_concurrent_migration_error",
    "test_migration_guard.py::test_pg_guard_is_released_when_the_migration_fails",
    "test_migration_guard.py::test_pg_alembic_owns_the_migration_transaction",
    "test_migration_guard.py::test_pg_statement_timeout_does_not_carry_into_the_next_revision",
    "test_migration_guard.py::test_pg_migration_application_name_is_visible_in_flight",
    # Frozen-cohort capture: the consistency fence + atomic publication
    # (g-p4ih-capture). The contract under test IS PostgreSQL REPEATABLE READ
    # snapshot isolation — a concurrent evidence write that the snapshot must not
    # see and the post-snapshot re-read must — so none of it is expressible off
    # the real dialect.
    "test_capture_cohort_pg.py::test_a_killed_lock_holder_releases_immediately_with_no_stale_reap",
    "test_capture_cohort_pg.py::test_a_losing_capture_reads_no_evidence_at_all",
    "test_capture_cohort_pg.py::test_a_rejection_and_a_crash_are_different_diagnostics",
    "test_capture_cohort_pg.py::test_candidate_disappearance_triggers_retry",
    "test_capture_cohort_pg.py::test_candidate_set_appearance_triggers_retry",
    "test_capture_cohort_pg.py::test_concurrent_capture_refused_before_reading",
    "test_capture_cohort_pg.py::test_dialect_refuses_non_postgres",
    "test_capture_cohort_pg.py::test_first_rename_failure_leaves_the_prior_pair_untouched",
    "test_capture_cohort_pg.py::test_guard_pair_movement_triggers_retry",
    "test_capture_cohort_pg.py::test_inter_rename_failure_is_recoverable_mismatched_pair",
    "test_capture_cohort_pg.py::test_missing_output_directory_is_a_typed_refusal",
    "test_capture_cohort_pg.py::test_movement_every_attempt_exhausts_with_no_side_effects",
    "test_capture_cohort_pg.py::test_orphan_replaced_on_rerun",
    "test_capture_cohort_pg.py::test_published_artifact_is_0600",
    "test_capture_cohort_pg.py::test_quiescent_run_completes_first_attempt",
    "test_capture_cohort_pg.py::test_release_guard_shape_at_source_fails",
    "test_capture_cohort_pg.py::test_rerun_is_byte_identical",
    "test_capture_cohort_pg.py::test_retry_then_succeed_on_first_attempt_movement",
    "test_capture_cohort_pg.py::test_schema_v3_captures_distinct_contributing_sessions_by_mode",
    "test_capture_cohort_pg.py::test_self_check_failure_leaves_prior_untouched",
    "test_capture_cohort_pg.py::test_self_check_rejects_a_cohort_the_candidate_selector_would_reject",
    "test_capture_cohort_pg.py::test_self_check_runs_real_scoring_and_publishes",
    "test_capture_cohort_pg.py::test_session_mode_mapping_movement_retries_even_when_scorer_freshness_does_not",
    "test_capture_cohort_pg.py::test_starvation_regression_global_epoch_only_does_not_retry",
    "test_capture_cohort_pg.py::test_strict_mode_retries_on_global_epoch_movement",
    "test_capture_cohort_pg.py::test_the_child_exits_one_without_a_traceback_on_a_self_check_crash",
    "test_capture_cohort_pg.py::test_the_locks_are_held_across_BOTH_renames",
    "test_capture_cohort_pg.py::test_threshold_crossing_movement_alone_can_exhaust_the_fence",
    "test_capture_cohort_pg.py::test_threshold_crossing_write_to_a_non_captured_pair_triggers_retry",
    "test_capture_cohort_pg.py::test_unavailable_epoch_strict_fails_default_stamps_null",
    # The self-check's unexpected-failure boundary; param cases pinned below.
    "test_capture_cohort_pg.py::test_unexpected_self_check_failures_stay_inside_the_typed_boundary",
    # The full launch from a clean committed clone: fence against a real snapshot,
    # real scoring, both renames, and the reviewable provenance diff.
    "test_capture_end_to_end.py::test_a_crash_between_the_two_renames_fails_closed_and_reruns_clean",
    "test_capture_end_to_end.py::test_a_second_capture_to_the_same_output_is_refused",
    "test_capture_end_to_end.py::test_full_capture_publishes_artifact_and_reviewable_provenance_diff",
    # Replay-cache digest agreement between its two formatters
    # (g-overlay-evidence-reuse). _build_move_rows VALIDATES against the digest
    # _probe_sql computes in the database and STORES the one _session_digest_body
    # (+ the dialect's _body_fold) computes in python; a dialect-specific
    # divergence (integer/timestamp rendering, a collation-dependent ORDER BY, a
    # NULL that string_agg drops instead of rendering as the sentinel, md5
    # disagreeing with hashlib) breaks nothing visibly — it silently turns every
    # warm overlay build back into a full history replay. PostgreSQL is also the
    # only dialect that FOLDS the body server-side, which is what keeps the
    # probe's payload O(sessions); on SQLite the fold is the identity and proves
    # nothing. Pinned, or the whole reuse claim rests on SQLite alone.
    "test_opening_evidence_digest_pg.py::test_md5_fold_pair_agrees_and_keys_match_end_to_end",
    "test_opening_evidence_digest_pg.py::test_null_evals_use_the_sentinel_not_an_empty_field",
    "test_opening_evidence_digest_pg.py::test_probe_ordering_is_collation_independent",
    "test_opening_evidence_digest_pg.py::test_probe_payload_is_fixed_size_per_session",
    "test_opening_evidence_digest_pg.py::test_raw_digest_folds_pgn_once_via_postgres_uuid_keys",
    "test_opening_evidence_digest_pg.py::"
    "test_real_recompute_persists_l2_across_caller_rollback",
    "test_opening_evidence_digest_pg.py::test_sql_and_python_digest_bodies_are_byte_equal",
    "test_opening_evidence_digest_pg.py::test_warm_rebuild_on_postgres_fetches_no_rows",
    # The in-memory opening history (g-6qwoj). Its per-game keys come from PostgreSQL-only
    # SQL, so on SQLite a different key is used and proves nothing about these. A key that
    # misses an edit serves stale scores. Real threads and connections are only here too.
    "test_opening_history_pg.py::test_pg_an_upload_landing_mid_run_discards_it_and_the_next_run_is_exact",
    "test_opening_history_pg.py::test_pg_concurrent_builds_and_writes_converge",
    "test_opening_history_pg.py::test_pg_every_kind_of_edit_equals_a_full_rebuild",
    "test_opening_history_pg.py::test_pg_every_route_gives_a_game_the_same_key",
    "test_opening_history_pg.py::test_pg_failed_drills_are_scored_over_http_from_the_held_history",
    "test_opening_history_pg.py::test_pg_key_moves_with_every_column_the_replay_reads",
    "test_opening_history_pg.py::test_pg_new_game_fetches_only_its_own_rows",
    "test_opening_history_pg.py::test_pg_random_edits_never_diverge",
    "test_opening_history_pg.py::test_pg_restart_loads_from_the_stored_replay_cache",
    "test_opening_history_pg.py::test_pg_second_build_waits_for_a_load_in_progress",
    # The weekly scorecard's read-only production transaction (g-cohort-scorecard).
    "test_cohort_scorecard.py::test_pg_cli_reports_from_one_read_only_snapshot",
    "test_rating_by_bot_period.py::test_pg_cli_reads_in_one_read_only_transaction",
    # The shared-schema pytest lease (g-pytest-tmp-collide). Two complete pytest
    # subprocesses target one disposable database concurrently; the second records a
    # failed pg_try_advisory_lock while the first owns a committed sentinel row, and
    # both pass only if Alembic/TRUNCATE stays blocked until the first process releases.
    "test_pg_gate_plugin.py::test_pg_schema_lease_serializes_two_pytest_invocations",
    # The unmarked legacy suites migrate an empty shared database (g-pg-cache-db-order).
    "test_pg_gate_plugin.py::test_pg_legacy_suite_migrates_an_empty_database",
})

# The SRS/moves cross-root lock matrix must run all four session/blunder lock
# combinations. Pin the exact bracketed case IDs so silently dropping any row of
# the matrix (e.g. the both-FOR-UPDATE deadlock case) fails the gate rather than
# quietly shrinking it.
REQUIRED_PG_GATE_PARAM_CASES = frozenset({
    "test_pg_gate_plugin.py::test_pg_legacy_suite_migrates_an_empty_database[analysis-cache]",
    "test_pg_gate_plugin.py::test_pg_legacy_suite_migrates_an_empty_database[position-analysis]",
    "test_drill_scheduler_pg.py::test_pg_starts_at_once_get_different_targets[2-2-False]",
    "test_drill_scheduler_pg.py::test_pg_starts_at_once_get_different_targets[2-2-True]",
    "test_drill_scheduler_pg.py::test_pg_starts_at_once_get_different_targets[1-1-False]",
    "test_import_removal_pg.py::test_pg_a_game_that_ends_meanwhile_is_rated_from_the_remaining_games[removal]",
    "test_import_removal_pg.py::test_pg_a_game_that_ends_meanwhile_is_rated_from_the_remaining_games[game]",
    "test_history_pg.py::test_pg_history_pages_return_every_game_once[1]",
    "test_history_pg.py::test_pg_history_pages_return_every_game_once[2]",
    "test_history_pg.py::test_pg_history_pages_return_every_game_once[100]",
    "test_srs_retention_gates.py::test_pg_randomized_commits_preserve_the_raw_oracle[7]",
    "test_srs_retention_gates.py::test_pg_randomized_commits_preserve_the_raw_oracle[29]",
    "test_srs_retention_integration_pg.py::test_pg_final_stamp_interlocks_with_real_fold_past_grace[commit]",
    "test_srs_retention_integration_pg.py::test_pg_final_stamp_interlocks_with_real_fold_past_grace[rollback]",
    "test_srs_retention_integration_pg.py::test_pg_final_stamp_interlocks_with_real_fold_past_grace[disconnect]",
    "test_srs_retention_integration_pg.py::test_pg_endpoint_waits_for_actual_fold_then_rechecks_or_degrades[short]",
    "test_srs_retention_integration_pg.py::test_pg_endpoint_waits_for_actual_fold_then_rechecks_or_degrades[timeout]",
    "test_srs_retention_integration_pg.py::test_pg_missing_authority_serves_legal_replay_without_maia[policy]",
    "test_srs_retention_integration_pg.py::test_pg_missing_authority_serves_legal_replay_without_maia[targeted_history]",
    "test_srs_retention_integration_pg.py::test_pg_retention_cutoffs_are_exact_in_a_daylight_saving_session_zone[fall_back]",
    "test_srs_retention_integration_pg.py::test_pg_retention_cutoffs_are_exact_in_a_daylight_saving_session_zone[spring_forward]",
    "test_opponent_session_expiry.py::test_pg_expiry_arithmetic_is_exact_in_a_daylight_saving_session_zone[fall_back]",
    "test_opponent_session_expiry.py::test_pg_expiry_arithmetic_is_exact_in_a_daylight_saving_session_zone[spring_forward]",
    "test_opportunity_lifecycle_pg.py::test_the_freeze_boundary_is_exact_elapsed_time_in_a_daylight_saving_zone[America/Los_Angeles]",
    "test_opportunity_lifecycle_pg.py::test_the_freeze_boundary_is_exact_elapsed_time_in_a_daylight_saving_zone[Australia/Sydney]",
    # Both builder seams are distinct publication windows: the edge case splices
    # wave 1 into wave 2, the position case races the final fence. And the
    # bounded-read plan has to hold for the marker format that does NOT own the
    # table being probed, in both directions.
    "test_opening_score_reader_pg.py::test_pg_a_publication_between_bounded_reads_is_retried_not_spliced[lookup_observed_edges_for_parents]",
    "test_opening_score_reader_pg.py::test_pg_a_publication_between_bounded_reads_is_retried_not_spliced[lookup_position_scores_for_batch]",
    "test_opening_score_reader_pg.py::test_pg_bounded_reads_never_scan_the_unmatched_table[legacy]",
    "test_opening_score_reader_pg.py::test_pg_bounded_reads_never_scan_the_unmatched_table[current]",
    "test_opening_score_reader_pg.py::test_pg_the_session_start_proof_never_scans_global_shared_evidence[legacy]",
    "test_opening_score_reader_pg.py::test_pg_the_session_start_proof_never_scans_global_shared_evidence[current]",
    # Each marker combination is its own case: half a marker set must be no
    # marker at all, so "mode only" and "owner only" have to be named, not
    # summarized by a single happy-path entry.
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match[absent]",
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match[mode-only]",
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match[owner-only]",
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match[wrong-mode]",
    "test_opportunity_lifecycle_pg.py::test_the_purge_escape_requires_an_exact_mode_and_owner_match[wrong-owner]",
    "test_opportunity_lifecycle_pg.py::test_both_m_directions_leave_the_fold_prefix_alone[shorten]",
    "test_opportunity_lifecycle_pg.py::test_both_m_directions_leave_the_fold_prefix_alone[lengthen]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[boundary]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[terminal_race]",
    "test_opponent_session_expiry.py::test_pg_deleted_root_proof_fails_closed[opponent]",
    "test_opponent_session_expiry.py::test_pg_deleted_root_proof_fails_closed[player]",
    "test_opponent_session_expiry.py::test_pg_enforcement_uses_real_clock_after_transaction_start[admission]",
    "test_opponent_session_expiry.py::test_pg_enforcement_uses_real_clock_after_transaction_start[publication]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[root]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[off_route]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[observed_root]",
    "test_opponent_session_expiry.py::test_pg_expiry_rechecked_after_existing_session_lock[serve]",
    # Three interleavings of a fact upsert against its own deleting batch: an
    # advance that already committed must keep the fact, one still holding its
    # row lock must be skipped rather than waited on, and a delete that wins must
    # still let a genuinely new decision reinsert. Summarizing them as one case
    # would lose whichever direction stopped being collected — and the middle one
    # is the only case where both connections are open at the same instant.
    "test_opponent_decision_retention.py::"
    "test_pg_an_advancing_fact_upsert_survives_the_deleting_batch[committed_upsert_first]",
    "test_opponent_decision_retention.py::"
    "test_pg_an_advancing_fact_upsert_survives_the_deleting_batch[uncommitted_upsert_during]",
    "test_opponent_decision_retention.py::"
    "test_pg_an_advancing_fact_upsert_survives_the_deleting_batch[delete_first]",
    # The first-run backlog and the steady-state remainder plan differently
    # enough to be worth pinning apart: the shape this design refuses is a scan
    # of every historical expired session, once per page. Both cases EXPLAIN the
    # sweep's own statement builders, so neither can pass against a lookalike.
    "test_opponent_decision_retention.py::"
    "test_pg_the_sweep_plans_never_scan_the_session_history[backlog]",
    "test_opponent_decision_retention.py::"
    "test_pg_the_sweep_plans_never_scan_the_session_history[steady_state]",

    "test_writer_locks.py::test_srs_moves_cross_root_lock_matrix[both_for_update]",
    "test_writer_locks.py::test_srs_moves_cross_root_lock_matrix[both_nku]",
    "test_writer_locks.py::test_srs_moves_cross_root_lock_matrix[session_fu_blunder_nku]",
    "test_writer_locks.py::test_srs_moves_cross_root_lock_matrix[session_nku_blunder_fu]",
    # Release B's three-way ply-coordinate detector parity. All five row sets are
    # pinned individually so a case that stops being collected fails the manifest
    # check instead of silently reducing coverage to whatever still runs. The
    # empty set is the case most likely to diverge — count(*) over an empty CTE
    # versus the validator's early return on [].
    "test_release_b_pg_matrix.py::test_pg_detector_parity[well_formed]",
    "test_release_b_pg_matrix.py::test_pg_detector_parity[gap]",
    "test_release_b_pg_matrix.py::test_pg_detector_parity[white_white_adjacency]",
    "test_release_b_pg_matrix.py::test_pg_detector_parity[contiguous_surplus]",
    "test_release_b_pg_matrix.py::test_pg_detector_parity[empty]",
    # ATOMIC_SCANS_UNDER_LOCK is a MAXIMUM over paths, not an identity, so all three
    # reachable atomic paths are pinned individually. The repair-only case is the one
    # most likely to be dropped and the one that matters most: with nothing to
    # back-fill the FIRST row lock is the repair's own, taken AFTER the
    # materialization, so only TWO scans are under lock. A suite that lost it would
    # silently reduce the proof to "3 on every path", which is wrong about where the
    # first lock falls.
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_scans_under_lock_is_a_bound_and_each_path_is_exact[stale_and_repair]",
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_scans_under_lock_is_a_bound_and_each_path_is_exact[stale_only]",
    "test_release_b_pg_runtime.py::"
    "test_pg_atomic_scans_under_lock_is_a_bound_and_each_path_is_exact[repair_only]",
    # Each exception the self-check's scoring pass can raise outside the artifact
    # vocabulary is pinned: dropping one would silently narrow the proof that the
    # subcommand still emits a typed diagnostic instead of a traceback.
    "test_capture_cohort_pg.py::"
    "test_unexpected_self_check_failures_stay_inside_the_typed_boundary[boom0]",
    "test_capture_cohort_pg.py::"
    "test_unexpected_self_check_failures_stay_inside_the_typed_boundary[boom1]",
    "test_capture_cohort_pg.py::"
    "test_unexpected_self_check_failures_stay_inside_the_typed_boundary[boom2]",
})


def pytest_configure(config: pytest.Config) -> None:
    # Registering the marker keeps it valid under --strict-markers.
    config.addinivalue_line(
        "markers",
        "pg_gate: Release-A PostgreSQL migration/concurrency proof. Needs "
        "GHOSTREPLAY_TEST_PG_URL; skips in developer-default mode, and under "
        "GHOSTREPLAY_REQUIRE_PG_TESTS=1 a missing URL (or any residual skip) FAILS.",
    )


def _is_gated(item: pytest.Item) -> bool:
    """True for a ``@pg_gate`` (== ``@pg_required``) test."""
    return item.get_closest_marker("pg_gate") is not None


def _gate_identity(nodeid: str) -> str:
    """Function identity of a node id, with any ``[param]`` suffix stripped."""
    return nodeid.split("[", 1)[0]


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Gate ``@pg_gate`` tests on the PostgreSQL URL, at setup time."""
    if not _is_gated(item):
        return
    if _pg_url():
        return
    if _require_pg():
        pytest.fail(
            "GHOSTREPLAY_REQUIRE_PG_TESTS=1 but GHOSTREPLAY_TEST_PG_URL is not set",
            pytrace=False,
        )
    pytest.skip("GHOSTREPLAY_TEST_PG_URL not set; PostgreSQL-backed test skipped")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Required-mode collection guards (no-ops in developer-default mode).

    ``trylast`` so this runs AFTER pytest's own ``-m`` / ``-k`` deselection and
    therefore validates the tests that will actually run. Together these make it
    impossible for the required PostgreSQL gate to pass while silently running
    zero — or an incomplete set of — the Release-A invariants:

    * an empty gated selection is a hard ``UsageError`` (a marker typo or an
      over-narrow ``-k`` would otherwise report "0 selected" and exit green);
    * every identity in ``REQUIRED_PG_GATE_TESTS`` must be collected; and
    * every case in ``REQUIRED_PG_GATE_PARAM_CASES`` must be collected.
    """
    if not _require_pg():
        return
    gated = [item for item in items if _is_gated(item)]
    if not gated:
        raise pytest.UsageError(
            "GHOSTREPLAY_REQUIRE_PG_TESTS=1 but no @pg_gate tests were selected; "
            "the PostgreSQL release gate would report success with zero coverage."
            + _SUBSET_HINT
        )
    collected_ids = {_gate_identity(item.nodeid) for item in gated}
    missing = sorted(REQUIRED_PG_GATE_TESTS - collected_ids)
    if missing:
        raise pytest.UsageError(
            "@pg_gate manifest incomplete under GHOSTREPLAY_REQUIRE_PG_TESTS=1; "
            "these required test identities were not collected: "
            + ", ".join(missing)
            + _SUBSET_HINT
        )
    collected_cases = {item.nodeid for item in gated if "[" in item.nodeid}
    missing_cases = sorted(REQUIRED_PG_GATE_PARAM_CASES - collected_cases)
    if missing_cases:
        raise pytest.UsageError(
            "@pg_gate matrix incomplete under GHOSTREPLAY_REQUIRE_PG_TESTS=1; "
            "these required parametrized cases were not collected: "
            + ", ".join(missing_cases)
            + _SUBSET_HINT
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """Promote any residual skip on a ``@pg_gate`` test to a failure in required mode.

    The setup gate already turns a missing URL into a failure, but a test body or
    fixture could still ``pytest.skip(...)`` (or carry a ``skip``/``xfail`` marker)
    for some other reason. In required mode that would be an invisible hole in the
    gate, so convert every such skipped report into a failure — **including an
    xfailed one** (a failing ``@pytest.mark.xfail`` / ``pytest.xfail()`` is reported
    as ``outcome="skipped"`` with ``wasxfail``, and an xfailed required proof must
    not exit green). Developer-default mode is untouched, so ``@pg_gate`` tests
    still skip cleanly without a URL.

    This wrapper is registered after core (via conftest ``pytest_plugins``), so it
    is the outermost makereport wrapper and observes the report *after* the core
    skipping plugin has already converted a failing xfail into a skip.
    """
    report = yield
    if _require_pg() and _is_gated(item) and report.skipped:
        was_xfail = hasattr(report, "wasxfail")
        report.outcome = "failed"
        report.longrepr = (
            f"@pg_gate test {item.nodeid} was "
            f"{'XFAILED' if was_xfail else 'SKIPPED'} under "
            f"GHOSTREPLAY_REQUIRE_PG_TESTS=1 (residual "
            f"{'xfail' if was_xfail else 'skip'} promoted to failure): "
            f"{report.longrepr}"
        )
    return report


# ---------------------------------------------------------------------------
# Shared migrated-schema fixtures (moved verbatim from conftest.py).
#
# These exercise behaviour SQLite cannot: real SELECT ... FOR UPDATE row locks
# and the partial unique index on blunder_reviews. The schema under test is the
# ALEMBIC-MIGRATED one (never create_all from models, never drop_all), so PG
# behaviour tests always exercise the real migrated DDL. A PostgreSQL advisory
# lease makes the schema exclusive to this pytest invocation; inside that lease,
# per-test isolation still comes from TRUNCATE.
# ---------------------------------------------------------------------------


def _normalized_pg_url(raw: str) -> str:
    # Imported lazily so plugin import stays cheap and app-independent at collect.
    from app.database_url import _normalize_postgres_scheme

    return _normalize_postgres_scheme(raw)


def _pg_schema_lease_holders(connection: Connection) -> str:
    """Describe the backend currently holding this database's schema lease."""
    try:
        rows = connection.execute(
            text(
                "SELECT a.pid, a.application_name, a.state, a.wait_event_type, "
                "       a.wait_event, a.backend_start, left(a.query, 160) AS query "
                "FROM pg_locks AS l "
                "JOIN pg_stat_activity AS a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' "
                "  AND l.database = ("
                "      SELECT oid FROM pg_database WHERE datname = current_database()"
                "  ) "
                "  AND l.classid::bigint = :classid "
                "  AND l.objid::bigint = :objid "
                "  AND l.objsubid = 2 "
                "  AND l.granted "
                "ORDER BY a.backend_start"
            ).bindparams(
                classid=_PG_SCHEMA_LEASE_CLASSID,
                objid=_PG_SCHEMA_LEASE_OBJID,
            )
        ).mappings().all()
    except Exception as exc:  # noqa: BLE001 - diagnostics must not stop the wait
        try:
            connection.rollback()
        except Exception:
            pass
        return f"<could not inspect holder: {exc!r}>"
    if not rows:
        return "<holder changed before it could be inspected>"
    return "; ".join(repr(dict(row)) for row in rows)


def _pg_schema_lease_wait_reporter(config: pytest.Config) -> Callable[[str], None]:
    """Return an uncaptured reporter so a blocked gate is visibly making progress."""
    terminal = config.pluginmanager.get_plugin("terminalreporter")
    if terminal is not None:
        return terminal.write_line
    return lambda message: print(message, flush=True)


def _acquire_pg_schema_lease(
    url: str, *, report_wait: Callable[[str], None] | None = None
) -> tuple[Engine, Connection]:
    """Serialize pytest invocations that target the same PostgreSQL database.

    The lease uses a dedicated ``NullPool`` connection and a SESSION advisory
    lock.  It is acquired before Alembic or the ordinary pooled test engine can
    touch the schema.  A clean teardown explicitly unlocks it; closing the backend
    session is the fail-safe release for an exception, interrupt, or process death.

    There is deliberately no short timeout. A second correctly configured gate is
    expected to wait for the first complete run, not fail merely because that run
    is exercising a long PostgreSQL concurrency proof. Nonblocking lock attempts
    keep that wait observable: the terminal names the current holder immediately
    and periodically until the lease becomes available.
    """
    lease_engine = create_engine(url, poolclass=NullPool)
    lease_connection = None
    try:
        lease_connection = lease_engine.connect()
        lease_connection.execute(
            text("SELECT set_config('application_name', :v, false)").bindparams(
                v=_PG_SCHEMA_LEASE_APP_NAME
            )
        )
        lease_connection.commit()

        database = make_url(url).database or "<unknown>"
        waiting_since = None
        next_report_at = 0.0
        while True:
            acquired = lease_connection.execute(
                text(
                    "SELECT pg_try_advisory_lock(:classid, :objid)"
                ).bindparams(
                    classid=_PG_SCHEMA_LEASE_CLASSID,
                    objid=_PG_SCHEMA_LEASE_OBJID,
                )
            ).scalar()
            if acquired:
                # The advisory lock is session-scoped and survives this commit.
                # Committing leaves the otherwise-idle lease visible as `idle`,
                # not `idle in transaction`, for the duration of the test run.
                lease_connection.commit()
                if waiting_since is not None and report_wait is not None:
                    report_wait(
                        "Acquired PostgreSQL pytest schema lease for "
                        f"database={database!r} after "
                        f"{time.monotonic() - waiting_since:.1f}s."
                    )
                break

            holders = _pg_schema_lease_holders(lease_connection)
            lease_connection.commit()
            now = time.monotonic()
            if waiting_since is None:
                waiting_since = now
            if report_wait is not None and now >= next_report_at:
                report_wait(
                    "Waiting for PostgreSQL pytest schema lease "
                    f"database={database!r} key=({_PG_SCHEMA_LEASE_CLASSID}, "
                    f"{_PG_SCHEMA_LEASE_OBJID}) for "
                    f"{now - waiting_since:.1f}s; holder(s): {holders}"
                )
                next_report_at = now + _PG_SCHEMA_LEASE_REPORT_SECONDS
            time.sleep(_PG_SCHEMA_LEASE_POLL_SECONDS)
    except BaseException:
        # Preserve the acquisition error. Always invalidate after the best-effort
        # rollback so PostgreSQL ends the session and releases any lock that may
        # have been granted immediately before the failure surfaced.
        if lease_connection is not None:
            try:
                lease_connection.rollback()
            except BaseException:
                pass
            try:
                lease_connection.invalidate()
            except BaseException:
                pass
            try:
                lease_connection.close()
            except BaseException:
                pass
        try:
            lease_engine.dispose()
        except BaseException:
            pass
        raise
    return lease_engine, lease_connection


def _release_pg_schema_lease(lease: tuple[Engine, Connection]) -> None:
    """Release the pytest schema lease without masking the test run's result."""
    lease_engine, lease_connection = lease
    try:
        released = lease_connection.execute(
            text("SELECT pg_advisory_unlock(:classid, :objid)").bindparams(
                classid=_PG_SCHEMA_LEASE_CLASSID,
                objid=_PG_SCHEMA_LEASE_OBJID,
            )
        ).scalar()
        lease_connection.commit()
    except Exception:
        released = False
    if not released:
        try:
            # End the backend session; PostgreSQL then releases every session lock.
            lease_connection.invalidate()
        except Exception:
            pass
    try:
        lease_connection.close()
    except Exception:
        pass
    try:
        lease_engine.dispose()
    except Exception:
        pass


def _selected_run_needs_pg_schema_lease(session: pytest.Session) -> bool:
    """True when a selected test can touch the shared PostgreSQL schema."""
    return any(
        _is_gated(item)
        or not _SHARED_PG_FIXTURE_NAMES.isdisjoint(
            getattr(item, "fixturenames", ())
        )
        for item in session.items
    )


@pytest.fixture(scope="session", autouse=True)
def _pg_schema_lease(request: pytest.FixtureRequest):
    """Hold exclusive schema ownership for a selected PostgreSQL-backed run.

    Autouse covers ``@pg_gate`` tests that use only ``pg_migration_db`` and so never
    request this fixture. The two unmarked legacy suites take the lease through
    ``pg_engine``. Holding through session teardown keeps every suite's cleanup
    inside the same ownership boundary. The post-deselection item check is equally
    important: an ambient, stale PostgreSQL URL must not make a genuinely SQLite-only
    selection connect to PostgreSQL.
    """
    if not _selected_run_needs_pg_schema_lease(request.session):
        yield None
        return
    raw_url = _pg_url()
    if not raw_url:
        yield None
        return
    lease = _acquire_pg_schema_lease(
        _normalized_pg_url(raw_url),
        report_wait=_pg_schema_lease_wait_reporter(request.config),
    )
    try:
        yield lease
    finally:
        _release_pg_schema_lease(lease)


@pytest.fixture(scope="session")
def pg_engine(_pg_schema_lease):
    url = _pg_url()
    if not url:
        if _require_pg():
            pytest.fail(
                "GHOSTREPLAY_REQUIRE_PG_TESTS=1 but GHOSTREPLAY_TEST_PG_URL is not set",
                pytrace=False,
            )
        pytest.skip("GHOSTREPLAY_TEST_PG_URL not set")
    url = _normalized_pg_url(url)
    pg = None
    try:
        # Ensure the migrated schema via Alembic (idempotent: a no-op when CI has
        # already run `alembic upgrade head`). The schema lease is already held, so
        # a second pytest process cannot race this setup. env.py resolves the URL
        # from DATABASE_URL, so point it at the test DB only for the upgrade.
        alembic_ini = pathlib.Path(__file__).resolve().parent / "alembic.ini"
        prior_database_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = url
        try:
            command.upgrade(Config(str(alembic_ini)), "head")
        finally:
            if prior_database_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prior_database_url

        # pool_pre_ping mirrors app/db.py. One engine backs the WHOLE gate run, so
        # a pooled connection can sit for minutes between checkouts and can be killed
        # out from under the pool (the capture suite SIGKILLs backends, the migration
        # suite terminates them). Without the ping, the next checkout of such a
        # connection surfaces as an opaque 500 in whatever test happens to draw it —
        # g-rating-serialize-flake, where the victim is never the culprit.
        pg = create_engine(url, pool_pre_ping=True)
        _LIVE_PG_ENGINE["engine"] = pg
        yield pg
    finally:
        _LIVE_PG_ENGINE["engine"] = None
        if pg is not None:
            pg.dispose()


@pytest.fixture(autouse=True)
def _pg_pool_leak_guard():
    """Fail the test that STRANDS a pooled connection, not the next one to need it.

    ``pg_engine``'s pool is capped at (pool_size + max_overflow) for the entire run,
    so a test that leaves a connection checked out — a request thread still blocked
    at teardown, a ``Session`` never closed — permanently shrinks the pool for every
    later test. The eventual symptom is a checkout timeout raised inside a request,
    answered by the app's generic 500 handler, in a test that did nothing wrong; that
    is precisely the order-flake shape this guard exists to attribute
    (g-rating-serialize-flake).

    Reads the engine the ``pg_engine`` fixture published rather than requesting the
    fixture, so the guard can be autouse over the WHOLE suite without ever building
    an engine: with no PostgreSQL URL there is nothing published and this is a no-op.
    A short poll absorbs a connection still in flight back to the pool; a real leak
    then fails HERE and the pool is replaced so the rest of the run is not poisoned.
    """
    yield
    engine = _LIVE_PG_ENGINE["engine"]
    if engine is None:
        return
    pool = engine.pool
    deadline = time.perf_counter() + _POOL_DRAIN_GRACE_SECONDS
    while pool.checkedout() and time.perf_counter() < deadline:
        time.sleep(0.05)
    stranded = pool.checkedout()
    if stranded:
        # Replace the pool so ONE leaking test does not cascade into every test after
        # it. Connections still checked out are closed when (if) they are returned.
        engine.dispose()
        pytest.fail(
            f"{stranded} PostgreSQL connection(s) still checked out at teardown; this "
            "test strands pool capacity for the rest of the run (close every Session / "
            "Connection it opens, and join every thread it starts)",
            pytrace=False,
        )


def _other_backends(engine) -> str:
    """Every OTHER backend on this database, as a diagnostic block.

    Read on a fresh connection with autocommit so it works even from a failed
    transaction. A correctly participating second pytest run appears only as a
    ``ghostreplay_pytest_schema_lease`` backend polling the advisory key and cannot
    reach TRUNCATE. Any other backend in ``active`` or ``idle in transaction`` while
    a fixture is truncating is a writer the suite does not own — a leaked daemon
    bound to ``app.db.SessionLocal`` (which points at THIS database whenever
    DATABASE_URL does, as it does in CI), or a stray subprocess.
    """
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            rows = conn.execute(text(
                "SELECT pid, application_name, state, wait_event_type, wait_event, "
                "       xact_start, left(query, 300) AS query "
                "FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "ORDER BY xact_start NULLS LAST"
            )).mappings().all()
    except Exception as exc:  # noqa: BLE001 - diagnostics must never mask the real error
        return f"  <could not read pg_stat_activity: {exc!r}>"
    return "\n".join(f"  {dict(r)}" for r in rows) or "  <no other backends>"


def _truncate_all(engine, table_names: str) -> None:
    """Reset every table for one test, and name the intruder when that is impossible.

    ``lock_timeout`` turns an indefinite block into a fast, attributable failure, and
    both that and a deadlock are re-raised WITH the concurrent-backend dump. Without
    it the suite reports an opaque ``DeadlockDetected`` inside a fixture and the
    culprit — some writer still touching the shared test database — is invisible
    (g-rating-serialize-flake).
    """
    try:
        with engine.begin() as conn:
            conn.execute(text(f"SET LOCAL lock_timeout = '{_TRUNCATE_LOCK_TIMEOUT}'"))
            conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))
    except Exception as exc:  # noqa: BLE001 - re-raised, enriched
        raise RuntimeError(
            f"per-test TRUNCATE of the shared PostgreSQL test database failed: {exc}\n"
            "Something outside this test is holding locks on it. Backends at the "
            f"moment of failure:\n{_other_backends(engine)}"
        ) from exc


def _reseed_singletons(engine) -> None:
    """Put back the configuration rows the migrations seed, at their defaults.

    ``opportunity_retention_policy`` is one row that migration ``20260919_04``
    inserts, and readers are entitled to assume it EXISTS: SRS target publication
    refuses to pin against a policy it cannot read, because a defaulted M is a
    horizon nobody chose. Truncating it leaves every PG test running against a
    database shape no migrated deployment can have.

    Re-seeded rather than preserved, because tests legitimately flip its switches
    and a preserved row would leak ``freeze_enabled`` into the next test.

    Delegated to the application helper so this gate restores exactly what a
    create_all deployment installs and a migration seeds — one definition, not a
    third copy of "what the migration puts there".
    """
    from app.opportunity_retention import ensure_retention_policy_row

    ensure_retention_policy_row(engine)


def _make_isolated_pg_session_factory(pg_engine):
    """Reset the shared schema before constructing one test's Session factory."""
    from app.models import Base

    # The epoch singleton is monotonic/non-truncatable, and the two invalidation
    # rows must exist while shared-table TRUNCATE triggers fire. Preserve both;
    # every other table (including exact-key version tombstones) is disposable
    # between tests. The shared TRUNCATE triggers advance invalidations to the
    # retained live epoch as part of this reset transaction.
    preserved = {"evidence_epoch", "shared_evidence_scope_invalidations"}
    table_names = ", ".join(
        table.name
        for table in reversed(Base.metadata.sorted_tables)
        if table.name not in preserved
    )
    _truncate_all(pg_engine, table_names)
    _reseed_singletons(pg_engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=pg_engine)


@pytest.fixture
def pg_session_factory(pg_engine):
    """Session factory backed by a clean migrated schema for every test."""
    return _make_isolated_pg_session_factory(pg_engine)


@pytest.fixture
def pg_client(pg_engine, pg_session_factory):
    """TestClient backed by the isolated PostgreSQL Session factory.

    Overrides get_db AFTER the autouse SQLite ``_db_override`` so Postgres wins.
    Each request gets its own session, so concurrent requests can contend for
    real row locks.
    """
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.main import app

    def _override_pg_db():
        db = pg_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_pg_db
    with patch("app.main.engine", pg_engine), patch(
        "app.main.get_scheduler"
    ), patch("app.main.get_evidence_scheduler"), patch(
        "app.main.get_baseline_scheduler"
    ), patch("app.main.start_prewarm"):
        with TestClient(app) as pg_test_client:
            yield pg_test_client
    app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# Disposable-database fixture for migration tests.
#
# Migration tests need to upgrade a database from base, which the shared
# session-scoped ``pg_engine`` (already at head) cannot provide. ``pg_migration_db``
# creates a throwaway database, yields its URL, and drops it on teardown under a
# strict safety contract so a misconfigured maintenance URL can never touch the
# shared test database or anything else:
#
#   * maintenance authority comes ONLY from GHOSTREPLAY_TEST_PG_MAINT_URL;
#   * every created/dropped name must match ghostreplay_mig_test_<token> and must
#     not equal the shared test database name;
#   * CREATE/DROP run on an autocommit maintenance connection, and teardown first
#     terminates lingering connections to the disposable database;
#   * required mode fails on a missing maintenance URL instead of skipping.
# ---------------------------------------------------------------------------

_DISPOSABLE_DB_RE = re.compile(r"^ghostreplay_mig_test_[0-9a-f]+$")


def _shared_test_db_name() -> str | None:
    """Database name of the shared test URL (guard: never drop this)."""
    raw = _pg_url()
    if not raw:
        return None
    try:
        return make_url(_normalized_pg_url(raw)).database
    except Exception:
        return None


def _assert_disposable(name: str) -> None:
    """Refuse any name that is not a disposable ghostreplay_mig_test_* database.

    Called before BOTH create and drop so a corrupted name can never cause a
    CREATE/DROP against a real database.
    """
    if not _DISPOSABLE_DB_RE.match(name):
        raise RuntimeError(f"refusing to CREATE/DROP non-disposable database name: {name!r}")
    shared = _shared_test_db_name()
    if shared is not None and name == shared:
        raise RuntimeError(f"refusing to CREATE/DROP the shared test database: {name!r}")


def _require_maint_url_or_gate() -> str:
    """Return the normalized maintenance URL, or skip/fail per gate policy.

    Extracted so the required-mode failure path is unit-testable without driving
    a full fixture setup.
    """
    maint_url = _pg_maint_url()
    if not maint_url:
        if _require_pg():
            pytest.fail(
                "GHOSTREPLAY_REQUIRE_PG_TESTS=1 but GHOSTREPLAY_TEST_PG_MAINT_URL is not set",
                pytrace=False,
            )
        pytest.skip("GHOSTREPLAY_TEST_PG_MAINT_URL not set; disposable-DB migration test skipped")
    return _normalized_pg_url(maint_url)


@pytest.fixture
def pg_migration_db():
    maint_url = _require_maint_url_or_gate()
    db_name = f"ghostreplay_mig_test_{uuid.uuid4().hex}"
    _assert_disposable(db_name)  # validate the freshly minted name before touching the server

    # Autocommit: CREATE DATABASE / DROP DATABASE cannot run inside a transaction.
    maint_engine = create_engine(maint_url, isolation_level="AUTOCOMMIT")
    # render_as_string(hide_password=False), NOT str(): str() masks the password
    # as *** and the disposable URL would fail to connect wherever a password is set.
    disposable_url = make_url(maint_url).set(database=db_name).render_as_string(hide_password=False)
    try:
        with maint_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        yield disposable_url
    finally:
        _assert_disposable(db_name)  # re-validate before the drop, defensively
        with maint_engine.connect() as conn:
            # Terminate lingering sessions on the disposable DB so DROP succeeds.
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :d AND pid <> pg_backend_pid()"
                ).bindparams(d=db_name)
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        maint_engine.dispose()
