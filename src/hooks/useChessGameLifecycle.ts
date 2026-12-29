import { useCallback, useEffect, useRef } from "react";
import type { Dispatch, SetStateAction } from "react";
import { Chess } from "chess.js";
import type {
  DrillFocus,
  DrillReplyPick,
  DrillRouteMode,
  DrillSessionContract,
  DrillStrictness,
  TargetBlunderSrs,
  TerminalAction,
} from "../utils/api";
import {
  abandonDrill,
  getDrillProgress,
  endGame,
  fetchCurrentRating,
  naturalEndDrill,
  newClientRequestId,
  REPLY_TREE_VERSION,
  startDrill,
  startGame,
  uploadSessionMoves,
} from "../utils/api";
import type {
  BlunderAlert,
  MoveRecord,
  ReviewFailInfo,
} from "../components/chess-game/domain/movePresentation";
import type { GameResult } from "../components/chess-game/domain/status";
import { playEndGameAudio } from "../components/chess-game/endGameAudio";
import { sampleEloBin } from "../components/chess-game/elo";
import type { BoardOrientation, ResolvedReview } from "../components/chess-game/types";
import { useGameStore } from "../stores/useGameStore";
import {
  abortOpeningDeltaPolls,
  pollFreshOpeningDelta,
} from "../utils/openingDeltaPoll";
import type { GameAnalysisCoordinator } from "../services/GameAnalysisCoordinator";
import {
  buildSessionMoveUploads,
  fillUnresolvedTerminal,
} from "../components/chess-game/domain/sessionUpload";
import { STARTING_FEN } from "../components/chess-game/config";
import { validateDrillLine } from "../openings/drillSelection";
import { settleDrillClear } from "../services/drillClear";
import {
  publishFinishedDrill,
  stageDrillDeparture,
  type DrillDeparture,
  type StagedDrill,
} from "../services/drillReview";
import { useDrillReviewStore } from "../stores/drillReviewStore";
import {
  acceptedPlyAfterTakeback,
  isDrillGradePending,
} from "../components/chess-game/domain/drillProgress";
import type { RatingScores } from "../utils/api";

// Upper bound on the final pre-terminal move upload (g-xanz). Keeps a hung or
// lock-bound /moves from blocking game/drill end; the opening-score delta is
// supplementary, so on timeout we proceed and let it degrade.
const FINAL_UPLOAD_TIMEOUT_MS = 4000;

// Slice of FINAL_UPLOAD_TIMEOUT_MS (not additive to it) spent waiting for every
// unresolved move analysis before the final upload (g-2nrn,
// g-history-accuracy). Checkmate/draw endings exclude only the final ply because
// fillUnresolvedTerminal can supply that exact terminal value; non-terminal
// resignation and accuracy-fail paths cannot synthesize any row. One missing
// evaluation anywhere in the played grid can null whole-game accuracy.
//
// Sized from measurement, not intuition. Depth-17 settle time is bimodal: a
// tail ply inside a forced mating sequence settles in ~3ms (tiny tree),
// while a quiet one (resign/draw endings) takes ~1.7s median and ~3.0s p90 on
// mid-tier desktop hardware. Covering the quiet arm would need most of the 4s
// budget, and the final upload ALREADY times out at ~18.5% of terminal actions
// — taking that time would convert "null accuracy" into "tail never persisted",
// which is strictly worse. So this buys the forced-mate arm plus analyses that
// are nearly done (the wait only needs the RESIDUAL settle time, since the
// analysis has been running since its move was played), and leaves
// the upload budget essentially intact.
const TAIL_SETTLE_BUDGET_MS = 300;

const hasUsableMoveEvaluation = (
  analysis:
    | { playedEval: number | null; playedEvalMate: number | null }
    | undefined,
): boolean =>
  analysis !== undefined &&
  (analysis.playedEval !== null || analysis.playedEvalMate !== null);

type ReanalysisInput = {
  fenBefore: string;
  moveUci: string;
  moverColor: "white" | "black";
  legalMoveCount: number;
};

/**
 * Recover the immutable inputs needed to retry one recorded move. Fail closed
 * unless chess.js can replay the UCI move from the recorded pre-move FEN and
 * reproduce both its SAN and post-move FEN.
 */
const reanalysisInputForMove = (
  history: MoveRecord[],
  moveIndex: number,
): ReanalysisInput | null => {
  const move = history[moveIndex];
  if (!move || move.uci.length < 4) return null;

  const fenBefore =
    moveIndex === 0
      ? STARTING_FEN
      : history[moveIndex - 1]?.fen;
  if (!fenBefore) return null;

  try {
    const replay = new Chess(fenBefore);
    const legalMoveCount = replay.moves().length;
    const applied = replay.move({
      from: move.uci.slice(0, 2),
      to: move.uci.slice(2, 4),
      promotion: move.uci.slice(4) || undefined,
    });
    if (
      !applied ||
      applied.san !== move.san ||
      replay.fen() !== move.fen
    ) {
      return null;
    }
    return {
      fenBefore,
      moveUci: move.uci,
      moverColor: moveIndex % 2 === 0 ? "white" : "black",
      legalMoveCount,
    };
  } catch {
    return null;
  }
};

const applyRatingScores = (scores: RatingScores | null | undefined) => {
  if (!scores) return;
  const s = useGameStore.getState();
  s.setRatingScores(scores);
  s.setPlayerRating(scores.elo.rating);
  s.setIsProvisional(scores.elo.is_provisional);
};

type UseChessGameLifecycleArgs = {
  chess: Chess;
  coordinator: GameAnalysisCoordinator;
  clearMoveHighlights: () => void;
  resetOpponentPresentation: () => void;
  resetEngine: () => void;
  onViewAnalysis?: (sessionId: string | null) => void;
  setEngineMessage: Dispatch<SetStateAction<string | null>>;
  setIsStartingGame: Dispatch<SetStateAction<boolean>>;
  setStartError: Dispatch<SetStateAction<string | null>>;
  setShowStartOverlay: Dispatch<SetStateAction<boolean>>;
  // Non-committed difficulty seed for the start panel (g-fxrm): post-game New
  // Game samples into this, not the committed store engineElo.
  setSeedEngineElo: Dispatch<SetStateAction<number>>;
  setBlunderAlert: Dispatch<SetStateAction<BlunderAlert | null>>;
  setShowFlash: Dispatch<SetStateAction<boolean>>;
  setBlunderReviewId: Dispatch<SetStateAction<number | null>>;
  setBlunderReviewSrs: Dispatch<SetStateAction<TargetBlunderSrs | null>>;
  setBlunderTargetFen: Dispatch<SetStateAction<string | null>>;
  setShowPassToast: Dispatch<SetStateAction<boolean>>;
  setShowRehookToast: Dispatch<SetStateAction<boolean>>;
  setReviewFailModal: Dispatch<SetStateAction<ReviewFailInfo | null>>;
  setShowPostGamePrompt: Dispatch<SetStateAction<boolean>>;
  setIsRevertPending: Dispatch<SetStateAction<boolean>>;
  setRevertError: Dispatch<SetStateAction<string | null>>;
  showRevertWarning: boolean;
  setShowRevertWarning: Dispatch<SetStateAction<boolean>>;
  setShowResignWarning: Dispatch<SetStateAction<boolean>>;
  setResolvedReview: Dispatch<SetStateAction<ResolvedReview | null>>;
  setPendingPromotion: Dispatch<SetStateAction<{ from: string; to: string } | null>>;
  clearBlunderBoardOverride?: () => void;
  /**
   * Clear the route-local reviewed-drill-return presentation (g-65ve). Called
   * on successful new-game/new-drill starts and on reset so the retained
   * "Again" banner never lingers once a fresh session is live.
   */
  clearReviewedDrillReturn?: () => void;
  /**
   * Fired once per session at the single genuine-end choke point (g-8079),
   * under the exact same gate as end-game audio — so it is suppressed for
   * practice-continuation ends, drill-abandon, and "practice ended". Drives the
   * dramatic win/loss/draw fanfare over the board.
   */
  onGameFinished?: (result: GameResult) => void;
  /** What the page would forget about a drill once it is left. Read before leaving. */
  describeDrillDeparture?: () => DrillDeparture;
};

export const useChessGameLifecycle = ({
  chess,
  coordinator,
  clearMoveHighlights,
  resetOpponentPresentation,
  resetEngine,
  onViewAnalysis,
  setEngineMessage,
  setIsStartingGame,
  setStartError,
  setShowStartOverlay,
  setSeedEngineElo,
  setBlunderAlert,
  setShowFlash,
  setBlunderReviewId,
  setBlunderReviewSrs,
  setBlunderTargetFen,
  setShowPassToast,
  setShowRehookToast,
  setReviewFailModal,
  setShowPostGamePrompt,
  setIsRevertPending,
  setRevertError,
  showRevertWarning,
  setShowRevertWarning,
  setShowResignWarning,
  setResolvedReview,
  setPendingPromotion,
  clearBlunderBoardOverride,
  clearReviewedDrillReturn,
  onGameFinished,
  describeDrillDeparture,
}: UseChessGameLifecycleArgs) => {
  const revertExecutionIdRef = useRef(0);
  // Per-session dedupe for the end-game announcement (audio + fanfare). Set to
  // the finalizing session id the first time it announces, so a duplicate
  // same-session finalization stays silent.
  const announcedEndGameSessionIdRef = useRef<string | null>(null);
  const isCurrentRevertExecution = useCallback(
    (executionId: number) => revertExecutionIdRef.current === executionId,
    [],
  );

  const getRewindHistoryLength = useCallback(
    (storeMoveHistory: MoveRecord[]) => {
      const store = useGameStore.getState();
      const isPlayerTurn =
        chess.turn() === (store.playerColor === "white" ? "w" : "b");
      const undoCount = isPlayerTurn && storeMoveHistory.length >= 2 ? 2 : 1;
      return Math.max(0, storeMoveHistory.length - undoCount);
    },
    [chess],
  );

  const finishLocalGame = useCallback(
    (
      result: GameResult,
      options?: {
        showPostGamePrompt?: boolean;
        preserveResolvedReviewMoveIndex?: number;
        playEndGameAudio?: boolean;
        finalizingSessionId?: string | null;
      },
    ) => {
      const store = useGameStore.getState();
      const finalizingSessionId =
        options?.finalizingSessionId ?? store.sessionId;
      if (
        finalizingSessionId &&
        store.sessionId !== finalizingSessionId
      ) {
        return;
      }

      store.setIsGameActive(false);
      store.setGameResult(result);
      if (
        (options?.playEndGameAudio ?? true) &&
        finalizingSessionId &&
        announcedEndGameSessionIdRef.current !== finalizingSessionId
      ) {
        announcedEndGameSessionIdRef.current = finalizingSessionId;
        playEndGameAudio(result);
        // Fire the fanfare from the same gate/choke point as audio: genuine ends
        // only, once per session (g-8079).
        onGameFinished?.(result);
      }
      setBlunderReviewId(null);
      setBlunderReviewSrs(null);
      setBlunderTargetFen(null);
      setResolvedReview((prev) =>
        prev?.moveIndex === options?.preserveResolvedReviewMoveIndex
          ? prev
          : null,
      );
      setPendingPromotion(null);
      setShowPostGamePrompt(options?.showPostGamePrompt ?? true);
    },
    [
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
      setPendingPromotion,
      setShowPostGamePrompt,
      onGameFinished,
    ],
  );

  useEffect(() => {
    fetchCurrentRating()
      .then((data) => {
        const s = useGameStore.getState();
        applyRatingScores(
          data.scores ?? {
            elo: {
              rating: data.current_rating,
              is_provisional: data.is_provisional,
            },
            chesscom: null,
            lichess: null,
          },
        );
        // Only resample engine ELO when truly idle (no active game AND no drill
        // context loaded). A reviewed-drill return mounts inactive but with the
        // abandoned drill still in the store; skip resampling so the post-drill
        // UI shows the Elo you just played. Again/gear resample on action.
        if (!s.isGameActive && s.drillState === null) {
          // Seed the panel difficulty only (g-fxrm) — an idle mount must not
          // mutate the committed store engineElo; it commits on Start. seedEngineElo
          // resyncs into the open panel so the first start uses this sample.
          setSeedEngineElo(sampleEloBin(data.current_rating));
        }
      })
      .catch(() => {});
  }, [setSeedEngineElo]);

  // Durably upload the FULL move history before a terminal recompute. The
  // end-of-session opening-score delta diffs the played chain from session_moves
  // and recomputes after-scores from graph evidence, so both depend on this
  // game's moves being persisted first. The incremental uploader is fire-and-
  // forget and resolved-analysis-only, so it can race the recompute and yield a
  // short/stale chain. This awaits a complete upload (every move carries its
  // fen_after even when analysis is unresolved; the /moves endpoint upserts), so
  // the delta is correct.
  //
  // BOUNDED + non-fatal: the delta is supplementary, so the upload must never
  // hold the primary terminal action (rating/result/drill-state) hostage. A
  // hung or lock-bound /moves is cut off by an AbortSignal timeout; on
  // abort/reject we log and proceed, leaving the delta to degrade.
  const uploadFullMoveHistoryBeforeEnd = useCallback(
    async (
      sessionId: string,
      terminalAction: TerminalAction,
    ): Promise<number | null | undefined> => {
      // `undefined` is an ownership-cancellation sentinel, not an unknown line
      // revision: callers must skip their terminal request because this async
      // invocation no longer owns the session. `null` means the current session
      // has unknown line state and must still terminalize fail-closed.
      // Stop the ordinary incremental uploader FIRST so this is the sole
      // FULL/finality upload this client emits for the session (g-y90g). Folding
      // the stop in here — rather than at each terminal call site — makes that
      // ownership structural: no terminal path (game end, drill natural-end,
      // resign, accuracy-fail) can forget it. Later g-residual-eval-gaps
      // requests are sparse real-evaluation repairs, never another full snapshot.
      // stopSessionUploads only touches
      // the coordinator's upload bookkeeping (disables the timer, clears dirty,
      // aborts the in-flight fetch); the full-history upload below reads
      // moveHistory + analysisMap directly, so it is unaffected. All callers are
      // terminal, so the permanent disable until the next startSession is correct.
      // VALIDATE before stopping anything (g-2nrn). An already-stale invocation
      // that merely captured its session id would otherwise disable a NEWLY
      // started session's uploads before ever reaching the post-wait revalidation.
      // Both the store and the coordinator must agree we are still finalizing
      // the requested session.
      const epochBefore = coordinator.getEpoch();
      if (
        useGameStore.getState().sessionId !== sessionId ||
        epochBefore.sessionId !== sessionId
      ) {
        return undefined;
      }
      const deadlineStartedAt = performance.now();
      const preUploadDeadlineAt =
        deadlineStartedAt + TAIL_SETTLE_BUDGET_MS;

      // A takeback response that has not been cleanly acknowledged leaves the
      // branch generation unknown. Never wait for it and never publish a final
      // upload from that branch; the terminal endpoint receives null and
      // atomically discards move evidence while still completing the action.
      const lineRevision = coordinator.getLineRevision(sessionId);

      coordinator.stopSessionUploads();
      if (lineRevision === null) return null;

      // Freeze the history BEFORE the wait so the payload can never mix this
      // session's plies with a later session's. Stopping uploads does not stop
      // analysis RESOLUTION — resolveAnalysis writes to analysisMap before the
      // uploadsEnabled gate — so a tail ply that settles during the wait still
      // reaches the payload below, while g-y90g's "final upload is the last
      // /moves" invariant is preserved.
      const frozenHistory = useGameStore.getState().moveHistory;

      // Recover every row that lacks a real score, not just the penultimate
      // one. Production showed that a serial worker can preserve later results
      // after an earlier request fails, leaving a complete row grid with a
      // multi-row hole just before the terminal move. Reuse a live request when
      // one exists; otherwise reconstruct immutable analysis inputs from the
      // recorded FEN chain and reschedule it.
      const canSynthesizeFinalEvaluation =
        terminalAction === "game_end" ||
        terminalAction === "drill_natural_end";
      const initialAnalysisMap =
        coordinator.store.getState().analysisMap;
      const reanalysisInputs = new Map<number, ReanalysisInput>();
      const unresolvedEvalIndices: number[] = [];
      const lastIndex = frozenHistory.length - 1;
      for (let moveIndex = 0; moveIndex < frozenHistory.length; moveIndex += 1) {
        if (canSynthesizeFinalEvaluation && moveIndex === lastIndex) continue;
        if (hasUsableMoveEvaluation(initialAnalysisMap.get(moveIndex))) continue;

        const input = reanalysisInputForMove(frozenHistory, moveIndex);
        if (!input) continue;
        reanalysisInputs.set(moveIndex, input);
        if (
          coordinator.ensurePendingAnalysis(
            sessionId,
            epochBefore.generation,
            moveIndex,
            input.fenBefore,
            input.moveUci,
            input.moverColor,
            input.legalMoveCount,
          )
        ) {
          unresolvedEvalIndices.push(moveIndex);
        }
      }

      if (unresolvedEvalIndices.length > 0) {
        const tailBudgetMs = Math.max(
          0,
          Math.floor(preUploadDeadlineAt - performance.now()),
        );
        await coordinator.settleWithin(
          unresolvedEvalIndices,
          tailBudgetMs,
        );
      }

      // REVALIDATE after the await. If startSession() ran during the wait it
      // bumped the generation, replaced uploadState and cleared analysisMap —
      // uploading now would persist the NEW session's data under the OLD
      // session id.
      const epochAfter = coordinator.getEpoch();
      if (
        useGameStore.getState().sessionId !== sessionId ||
        epochAfter.generation !== epochBefore.generation
      ) {
        return undefined;
      }

      const finalClientRequestId = newClientRequestId();
      const armedRepairIndices = new Set<number>();
      try {
        // If any real analysis missed the shared bounded wait, retain an
        // independently guarded sparse repair for that row. Arm BEFORE
        // snapshotting analysisMap so there is no gap where a resolution can
        // miss both final_full and its repair. A request that failed during the
        // wait is rescheduled once here before arming.
        for (const moveIndex of unresolvedEvalIndices) {
          const input = reanalysisInputs.get(moveIndex);
          if (!input) continue;
          try {
            if (
              coordinator.ensurePendingAnalysis(
                sessionId,
                epochBefore.generation,
                moveIndex,
                input.fenBefore,
                input.moveUci,
                input.moverColor,
                input.legalMoveCount,
              ) &&
              coordinator.armLateEvaluationRepair(
                sessionId,
                epochBefore.generation,
                moveIndex,
                frozenHistory,
                finalClientRequestId,
              )
            ) {
              armedRepairIndices.add(moveIndex);
            }
          } catch (err) {
            console.error(
              "[SessionMoves] Could not arm late evaluation repair:",
              err,
            );
          }
        }

        const analysisMap = new Map(
          coordinator.store.getState().analysisMap,
        );
        // A resolution that won the race into the final snapshot is already
        // carried by final_full, so disarm only that row's sparse repair.
        for (const moveIndex of [...armedRepairIndices]) {
          if (!hasUsableMoveEvaluation(analysisMap.get(moveIndex))) continue;
          coordinator.cancelLateEvaluationRepair(
            sessionId,
            epochBefore.generation,
            moveIndex,
          );
          armedRepairIndices.delete(moveIndex);
        }

        const uploads = fillUnresolvedTerminal(
          buildSessionMoveUploads(
            frozenHistory,
            analysisMap,
            STARTING_FEN,
          ),
          STARTING_FEN,
        );
        if (uploads.length > 0) {
          // The final, complete upload carries recomputeOpportunity: true so the
          // backend computes blunder opportunity exactly once at finalize (the
          // mid-game incremental uploads skipped it). Any already-dispatched
          // in-flight incremental that races to the server is harmless: the
          // evidence enqueue coalesces by session_id and only this true-flagged
          // entry drives the single recompute.
          // ONE ABSOLUTE DEADLINE, not additive: the upload inherits whatever
          // is left of FINAL_UPLOAD_TIMEOUT_MS after the tail wait, so the
          // terminal-action bound stays 4s rather than drifting to 4.3s.
          // Subtract ACTUAL elapsed, not the nominal budget — a tail that
          // settles in 5ms hands the upload back its remaining ~3995ms.
          // FLOOR, and floor rather than round: AbortSignal.timeout() rejects a
          // fractional delay (performance.now() is sub-millisecond), and
          // rounding up could push past the absolute deadline.
          const remainingBudgetMs = Math.max(
            0,
            Math.floor(
              FINAL_UPLOAD_TIMEOUT_MS - (performance.now() - deadlineStartedAt),
            ),
          );
          // final_full: uploadSessionMoves constructs the timeout from deadlineMs
          // (so the recorded deadline_ms and the live signal cannot drift) and
          // stamps upload_kind + terminal_action so this end-of-session upload is
          // isolable in telemetry and joinable to its durable receipt (g-upload-observe).
          await uploadSessionMoves(sessionId, uploads, {
            uploadKind: "final_full",
            terminalAction,
            deadlineMs: remainingBudgetMs,
            clientRequestId: finalClientRequestId,
            recomputeOpportunity: true,
            lineRevision,
          });
        }
      } catch (err) {
        console.error(
          "[SessionMoves] Final move-history upload failed/timed out:",
          err,
        );
      } finally {
        if (armedRepairIndices.size > 0) {
          // Synchronous release only: the terminal action never awaits the late
          // repairs or inherits their retries.
          try {
            coordinator.releaseLateEvaluationRepair(
              sessionId,
              epochBefore.generation,
            );
          } catch (err) {
            console.error(
              "[SessionMoves] Could not release late evaluation repair:",
              err,
            );
          }
        }
      }
      return lineRevision;
    },
    [coordinator],
  );

  const handleGameEnd = useCallback(async () => {
    const store = useGameStore.getState();
    if (!store.sessionId || !store.isGameActive) return;
    const finalizingSessionId = store.sessionId;

    let result: GameResult | null = null;

    if (chess.isCheckmate()) {
      const loser = chess.turn() === "w" ? "white" : "black";
      const playerWon = store.playerColor !== loser;
      result = playerWon
        ? { type: "checkmate_win", message: "Checkmate! You won!", reason: "checkmate" }
        : { type: "checkmate_loss", message: "Checkmate! You lost.", reason: "checkmate" };
    } else if (chess.isStalemate()) {
      result = { type: "draw", message: "Stalemate! The game is a draw.", reason: "stalemate" };
    } else if (chess.isThreefoldRepetition()) {
      result = { type: "draw", message: "Draw by threefold repetition.", reason: "threefold" };
    } else if (chess.isInsufficientMaterial()) {
      result = { type: "draw", message: "Draw by insufficient material.", reason: "insufficient" };
    } else if (chess.isDrawByFiftyMoves()) {
      // Checked BEFORE the generic isDraw() (which also returns true here) so
      // the fanfare names the fifty-move rule instead of a bare "Draw" (g-8079).
      result = { type: "draw", message: "Draw by the fifty-move rule.", reason: "fifty_move" };
    } else if (chess.isDraw()) {
      result = { type: "draw", message: "The game is a draw.", reason: "draw" };
    }

    if (result) {
      if (store.isPracticeContinuation) {
        finishLocalGame(result, {
          preserveResolvedReviewMoveIndex: store.moveHistory.length - 1,
          playEndGameAudio: false,
          finalizingSessionId,
        });
        return;
      }

      if (
        store.drillOpeningKey &&
        (store.drillState === "active" || store.drillState === "root_reached") &&
        (result.type === "checkmate_win" ||
          result.type === "checkmate_loss" ||
          result.type === "draw")
      ) {
        try {
          // Persist the full drill move history before the backend recomputes,
          // so the opening-score delta reflects this drill (g-xanz). This also
          // stops the incremental uploader (folded into the helper, g-y90g),
          // discarding the unresolved tail and flagging the opportunity recompute.
          const [lineRevision] = await Promise.all([
            uploadFullMoveHistoryBeforeEnd(store.sessionId, "drill_natural_end"),
            settleDrillClear(store.sessionId),
          ]);
          if (lineRevision === undefined) return;
          const contract = await naturalEndDrill(
            store.sessionId,
            result.type,
            chess.pgn(),
            lineRevision,
            store.drillAcceptedPly,
          );
          if (useGameStore.getState().sessionId !== finalizingSessionId) {
            return;
          }
          const s = useGameStore.getState();
          s.setDrillState(contract.drill_state);
          s.setDrillTerminalReason(contract.terminal_reason ?? null);
          s.setTerminalOpeningDelta(
            finalizingSessionId,
            contract.opening_score_changes ?? null,
          );
          // The immediate delta is the warm/possibly-stale cache; reconcile to the
          // provably-fresh value once the background recompute lands (g-fix-end-latency).
          void pollFreshOpeningDelta(
            finalizingSessionId,
            "drill_natural_end",
          );
          s.setIsRated(false);
          // Natural-ended drills remain hidden and unrated.
          // (The upload tail was already discarded by stopSessionUploads, folded
          // into uploadFullMoveHistoryBeforeEnd above — g-y90g.)
          finishLocalGame(result, {
            preserveResolvedReviewMoveIndex: store.moveHistory.length - 1,
            playEndGameAudio: true,
            finalizingSessionId,
          });
        } catch (error) {
          const message =
            error instanceof Error ? error.message : "Failed to end drill.";
          setEngineMessage(message);
        }
        return;
      }

      try {
        // Await a complete move upload so the opening-score delta sees the full
        // played chain and fresh after-scores (replaces the prior fire-and-forget
        // resolved-only flush, which could race the recompute).
        const lineRevision = await uploadFullMoveHistoryBeforeEnd(
          store.sessionId,
          "game_end",
        );
        if (lineRevision === undefined) return;

        const endResponse = await endGame(
          store.sessionId,
          result.type,
          chess.pgn(),
          store.isRated,
          lineRevision,
        );
        if (useGameStore.getState().sessionId !== finalizingSessionId) {
          return;
        }
        if (endResponse.rating) {
          const s = useGameStore.getState();
          s.setRatingChange(endResponse.rating);
          s.setScoreChanges(endResponse.score_changes ?? null);
          applyRatingScores(endResponse.scores_after ?? endResponse.scores);
        }
        // Opening deltas are independent of rating gating (unrated/practice games
        // still earn them), so set them outside the rating block.
        useGameStore
          .getState()
          .setTerminalOpeningDelta(
            finalizingSessionId,
            endResponse.opening_score_changes ?? null,
          );
        // Reconcile the warm delta to the provably-fresh value once the background
        // recompute lands (g-fix-end-latency).
        void pollFreshOpeningDelta(finalizingSessionId, "game_end");
        finishLocalGame(result, {
          preserveResolvedReviewMoveIndex: store.moveHistory.length - 1,
          finalizingSessionId,
        });
      } catch (error) {
        const message =
          error instanceof Error ? error.message : "Failed to end game.";
        setEngineMessage(message);
      }
    }
  }, [
    chess,
    finishLocalGame,
    uploadFullMoveHistoryBeforeEnd,
    setEngineMessage,
  ]);

  /**
   * Abandon a drill without losing what it achieved. Returns false when this
   * invocation no longer owns the session and the caller must stop.
   *
   * Leaving is the normal way to finish a cleared drill, so a drill that reached its
   * target uploads its complete line first. A stopped drill already did that when it
   * failed, and one that never reached its target has no run to save.
   *
   * A Reset during that wait takes the session away from this client but does not end
   * it on the server, and nothing else would, so the drill is still abandoned there.
   */
  const leaveDrill = useCallback(
    async (sessionId: string): Promise<DrillSessionContract | null> => {
      const store = useGameStore.getState();
      // Reset clears both, so read them before waiting.
      const departingRevision = coordinator.getLineRevision(sessionId);
      const departingAcceptedPly = store.drillAcceptedPly;
      store.setIsLeavingDrill(true);
      try {
        const [lineRevision] = await Promise.all([
          store.drillState === "root_reached"
            ? uploadFullMoveHistoryBeforeEnd(sessionId, "drill_leave")
            : departingRevision,
          settleDrillClear(sessionId),
        ]);
        if (useGameStore.getState().sessionId !== sessionId) {
          // Not awaited: the screen has moved on, so the caller has nothing to wait
          // for and a failure has nowhere to be shown.
          abandonDrill(sessionId, departingRevision, departingAcceptedPly).catch(
            (error: unknown) =>
              console.error("[Drill] Could not end the drill after a reset:", error),
          );
          return null;
        }
        if (lineRevision === undefined) return null;
        const contract = await abandonDrill(
          sessionId,
          lineRevision,
          useGameStore.getState().drillAcceptedPly,
        );
        return useGameStore.getState().sessionId === sessionId ? contract : null;
      } catch (error) {
        // The drill is still live, and the final upload stopped its uploads. Without
        // them later moves are not saved and a takeback is refused.
        const current = useGameStore.getState();
        if (
          current.sessionId === sessionId &&
          current.isGameActive &&
          current.drillState === "root_reached"
        ) {
          coordinator.resumeSessionUploads(sessionId);
        }
        throw error;
      } finally {
        const current = useGameStore.getState();
        if (current.sessionId === sessionId) current.setIsLeavingDrill(false);
      }
    },
    [coordinator, uploadFullMoveHistoryBeforeEnd],
  );

  const rewindBoardLocally = useCallback((
    storeMoveHistory: MoveRecord[],
    coordinatorAlreadyPruned = false,
  ) => {
    const store = useGameStore.getState();
    const newHistoryLength = getRewindHistoryLength(storeMoveHistory);
    const undoCount = storeMoveHistory.length - newHistoryLength;

    for (let i = 0; i < undoCount; i++) {
      chess.undo();
    }

    const newHistory = storeMoveHistory.slice(0, newHistoryLength);
    store.setMoveHistory(newHistory);
    store.setDrillAcceptedPly(
      acceptedPlyAfterTakeback(
        store.drillRootReachedPly,
        store.drillAcceptedPly,
        newHistory.length,
        store.playerColor,
      ),
    );
    store.setLiveFen(chess.fen());
    store.setViewIndex(null);
    resetOpponentPresentation();
    setBlunderReviewId(null);
    setBlunderReviewSrs(null);
    setBlunderTargetFen(null);
    setResolvedReview(null);
    setBlunderAlert(null);
    setPendingPromotion(null);
    // Synchronously prune coordinator-owned resolution/lineage state for the
    // reverted indices (M1), in the same turn as the UI reset. This drives the
    // DecisionOwner's partial reset (frontier/context/SRS prune) via emitReset.
    if (!coordinatorAlreadyPruned) {
      coordinator.pruneFromMoveIndex(newHistory.length);
    }
  }, [
    chess,
    coordinator,
    getRewindHistoryLength,
    resetOpponentPresentation,
    setBlunderAlert,
    setBlunderReviewId,
    setBlunderReviewSrs,
    setBlunderTargetFen,
    setResolvedReview,
    setPendingPromotion,
  ]);

  const executeRevert = useCallback(async () => {
    const store = useGameStore.getState();
    if (!store.isGameActive || store.moveHistory.length === 0 || chess.isGameOver()) return;
    // The line is being uploaded for the last time; it may not change underneath.
    if (store.isLeavingDrill) return;

    const snapshotMoveHistory = [...store.moveHistory];
    const afterPly = getRewindHistoryLength(snapshotMoveHistory);
    const synchronizeActiveUnratedLine =
      !store.isRated && !store.isPracticeContinuation;
    const coordinatorPruned = synchronizeActiveUnratedLine
      ? coordinator.transitionMoveLine(afterPly)
      : false;
    if (synchronizeActiveUnratedLine && !coordinatorPruned) {
      // canTransitionMoveLine disables the ordinary refusal cases in the UI.
      // This is only a race backstop between the subscribed render and click:
      // preserve every local/SRS state change and leave the board untouched.
      return;
    }

    const executionId = revertExecutionIdRef.current + 1;
    revertExecutionIdRef.current = executionId;
    setShowResignWarning(false);
    setRevertError(null);
    setIsRevertPending(true);
    clearBlunderBoardOverride?.();

    // Cancel pending SRS reviews for the reverted indices BEFORE the awaited
    // upload/endGame, so an analysis resolving during that async window cannot
    // POST a review the revert is cancelling (durable resolved slots survive).
    coordinator.decisionOwner.cancelPendingSrsReviews(
      afterPly,
    );
    setResolvedReview(null);

    try {
      if (!store.isPracticeContinuation && store.isRated) {
        const snapshotPgn = chess.pgn();
        const lineRevision = coordinator.getLineRevision(store.sessionId!);
        const snapshotUploads = buildSessionMoveUploads(
          snapshotMoveHistory,
          new Map(coordinator.store.getState().analysisMap),
          STARTING_FEN,
        );

        // This path uploads the PRE-revert snapshot directly (not the live
        // moveHistory), so it does NOT go through uploadFullMoveHistoryBeforeEnd.
        // Stop the incremental uploader first so this terminal resign-before-
        // revert upload is the last /moves emitted, and flag it for the single
        // opportunity recompute (g-y90g).
        coordinator.stopSessionUploads();
        if (lineRevision !== null) {
          await uploadSessionMoves(store.sessionId!, snapshotUploads, {
            uploadKind: "revert",
            recomputeOpportunity: true,
            lineRevision,
          });
        }
        if (!isCurrentRevertExecution(executionId)) {
          return;
        }
        const endResponse = await endGame(
          store.sessionId!,
          "resign",
          snapshotPgn,
          true,
          lineRevision,
        );
        if (!isCurrentRevertExecution(executionId)) {
          return;
        }
        if (endResponse.rating) {
          const s = useGameStore.getState();
          s.setRatingChange(endResponse.rating);
          s.setScoreChanges(endResponse.score_changes ?? null);
          applyRatingScores(endResponse.scores_after ?? endResponse.scores);
        }
        const s = useGameStore.getState();
        s.setTerminalOpeningDelta(
          store.sessionId!,
          endResponse.opening_score_changes ?? null,
        );
        // Reconcile the warm delta to the provably-fresh value once the background
        // recompute lands (g-fix-end-latency). store.sessionId is the id resigned above.
        void pollFreshOpeningDelta(store.sessionId!, "game_revert");
        s.setIsRated(false);
        s.setIsPracticeContinuation(true);
        s.setDrillState(null);
        s.setDrillStrictnessCp(null);
        // (Uploads were already stopped before the snapshot upload above — g-y90g.)
      }

      if (!isCurrentRevertExecution(executionId)) {
        return;
      }

      rewindBoardLocally(snapshotMoveHistory, coordinatorPruned);
      setShowRevertWarning(false);
    } catch (error) {
      if (!isCurrentRevertExecution(executionId)) {
        return;
      }
      const message =
        error instanceof Error ? error.message : "Failed to record resignation before revert.";
      setRevertError(message);
    } finally {
      if (isCurrentRevertExecution(executionId)) {
        setIsRevertPending(false);
      }
    }
  }, [
    chess,
    clearBlunderBoardOverride,
    coordinator,
    getRewindHistoryLength,
    isCurrentRevertExecution,
    rewindBoardLocally,
    setIsRevertPending,
    setRevertError,
    setResolvedReview,
    setShowResignWarning,
    setShowRevertWarning,
  ]);

  const handleRevertClick = useCallback(() => {
    setRevertError(null);
    if (useGameStore.getState().isRated) {
      setShowRevertWarning(true);
    } else {
      void executeRevert();
    }
  }, [executeRevert, setRevertError, setShowRevertWarning]);

  const cancelRevert = useCallback(() => {
    if (useGameStore.getState().isGameActive) {
      setRevertError(null);
    }
    setShowRevertWarning(false);
  }, [setRevertError, setShowRevertWarning]);

  const handleNewGame = useCallback(
    async (colorOverride?: BoardOrientation | "random") => {
      try {
        setIsStartingGame(true);
        setStartError(null);
        revertExecutionIdRef.current += 1;
        announcedEndGameSessionIdRef.current = null;

        const store = useGameStore.getState();
        // This session retains delta ownership until replacement succeeds.
        if (
          store.sessionId &&
          store.isGameActive &&
          !store.isPracticeContinuation
        ) {
          // Cancel pending SRS reviews BEFORE the awaited abandon/endGame so an
          // analysis resolving during that window cannot POST a review for the
          // game being abandoned (durable resolved slots survive).
          coordinator.decisionOwner.cancelPendingSrsReviews();
          setResolvedReview(null);
          if (store.drillOpeningKey && store.drillState !== "converted") {
            if (!(await leaveDrill(store.sessionId))) {
              setIsStartingGame(false);
              return;
            }
            coordinator.stopSessionUploads();
          } else {
            coordinator.flushPendingUploads().catch((err) =>
              console.error("[SessionMoves] Flush failed:", err),
            );
            await endGame(
              store.sessionId,
              "abandon",
              chess.pgn(),
              store.isRated,
              coordinator.getLineRevision(store.sessionId),
            );
          }
        }

        coordinator.decisionOwner.cancelPendingSrsReviews();
        setResolvedReview(null);
        const effectiveChoice = colorOverride ?? store.playerColorChoice;
        const resolvedPlayerColor =
          effectiveChoice === "random"
            ? Math.random() < 0.5
              ? "white"
              : "black"
            : effectiveChoice;

        const s = useGameStore.getState();
        s.setPlayerColor(resolvedPlayerColor);
        s.setBoardOrientation(resolvedPlayerColor);

        const response = await startGame(store.engineElo, resolvedPlayerColor);
        const s2 = useGameStore.getState();
        // Atomically replace the session and clear its predecessor's delta.
        s2.beginSession(response.session_id, response.move_line_revision);
        useDrillReviewStore.getState().clear();
        s2.setIsGameActive(true);
        setIsStartingGame(false);
        setShowStartOverlay(false);
        clearReviewedDrillReturn?.();

        chess.reset();
        s2.setLiveFen(chess.fen());
        setEngineMessage(null);
        s2.setGameResult(null);
        s2.setRatingChange(null);
        s2.setScoreChanges(null);
        s2.setMoveHistory([]);
        s2.setViewIndex(null);
        resetEngine();
        coordinator.startSession(
          response.session_id,
          response.move_line_revision,
        );
        clearBlunderBoardOverride?.();
        setBlunderAlert(null);
        setShowFlash(false);
        setBlunderReviewId(null);
        setBlunderReviewSrs(null);
        setBlunderTargetFen(null);
        setResolvedReview(null);
        setPendingPromotion(null);
        setShowPassToast(false);
        setReviewFailModal(null);
        setShowPostGamePrompt(false);
        setRevertError(null);
        setIsRevertPending(false);
        s2.setIsRated(true);
        s2.setIsPracticeContinuation(false);
        s2.setDrillSelection(null);
        s2.setDrillState(null);
        s2.setDrillStrictness(null);
        s2.setDrillStrictnessCp(null);
        setShowRevertWarning(false);
        setShowResignWarning(false);
        clearMoveHighlights();
        // DecisionOwner state (contextMap/pendingSrsMap/blunderReserved/frontier)
        // is cleared by its fullReset, driven by coordinator.startSession →
        // emitReset above. No React-ref decision state remains to clear here.
        resetOpponentPresentation();
      } catch (error) {
        const message =
          error instanceof Error ? error.message : "Failed to start new game.";
        setEngineMessage(message);
        setStartError(message);
        setIsStartingGame(false);
        // The retained session keeps any score reconciled during the request.
      }
    },
    [
      chess,
      coordinator,
      clearMoveHighlights,
      resetEngine,
      resetOpponentPresentation,
      setBlunderAlert,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
      setPendingPromotion,
      clearBlunderBoardOverride,
      clearReviewedDrillReturn,
      leaveDrill,
      setEngineMessage,
      setIsRevertPending,
      setIsStartingGame,
      setRevertError,
      setReviewFailModal,
      setShowFlash,
      setShowPassToast,
      setShowPostGamePrompt,
      setShowResignWarning,
      setShowRevertWarning,
      setShowStartOverlay,
      setStartError,
    ],
  );

  // Read when a drill is left, not when this renders: a stop fills it in just before.
  const describeDepartureRef = useRef(describeDrillDeparture);
  useEffect(() => {
    describeDepartureRef.current = describeDrillDeparture;
  }, [describeDrillDeparture]);
  const stageDeparture = useCallback((): StagedDrill | null => {
    const departure = describeDepartureRef.current?.();
    return departure ? stageDrillDeparture(departure) : null;
  }, []);

  const handleNewDrill = useCallback(
    async (options: {
      openingKey: string;
      playerColor: "white" | "black";
      engineElo: number;
      strictness: DrillStrictness;
      strictnessCp: number;
      line?: string[];
      routeMode?: DrillRouteMode;
      /** Narrows which reply the server may pick. */
      focus?: DrillFocus | null;
      /** The reply the player picked. Without one the server picks. */
      reply?: DrillReplyPick;
      /** "Retry this line": replay the opponent moves of this earlier drill. */
      retryOfSessionId?: string;
      /**
       * Takes over showing why the drill did not start, with the error as it was thrown.
       * Without it the start screen shows the message.
       */
      onStartError?: (error: unknown) => void;
    }) => {
      // Another exit already owns the current drill.
      if (useGameStore.getState().isLeavingDrill) return null;
      const reportStartError = (error: unknown, message: string) => {
        if (options.onStartError) options.onStartError(error);
        else setStartError(message);
      };
      // Validate a supplied route before touching any live session: a line the
      // server would reject (preferred, or strict off-book auto) must never
      // abandon the drill or game in progress.
      let validatedOpeningKey = options.openingKey;
      if (options.routeMode === "prefer_line" || options.line?.length) {
        const validation = validateDrillLine(options.line, options.openingKey);
        if (!validation.ok) {
          reportStartError(new Error(validation.reason), validation.reason);
          return null;
        }
        validatedOpeningKey = validation.targetFen;
      }
      let clearedDepartingDrillCoordinator = false;
      try {
        setIsStartingGame(true);
        setStartError(null);
        revertExecutionIdRef.current += 1;
        announcedEndGameSessionIdRef.current = null;

        const store = useGameStore.getState();
        // This session retains delta ownership until replacement succeeds.
        if (store.sessionId && store.isGameActive && !store.isPracticeContinuation) {
          // Cancel pending SRS reviews BEFORE the awaited abandon/endGame.
          coordinator.decisionOwner.cancelPendingSrsReviews();
          setResolvedReview(null);
          if (store.drillOpeningKey && store.drillState !== "converted") {
            const abandonedSessionId = store.sessionId;
            const staged = stageDeparture();
            if (!(await leaveDrill(abandonedSessionId))) {
              setIsStartingGame(false);
              return null;
            }
            coordinator.stopSessionUploads();
            // Keep the result, in case the replacement cannot start.
            if (staged) publishFinishedDrill(staged);
            // The backend has ended this drill. Cross the matching client-side
            // terminal boundary before requesting its replacement so a failed
            // start cannot resurrect a playable-but-abandoned board, and so no
            // old-session analysis can resolve during the request gap.
            coordinator.clearSession();
            clearedDepartingDrillCoordinator = true;
            const abandonedStore = useGameStore.getState();
            abandonedStore.setDrillState("abandoned");
            abandonedStore.setIsRated(false);
            finishLocalGame(
              { type: "resign", message: "Drill abandoned." },
              { playEndGameAudio: false, finalizingSessionId: abandonedSessionId },
            );
          } else {
            coordinator.flushPendingUploads().catch((err) =>
              console.error("[SessionMoves] Flush failed:", err),
            );
            await endGame(
              store.sessionId,
              "abandon",
              chess.pgn(),
              store.isRated,
              coordinator.getLineRevision(store.sessionId),
            );
          }
        }

        coordinator.decisionOwner.cancelPendingSrsReviews();
        setResolvedReview(null);

        const response = await startDrill({
          opening_key: validatedOpeningKey,
          player_color: options.playerColor,
          engine_elo: options.engineElo,
          strictness: options.strictness,
          strictness_cp: options.strictnessCp,
          line: options.line?.length ? options.line : undefined,
          route_mode: options.routeMode ?? "auto",
          ...(options.retryOfSessionId
            ? { retry_of_session_id: options.retryOfSessionId }
            : {
                schedule: options.reply
                  ? {
                      kind: "explicit",
                      reply: options.reply,
                      focus: options.focus ?? null,
                    }
                  : { kind: "next", focus: options.focus ?? null },
              }),
        });
        // Null from an older server, which drills the chosen opening itself.
        const assignment = response.assignment ?? null;
        const drilledLine = assignment ? assignment.route : options.line;

        const acceptedMode = response.route_mode === undefined ? "auto" : response.route_mode;
        if (
          (options.routeMode === "prefer_line" && response.route_mode !== "prefer_line") ||
          (acceptedMode !== "auto" && acceptedMode !== "prefer_line")
        ) {
          // Never install an unsupported session. Cleanup is best effort and must
          // not hide the compatibility error or revive an abandoned predecessor.
          try {
            await abandonDrill(response.session_id, response.move_line_revision);
          } catch { /* The guidance error remains the actionable start failure. */ }
          throw new Error("This server cannot honor the selected route guidance. Please try again after it is updated.");
        }

        const tempChess = new Chess();
        const records: MoveRecord[] = [];

        const s = useGameStore.getState();
        // Atomically replace the session and clear its predecessor's delta.
        s.beginSession(response.session_id, response.move_line_revision);
        useDrillReviewStore.getState().clear();
        s.setDrillReplyTreeVersion(response.reply_tree_version ?? null);
        // A retry replays its drill's assignment, focus included. Having gone back to the
        // whole opening still counts for the drills after it. `s` is the drill before.
        s.setIsDrillFocusExited(
          options.retryOfSessionId !== undefined && s.isDrillFocusExited,
        );
        s.setIsGameActive(true);
        s.setPlayerColor(options.playerColor);
        s.setBoardOrientation(options.playerColor);
        s.setEngineElo(options.engineElo);
        s.setIsRated(false);
        s.setIsPracticeContinuation(false);
        s.setDrillSelection({
          opening: {
            opening_key: response.opening_key,
            opening_name: response.opening_name,
            opening_family: response.opening_family,
            eco: response.eco,
            depth: response.depth,
          },
          line: drilledLine ? [...drilledLine] : null,
          routeMode: acceptedMode,
        }, assignment);
        if (assignment) s.addDrillGuide(tempChess.fen(), assignment.guide_sans);
        s.setDrillState(response.drill_state);
        s.setDrillStrictness(options.strictness);
        s.setDrillStrictnessCp(response.strictness_cp ?? options.strictnessCp);
        s.setDrillTerminalReason(null);
        s.setDrillRecord(
          response.best_run === undefined
            ? null
            : { bestRun: response.best_run },
        );
        // Not awaited: play does not depend on it, and the pill fills in when it lands.
        getDrillProgress(response.session_id).then(
          ({ variations }) =>
            useGameStore
              .getState()
              .loadDrillVariations(response.session_id, variations),
          (error: unknown) =>
            console.error("[Drill] Could not load earlier progress:", error),
        );
        s.setLiveFen(tempChess.fen());
        s.setMoveHistory(records);

        chess.reset();

        s.setViewIndex(null);
        s.setGameResult(null);
        s.setRatingChange(null);
        s.setScoreChanges(null);

        resetEngine();
        if (!clearedDepartingDrillCoordinator) {
          coordinator.clearSession();
        }
        coordinator.startSession(
          response.session_id,
          response.move_line_revision,
        );
        clearBlunderBoardOverride?.();
        setBlunderAlert(null);
        setShowFlash(false);
        setBlunderReviewId(null);
        setBlunderReviewSrs(null);
        setBlunderTargetFen(null);
        setResolvedReview(null);
        setPendingPromotion(null);
        setShowPassToast(false);
        setReviewFailModal(null);
        setShowPostGamePrompt(false);
        setShowRehookToast(false);
        setRevertError(null);
        setIsRevertPending(false);
        setShowRevertWarning(false);
        setShowResignWarning(false);
        clearMoveHighlights();
        // DecisionOwner decision state is cleared by its fullReset, driven by
        // coordinator.clearSession/startSession → emitReset above.
        resetOpponentPresentation();

        setIsStartingGame(false);
        setShowStartOverlay(false);
        clearReviewedDrillReturn?.();
        setEngineMessage(null);

        try {
          // strictnessCp is intentionally not persisted (g-09mu force-always):
          // the setup panel never prefills strictness, so a stored value would
          // never be read.
          const prefs = {
            openingKey: options.openingKey,
            engineElo: options.engineElo,
            playerColor: options.playerColor,
          };
          localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify(prefs));
        } catch {
          // ignore storage errors
        }

        if (tempChess.turn() !== (options.playerColor === "white" ? "w" : "b")) {
          // opponent's turn — trigger opponent move via callback in ChessGame
          // We return the needed state so ChessGame can apply opponent move
        }

        return { fen: tempChess.fen(), uciHistory: records.map((r) => r.uci) };
      } catch (error) {
        const message =
          error instanceof Error ? error.message : "Failed to start drill.";
        setEngineMessage(message);
        reportStartError(error, message);
        setIsStartingGame(false);
        // Retain reconciled scores; a successfully abandoned drill stays ended.
        return null;
      }
    },
    [
      chess,
      coordinator,
      clearMoveHighlights,
      finishLocalGame,
      leaveDrill,
      stageDeparture,
      resetEngine,
      resetOpponentPresentation,
      setBlunderAlert,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
      setPendingPromotion,
      clearBlunderBoardOverride,
      clearReviewedDrillReturn,
      setEngineMessage,
      setIsStartingGame,
      setReviewFailModal,
      setShowFlash,
      setShowPassToast,
      setShowPostGamePrompt,
      setShowRehookToast,
      setShowResignWarning,
      setShowRevertWarning,
      setShowStartOverlay,
      setStartError,
      setIsRevertPending,
      setRevertError,
    ],
  );

  /**
   * Finalize a stopped (failed) drill without rating, conversion, or history
   * (g-a406). Used by the "Analyze" drill-end action: the drill is abandoned,
   * marked unrated, and the local game is ended so /play shows no stale active
   * drill. finishLocalGame is closure-private, so this is the only way ChessGame
   * can finalize a stopped drill.
   */
  const abandonStoppedDrill = useCallback(async () => {
    const store = useGameStore.getState();
    if (!store.sessionId || !store.isGameActive) {
      return;
    }
    const finalizingSessionId = store.sessionId;

    // Let leaveDrill rejections propagate to the caller — finalizing locally
    // on a backend failure would leave an active failed drill with no cleanup
    // opportunity. The caller keeps the drill active and surfaces an error.
    if (store.drillOpeningKey && store.drillState !== "converted") {
      if (!(await leaveDrill(finalizingSessionId))) return;
      coordinator.stopSessionUploads();
      const s = useGameStore.getState();
      // The server now PRESERVES a terminal drill_state ('failed') across abandon
      // (g-drill-failed-overwrite), so it no longer reports 'abandoned' for a
      // stopped drill. The store's drillState is the CLIENT lifecycle: a successful
      // abandon is this client's "finalized" sentinel, regardless of the persisted
      // outcome label. Read by isReviewedDrillReturnValid and isStoppedDrill,
      // neither of which should see 'failed' after finalization.
      s.setDrillState("abandoned");
      s.setIsRated(false);
    }

    if (useGameStore.getState().sessionId !== finalizingSessionId) {
      return;
    }
    finishLocalGame(
      { type: "resign", message: "Drill abandoned." },
      { playEndGameAudio: false, finalizingSessionId },
    );
  }, [coordinator, finishLocalGame, leaveDrill]);

  /**
   * End a drill that is still being played, without replacing it. `staged` keeps its
   * result on screen instead of the resignation banner. Throws when it could not end.
   */
  const endLiveDrill = useCallback(
    async (finalizingSessionId: string, staged: StagedDrill | null = null) => {
      const { drillState } = useGameStore.getState();
      const contract = await leaveDrill(finalizingSessionId);
      if (!contract) return;
      coordinator.stopSessionUploads();
      const s = useGameStore.getState();
      // Its moves have just become evidence. A miss already polled, and a drill that
      // never reached its target has nothing to score.
      if (drillState === "root_reached") {
        s.setTerminalOpeningDelta(
          finalizingSessionId,
          contract.opening_score_changes ?? null,
        );
        void pollFreshOpeningDelta(finalizingSessionId, "drill_leave");
      }
      if (staged) publishFinishedDrill(staged, { tab: "replies" });
      // Client lifecycle sentinel, not a mirror of the persisted outcome — see
      // abandonStoppedDrill (g-drill-failed-overwrite).
      s.setDrillState("abandoned");
      s.setIsRated(false);
      finishLocalGame(
        { type: "resign", message: "Drill abandoned." },
        { playEndGameAudio: false, finalizingSessionId },
      );
    },
    [coordinator, finishLocalGame, leaveDrill],
  );

  /**
   * "See replies" on a cleared drill: end it and show what is below its opening. The
   * player keeps the clear, so nothing here asks for confirmation or announces a loss.
   */
  const finishClearedDrill = useCallback(async () => {
    const store = useGameStore.getState();
    if (
      !store.sessionId ||
      !store.isGameActive ||
      store.isLeavingDrill ||
      store.drillReplyTreeVersion !== REPLY_TREE_VERSION ||
      store.drillState !== "root_reached" ||
      store.drillClearStatus !== "saved" ||
      // The latest move could still stop the drill or end the game.
      isDrillGradePending(store.moveHistory, store.drillAcceptedPly, store.playerColor) ||
      chess.isGameOver()
    ) {
      return;
    }
    try {
      await endLiveDrill(store.sessionId, stageDeparture());
    } catch (error) {
      setEngineMessage(
        error instanceof Error ? error.message : "Failed to end the drill.",
      );
    }
  }, [chess, endLiveDrill, setEngineMessage, stageDeparture]);

  const handleResign = useCallback(async () => {
    const store = useGameStore.getState();
    if (!store.sessionId || !store.isGameActive || store.isLeavingDrill) {
      return;
    }
    const finalizingSessionId = store.sessionId;

    if (store.isPracticeContinuation) {
      finishLocalGame(
        { type: "resign", message: "Practice ended." },
        { playEndGameAudio: false, finalizingSessionId },
      );
      return;
    }

    try {
      if (store.drillOpeningKey && store.drillState !== "converted") {
        await endLiveDrill(finalizingSessionId);
        return;
      }

      // Await a complete move upload so the resigned game's opening-score delta
      // reflects the full played chain (matches handleGameEnd).
      const lineRevision = await uploadFullMoveHistoryBeforeEnd(
        store.sessionId,
        "resign",
      );
      if (lineRevision === undefined) return;

      const endResponse = await endGame(
        store.sessionId,
        "resign",
        chess.pgn(),
        store.isRated,
        lineRevision,
      );
      if (useGameStore.getState().sessionId !== finalizingSessionId) {
        return;
      }
      if (endResponse.rating) {
        const s = useGameStore.getState();
        s.setRatingChange(endResponse.rating);
        s.setScoreChanges(endResponse.score_changes ?? null);
        applyRatingScores(endResponse.scores_after ?? endResponse.scores);
      }
      // Opening deltas are rating-independent, so set them outside the rating
      // block (P2: a resigned game must still surface them).
      useGameStore
        .getState()
        .setTerminalOpeningDelta(
          finalizingSessionId,
          endResponse.opening_score_changes ?? null,
        );
      // Reconcile the warm delta to the provably-fresh value once the background
      // recompute lands (g-fix-end-latency).
      void pollFreshOpeningDelta(finalizingSessionId, "game_resign");
      // The only resign path that reaches the fanfare (audio gate default-on), so
      // tag its reason for the termination-type subtitle (g-8079). The three
      // pseudo-end resign literals (abandonStoppedDrill "Drill abandoned.",
      // handleResign practice-ended + drill-abandoned) pass playEndGameAudio:false
      // and never display, so they are intentionally left untagged; the optional
      // reason + type fallback (resign→resignation) still covers any future display.
      finishLocalGame(
        { type: "resign", message: "You resigned.", reason: "resignation" },
        { finalizingSessionId },
      );
    } catch (error) {
      const message =
        error instanceof Error ? error.message : "Failed to resign game.";
      setEngineMessage(message);
    }
  }, [
    chess,
    endLiveDrill,
    finishLocalGame,
    uploadFullMoveHistoryBeforeEnd,
    setEngineMessage,
  ]);

  const executeResign = useCallback(() => {
    setShowResignWarning(false);
    handleResign();
  }, [handleResign, setShowResignWarning]);

  const handleResignClick = useCallback(() => {
    const store = useGameStore.getState();
    if (!store.sessionId || !store.isGameActive) return;
    setShowResignWarning(true);
  }, [setShowResignWarning]);

  const cancelResign = useCallback(() => {
    setShowResignWarning(false);
  }, [setShowResignWarning]);

  const handleReset = useCallback(() => {
    const store = useGameStore.getState();
    revertExecutionIdRef.current += 1;
    chess.reset();
    announcedEndGameSessionIdRef.current = null;
    store.setLiveFen(chess.fen());
    store.setBoardOrientation(store.playerColor);
    setEngineMessage(null);
    store.setSessionId(null);
    store.setMoveLineRevision(0);
    // Clear the current delta and invalidate responses already in flight.
    // The token fences commits; aborting stops the loops still retrying.
    store.abandonOpeningDeltas();
    abortOpeningDeltaPolls();
    store.setIsGameActive(false);
    store.setGameResult(null);
    store.setMoveHistory([]);
    store.setViewIndex(null);
    resetEngine();
    if (store.drillOpeningKey && store.drillState !== "converted") {
      coordinator.stopSessionUploads();
    }
    coordinator.clearSession();
    clearBlunderBoardOverride?.();
    setBlunderAlert(null);
    setShowFlash(false);
    setShowPassToast(false);
    setShowRehookToast(false);
    setReviewFailModal(null);
    setShowPostGamePrompt(false);
    setRevertError(null);
    setIsRevertPending(false);
    clearReviewedDrillReturn?.();
    setShowStartOverlay(true);
    setBlunderReviewId(null);
    setBlunderReviewSrs(null);
    setBlunderTargetFen(null);
    setResolvedReview(null);
    setPendingPromotion(null);
    store.setIsRated(true);
    store.setIsPracticeContinuation(false);
    store.setDrillSelection(null);
    store.setDrillState(null);
    store.setDrillStrictness(null);
    store.setDrillStrictnessCp(null);
    // An exit still in flight sees a different session and will not do this itself.
    store.clearDrillProgress();
    useDrillReviewStore.getState().clear();
    setShowRevertWarning(false);
    setShowResignWarning(false);
    clearMoveHighlights();
    // DecisionOwner decision state is cleared by its fullReset, driven by
    // coordinator.clearSession → emitReset above.
    resetOpponentPresentation();
  }, [
    chess,
    coordinator,
    clearMoveHighlights,
    resetEngine,
    resetOpponentPresentation,
    setBlunderAlert,
    setBlunderReviewId,
    setBlunderReviewSrs,
    setBlunderTargetFen,
    setResolvedReview,
    setPendingPromotion,
    clearBlunderBoardOverride,
    clearReviewedDrillReturn,
    setEngineMessage,
    setReviewFailModal,
    setShowFlash,
      setShowPassToast,
      setShowPostGamePrompt,
      setShowRehookToast,
      setIsRevertPending,
      setRevertError,
      setShowResignWarning,
      setShowRevertWarning,
    setShowStartOverlay,
  ]);

  const handleShowStartOverlay = useCallback(() => {
    const store = useGameStore.getState();
    store.setPlayerColorChoice("random");
    setShowPostGamePrompt(false);
    setShowStartOverlay(true);
    // Re-randomize difficulty (g-ncvm) into the panel seed only — opening the
    // popup must not mutate the committed store engineElo (g-fxrm).
    setSeedEngineElo(sampleEloBin(store.playerRating));
  }, [
    setShowPostGamePrompt,
    setShowStartOverlay,
    setSeedEngineElo,
  ]);

  const handleViewAnalysis = useCallback(() => {
    setShowPostGamePrompt(false);
    onViewAnalysis?.(useGameStore.getState().sessionId);
  }, [onViewAnalysis, setShowPostGamePrompt]);

  return {
    handleGameEnd,
    executeRevert,
    handleRevertClick,
    cancelRevert,
    handleNewGame,
    handleNewDrill,
    handleResignClick,
    executeResign,
    cancelResign,
    handleReset,
    handleShowStartOverlay,
    handleViewAnalysis,
    abandonStoppedDrill,
    finishClearedDrill,
    // Exposed so the drill accuracy-fail path (in ChessGame) can apply the same
    // bounded full-history upload barrier before requesting its terminal delta.
    uploadFullMoveHistoryBeforeEnd,
    showRevertWarning,
  };
};
