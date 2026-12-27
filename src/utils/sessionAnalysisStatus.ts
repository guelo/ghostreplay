import type { SessionAnalysis } from "./api";

const hasUnresolvedExpectedEvaluation = (data: SessionAnalysis): boolean => {
  const expected = data.expected_total_moves;
  if (expected == null || expected <= 0 || data.moves.length < expected) {
    return false;
  }
  return data.moves
    .slice(0, expected)
    .some((move) => move.eval_cp == null && move.eval_mate == null);
};

/**
 * Whether a saved-game review should keep polling this payload.
 *
 * `is_complete` is the persisted move-row count contract. A final_full upload can
 * contain every expected row while one tail engine evaluation is still settling;
 * the guarded accuracy calculation correctly returns null until the sparse repair
 * replaces that row. Keep the bounded poll alive for that second phase.
 */
export const isSessionAnalysisProcessing = (data: SessionAnalysis): boolean =>
  !data.is_complete ||
  (data.summary.accuracy == null && hasUnresolvedExpectedEvaluation(data));
