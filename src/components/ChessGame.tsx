import { isCompleteDrillSelection, navigationDrillSelection, pendingNavigationOpeningKey, storedDrillAnchor, storedPrefsOpeningKey, type DrillSelection, type DrillSetupNavigation } from "../openings/drillSelection";
import { normalize_fen } from "../utils/fen";
import { lineageDrillSelection } from "../openings/lineageDrill";
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import type { MouseEvent as ReactMouseEvent, SetStateAction } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { Chess } from "chess.js";
import type { Square } from "chess.js";
import type { PieceDropHandlerArgs } from "react-chessboard";
import { useStockfishEngine } from "../hooks/useStockfishEngine";
import { useChessGameLifecycle } from "../hooks/useChessGameLifecycle";
import { useChessGameController } from "../hooks/useChessGameController";
import type { PlayerMoveApplyResult } from "../hooks/useChessGameController";
import { useOpponentMove } from "../hooks/useOpponentMove";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { useBoardNotice } from "../hooks/useBoardNotice";
import { useDrillReview } from "../hooks/useDrillReview";
import { useOpeningStreakRecords } from "../hooks/useOpeningStreakRecords";
import { useSessionOpenings } from "../hooks/useSessionOpenings";
import { useSessionUploadCommitRevision } from "../hooks/useSessionUploadCommitRevision";
import { useOpeningBoundaryDelta } from "../hooks/useOpeningBoundaryDelta";
import { useLiveOpeningLineage } from "../hooks/useLiveOpeningLineage";
import { GAME_MOBILE_QUERY } from "../styles/breakpoints";
import { effectiveDrillFocus, useGameStore } from "../stores/useGameStore";
import type { DrillRootConfirmRequest } from "../stores/useGameStore";
import {
  getOpeningDeltaPollSnapshot,
  getOpeningDeltaVisibility,
  pollFreshOpeningDelta,
} from "../utils/openingDeltaPoll";
import { openingPlyCount } from "../utils/gamePhase";
import { strictnessFromCp } from "./chess-game/ui/DrillSetupPanel.helpers";
import type {
  DrillFocus,
  DrillReplyPick,
  DrillTreeReply,
  OpeningLineageItem,
  OpeningRootItem,
} from "../utils/api";
import {
  checkDrillRoute,
  errorCodeOf,
  failDrill,
  isOpponentSessionExpired,
  REPLY_TREE_VERSION,
} from "../utils/api";
import { loadOpeningRootFamilies } from "../openings/openingRootsLoader";
import {
  gameAnalysisStore,
  AnalysisStoreProvider,
} from "../stores/createAnalysisStore";
import { useGameAnalysisCoordinator } from "../contexts/useGameAnalysisCoordinator";
import type { DrillGrade } from "../services/GameAnalysisCoordinator";
import { captureEvent } from "../analytics/posthog";
import type { TargetBlunderSrs } from "../utils/api";
import { getStatsAchievements } from "../utils/api";
import {
  buildBlunderAlert,
  deriveBlunderArrows,
  deriveLastMoveSquares,
  sanForUciMove,
  shouldRestoreLiveTerminalBoard,
  type BlunderAlert,
  type DrillFailInfo,
  type ReviewFailInfo,
} from "./chess-game/domain/movePresentation";
import { classifyDrillAgainInput } from "./chess-game/domain/drillAgainActivation";
import {
  derivePerfectStreak,
  type PreviousPerfectStreakState,
  type PerfectStreakEvent,
} from "./chess-game/domain/perfectStreak";
import { hasReviewTargetAtFen } from "./chess-game/domain/reviewState";
import type { OpponentPresentation } from "./chess-game/domain/opponentPresentation";
import {
  deriveDrillCorrectionAnnouncement,
  deriveDrillStopAnnouncement,
  drillRunText,
  deriveEndGameAnnouncement,
  deriveGameStatusBadge,
  deriveStatusText,
  drillStopEngineMessage,
} from "./chess-game/domain/status";
import type {
  DrillMiss,
  DrillStopCorrection,
  EndGameAnnouncement,
  DrillTerminalReason,
  GameResult,
} from "./chess-game/domain/status";
import type { EndGameFanfareTrigger } from "./chess-game/ui/EndGameFanfare";
import {
  MAIA_BOT_NAMES,
  MAIA_ELO_BINS,
  ROUTE_CHECK_TIMEOUT_MS,
  STARTING_FEN,
} from "./chess-game/config";
import { sampleDrillEloBin } from "./chess-game/elo";
import type {
  CopyPositionNotice,
  ResolvedReview,
} from "./chess-game/types";
import BoardStage from "./chess-game/ui/BoardStage";
import type { StartDrillDraft } from "./chess-game/ui/StartPanel";
import GameInfoPanel from "./chess-game/ui/GameInfoPanel";
import GameOpeningLineage from "./GameOpeningLineage";
import PostGameBanner from "./chess-game/ui/PostGameBanner";
import { shouldRenderPostGameBanner } from "./chess-game/ui/PostGameBanner.helpers";
import { useSessionAccuracy } from "../hooks/useSessionAccuracy";
import DrillClearStrip, {
  type DrillClearNotice,
} from "./chess-game/ui/DrillClearStrip";
import DrillFocusLabel from "./chess-game/ui/DrillFocusLabel";
import DrillGuide from "./chess-game/ui/DrillGuide";
import DrillReplyTree from "./chess-game/ui/DrillReplyTree";
import DrillStopActions from "./chess-game/ui/DrillStopActions";
import DrillTabs from "./chess-game/ui/DrillTabs";
import MovesColumnPane from "./chess-game/ui/MovesColumnPane";
import {
  DRILL_CLEAR_RUN,
  currentVariation,
  drillClearLabel,
  drillClearReply,
  drillRun,
  isDrillGradePending,
  numberedMove,
  remainingGuide,
  variationChallenges,
} from "./chess-game/domain/drillProgress";
import {
  deeperChangesText,
  drillClearAnnouncement,
  drillTallyText,
  variationStatus,
} from "./chess-game/domain/drillRecap";
import { focusFallbackText, focusMove } from "./chess-game/domain/replyTree";
import DrillVariationPill from "./chess-game/ui/DrillVariationPill";
import OpeningsBar from "./chess-game/ui/OpeningsBar";
import { saveDrillClear, settleDrillClear } from "../services/drillClear";
import { loadReplyTree } from "../services/drillReview";
import {
  NEW_REPLY_TREE_VIEW,
  useDrillReviewStore,
  type DrillReviewTab,
  type ReplyTreeView,
} from "../stores/drillReviewStore";
import { useDrillTallyStore } from "../stores/drillTallyStore";
import {
  buildDrillAnalysisSnapshot,
  PARTIAL_REVIEW_WARNING,
  parseUciToSan,
  type DrillAnalysisSnapshot,
} from "./chess-game/domain/sessionUpload";
import { useDrillAnalysisStore } from "../stores/drillAnalysisStore";
import { drillEvalsFromAnalysis } from "../workers/analysisUtils";
import MaterialDisplay from "./MaterialDisplay";
import type { MoveMessage, SrsFailDetail } from "./MoveList";
import {
  ConnectedEvalBar,
  ConnectedAnalysisGraph,
  ConnectedMoveList,
} from "./chess-game/AnalysisConnectors";
import AnalysisEffects from "./chess-game/AnalysisEffects";
import "./chess-game/ChessGame.css";

type ChessGameProps = {
  onViewAnalysis?: (sessionId: string | null) => void;
};

const isSquare = (value: string): value is Square => /^[a-h][1-8]$/.test(value);

const STRICTNESS_TIER_THRESHOLDS = {
  strict: 15,
  standard: 35,
  lenient: 50,
} as const;

const resolveStrictnessCp = (
  strictnessCp: number | null,
  strictness: "strict" | "standard" | "lenient" | null,
) => strictnessCp ?? STRICTNESS_TIER_THRESHOLDS[strictness ?? "standard"];

/** Its best is kept apart, so replacing the notice cannot lose it. */
type FirstClear = Omit<DrillClearNotice, "best">;

type DrillRecovery =
  | { kind: "analysis"; result: Extract<PlayerMoveApplyResult, { applied: true }> }
  | { kind: "opponent"; fen: string; uciHistory: string[] }
  // A root confirmation that failed. Retry re-issues it; the applied board stays.
  | { kind: "root-confirm"; request: DrillRootConfirmRequest }
  // A player-arrival route-check that failed AT the root. Retry must re-issue the
  // route-check, not the opponent request — the latter would advance the drill
  // with the evidence boundary never stamped. Carries no payload: the move is held
  // durably in `drillPendingRouteMove`, which is also what invalidates it.
  | { kind: "player-route" };

/** Router marker placed by DrillAnalysisPage's "Back to drill" control (g-65ve). */
type ReturnFromDrillAnalysisMarker = {
  returnFromDrillAnalysis?: { sourceSessionId?: string | null };
};

/**
 * Decide synchronously whether the current mount is a valid "return to the
 * just-reviewed drill" (g-65ve). Returns true only when the router marker, the
 * transient analysis snapshot, and the retained game store all describe the
 * same abandoned drill AND every restart setting needed to replay it is present.
 *
 * Identity is bound through the session ID end-to-end — never inferred from
 * opening key, moves, or reusable settings — so a stale snapshot can never be
 * paired with a different game. Any failure falls back to ordinary /play.
 */
const isReviewedDrillReturnValid = (
  locationState: unknown,
  snapshot: DrillAnalysisSnapshot | null,
  store: ReturnType<typeof useGameStore.getState>,
): boolean => {
  const marker = (locationState as ReturnFromDrillAnalysisMarker | null)
    ?.returnFromDrillAnalysis;
  if (!marker?.sourceSessionId) return false;
  if (!snapshot) return false;
  if (marker.sourceSessionId !== snapshot.sourceSessionId) return false;
  if (snapshot.sourceSessionId !== store.sessionId) return false;
  if (store.isGameActive !== false) return false;
  if (store.drillState !== "abandoned") return false;
  if (!store.drillOpeningKey) return false;
  if (store.moveHistory.length === 0) return false;
  // Restart replays opening/side/strictness exactly (difficulty is resampled),
  // so require those handleAgainDrill inputs — but not engineElo, which is no
  // longer a restart input.
  if (store.playerColor !== "white" && store.playerColor !== "black") return false;
  if (store.drillStrictness == null) return false;
  if (store.drillStrictnessCp == null) return false;
  return true;
};

const isFocusExhaustedError = (error: unknown): boolean =>
  errorCodeOf(error) === "DRILL_FOCUS_EXHAUSTED";

const focusExhaustedText = (move: string | null): string =>
  `There is nothing left to practice below ${move ?? "this position"}.`;

const drillStartErrorText = (error: unknown, focus: DrillFocus | null): string =>
  isFocusExhaustedError(error)
    ? focusExhaustedText(focus && focusMove(focus))
    : error instanceof Error
      ? error.message
      : "Failed to start drill.";

// The record of a drill is made just after its tabs first render.
const NO_REPLY_TREE = { status: "idle", data: null } as const;
const NO_FENS: readonly string[] = [];

const ChessGame = ({ onViewAnalysis }: ChessGameProps = {}) => {
  // Reconstruct Chess from store state so it stays in sync after remounts.
  // liveFen is authoritative; moveHistory is replayed only when consistent
  // (to preserve PGN). Falls back to liveFen if history diverges.
  const chess = useMemo(() => {
    const { liveFen, moveHistory } = useGameStore.getState();
    const replayed = new Chess();
    let historyValid = true;
    for (const move of moveHistory) {
      try {
        if (!replayed.move(move.san)) {
          historyValid = false;
          break;
        }
      } catch {
        historyValid = false;
        break;
      }
    }
    if (historyValid && replayed.fen() === liveFen) {
      return replayed;
    }
    return new Chess(liveFen);
  }, []);

  // Singleton analysis store — persists across remounts like the game store.
  const analysisStore = gameAnalysisStore;
  const coordinator = useGameAnalysisCoordinator();
  const subscribeToLineSyncDiagnostic = useCallback(
    (listener: () => void) => coordinator.addLineSyncDiagnosticListener(listener),
    [coordinator],
  );
  const readLineSyncDiagnostic = useCallback(
    () => coordinator.getLineSyncDiagnostic(),
    [coordinator],
  );
  const lineSyncDiagnostic = useSyncExternalStore(
    subscribeToLineSyncDiagnostic,
    readLineSyncDiagnostic,
    readLineSyncDiagnostic,
  );
  const readCanTransitionMoveLine = useCallback(
    () =>
      coordinator.canTransitionMoveLine(
        useGameStore.getState().sessionId,
      ),
    [coordinator],
  );
  const canTransitionMoveLine = useSyncExternalStore(
    subscribeToLineSyncDiagnostic,
    readCanTransitionMoveLine,
    readCanTransitionMoveLine,
  );

  // --- Cross-boundary state from zustand store ---
  const fen = useGameStore((s) => s.liveFen);
  const boardOrientation = useGameStore((s) => s.boardOrientation);
  const setBoardOrientation = useGameStore((s) => s.setBoardOrientation);
  const playerColor = useGameStore((s) => s.playerColor);
  const playerColorChoice = useGameStore((s) => s.playerColorChoice);
  const engineElo = useGameStore((s) => s.engineElo);
  const setEngineElo = useGameStore((s) => s.setEngineElo);
  const moveHistory = useGameStore((s) => s.moveHistory);
  const liveOpeningPlyCount = useMemo(
    () => openingPlyCount(moveHistory.map((move) => move.fen)),
    [moveHistory],
  );
  const viewIndex = useGameStore((s) => s.viewIndex); // null = viewing live position
  const setViewIndex = useGameStore((s) => s.setViewIndex);
  const {
    status: engineStatus,
    isThinking,
    evaluatePosition,
    resetEngine,
  } = useStockfishEngine();

  // Imperative-only — ChessGame does NOT subscribe to analysis state.
  // Analysis is delegated to the coordinator which survives route navigation.
  const markSkipped = useCallback(
    (moveIndex: number, requestId: string) =>
      coordinator.markSkipped(moveIndex, requestId),
    [coordinator],
  );
  const analyzeMove = useCallback(
    (fen: string, move: string, playerColor: 'white' | 'black', moveIndex?: number, legalMoveCount?: number) =>
      coordinator.analyzeMove(fen, move, playerColor, moveIndex, legalMoveCount),
    [coordinator],
  );

  const location = useLocation();
  const navigate = useNavigate();
  const [engineMessage, setEngineMessage] = useState<string | null>(null);
  const sessionId = useGameStore((s) => s.sessionId);
  const isGameActive = useGameStore((s) => s.isGameActive);
  const gameResult = useGameStore((s) => s.gameResult);
  const [isStartingGame, setIsStartingGame] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  // Returning from /drill-analysis with a valid identity-bound marker restores
  // the just-played drill with "Again" ready instead of the new-game popup
  // (g-65ve). Computed once on mount from the router marker + transient snapshot
  // + retained store; the start overlay seeds from the same result so the popup
  // never flashes before an effect can run. Marker consumption (below) does not
  // recompute or clear this — it is the accepted result, not the input.
  const [isReviewedDrillReturn, setIsReviewedDrillReturn] = useState(() =>
    isReviewedDrillReturnValid(
      location.state,
      useDrillAnalysisStore.getState().snapshot,
      useGameStore.getState(),
    ),
  );
  const [showStartOverlay, setShowStartOverlay] = useState(() => {
    const store = useGameStore.getState();
    // Reviewed-drill-return restores the just-played drill with "Again" ready
    // instead of the popup (g-65ve); it already seeds the overlay hidden.
    if (
      isReviewedDrillReturnValid(
        location.state,
        useDrillAnalysisStore.getState().snapshot,
        store,
      )
    ) {
      return false;
    }
    // A retained session — active OR already-ended — must not re-seed the popup
    // on remount. Seeding true and relying on the render gate (!isGameActive)
    // let the stale flag surface the popup the moment the game ended (g-yuvr).
    return store.sessionId === null;
  });
  const [blunderAlert, setBlunderAlert] = useState<BlunderAlert | null>(null);
  const [showFlash, setShowFlash] = useState(false);
  const [blunderReviewId, setBlunderReviewId] = useState<number | null>(null);
  const [blunderReviewSrs, setBlunderReviewSrs] =
    useState<TargetBlunderSrs | null>(null);
  const [resolvedReview, setResolvedReview] = useState<ResolvedReview | null>(null);
  const [blunderTargetFen, setBlunderTargetFen] = useState<string | null>(null);
  const [showGhostInfo, setShowGhostInfo] = useState(false);
  const ghostInfoAnchorRef = useRef<HTMLSpanElement>(null);
  const [, setShowPassToast] = useState(false);
  const [showRehookToast, setShowRehookToast] = useState(false);
  const [copyPositionNotice, setCopyPositionNotice] =
    useState<CopyPositionNotice | null>(null);
  const copyPositionNoticeNonceRef = useRef(0);
  const showCopyPositionNotice = useCallback(
    (kind: CopyPositionNotice["kind"]) => {
      copyPositionNoticeNonceRef.current += 1;
      setCopyPositionNotice({
        kind,
        nonce: copyPositionNoticeNonceRef.current,
      });
    },
    [],
  );
  const [reviewFailModal, setReviewFailModal] = useState<ReviewFailInfo | null>(
    null,
  );
  const [srsFailTrigger, setSrsFailTrigger] = useState<{
    id: number;
    moveIndex: number;
  } | null>(null);
  const srsFailNonceRef = useRef(0);
  // Mirrors `srsFailTrigger !== null` for triggerDrillStopFanfare, which runs
  // inside async move continuations and cannot read the state directly.
  const srsFailActiveRef = useRef(false);
  // Dramatic win/loss/draw fanfare over the board (g-8079). Nonce trigger set by
  // the lifecycle's single genuine-end choke point (onGameFinished). Defined here
  // (above useChessGameLifecycle) so triggerEndGameFanfare is in scope when passed
  // in as onGameFinished.
  const [endGameFanfare, setEndGameFanfare] =
    useState<EndGameFanfareTrigger | null>(null);
  const endGameFanfareNonceRef = useRef(0);
  // For callbacks that must not talk over a card that is still up.
  const endGameFanfareActiveRef = useRef(false);
  useEffect(() => {
    endGameFanfareActiveRef.current = endGameFanfare !== null;
  }, [endGameFanfare]);
  // Bump the nonce so the fanfare (re)starts cleanly; fired from the lifecycle's
  // single genuine-end choke point (onGameFinished), once per session (g-8079).
  const triggerEndGameFanfare = useCallback((result: GameResult) => {
    endGameFanfareNonceRef.current += 1;
    setEndGameFanfare({
      id: endGameFanfareNonceRef.current,
      announcement: deriveEndGameAnnouncement(result),
    });
  }, []);
  // Same card, same single slot, for a drill whose bad/off-route move also ended
  // the game (g-kfc6w). Every other stop rewinds the board and goes through
  // presentDrillCorrection, because the card would cover its arrows (g-pas3x). A
  // genuine game end and a drill stop are mutually exclusive
  // by construction — a drill-failing move that also ends the game records no
  // gameResult — so one slot keeps "only one card over the board" true by type.
  const triggerDrillStopFanfare = useCallback(
    (reason: DrillTerminalReason) => {
      const announcement = deriveDrillStopAnnouncement(reason);
      if (!announcement) return;
      // The repeated-mistake spotlight owns the screen when it is up, and a
      // re-committed blunder is exactly the move most likely to also bust the
      // centipawn limit. Drop the card rather than queue it: hiding it via the
      // render gate would only defer it, because the fanfare restarts whenever
      // its trigger id goes null -> id, and it would then land seconds after
      // the stop with the panel banner already on screen.
      if (srsFailActiveRef.current) return;
      endGameFanfareNonceRef.current += 1;
      setEndGameFanfare({ id: endGameFanfareNonceRef.current, announcement });
    },
    [],
  );
  // The run that passed the player's earlier best, until it has been announced: inside the
  // first-clear notice when there is one, otherwise as a notification on the board. At
  // most once per drill.
  const [newBestRun, setNewBestRun] = useState<number | null>(null);
  const newBestSessionRef = useRef<string | null>(null);
  // A reply below the target cleared for the first time, named in the strip. It may be
  // waiting for something else on screen. The server reports a first clear only once, so
  // it is kept until it has been seen, or until a newer one replaces it.
  const [clearNotice, setClearNoticeState] = useState<FirstClear | null>(null);
  // For the async continuations that set it, which must not wait for a render.
  const clearNoticeRef = useRef<FirstClear | null>(null);
  // Counts saves as they are sent, so a slow answer cannot pass for a newer clear.
  const drillSaveNonceRef = useRef(0);
  const setClearNotice = useCallback((notice: FirstClear | null) => {
    clearNoticeRef.current = notice;
    setClearNoticeState(notice);
  }, []);
  // A drill's one reward card, for its own target. It has the lowest claim on the slot:
  // it is only good news, and the pips and the strip have already said it.
  const triggerDrillClearFanfare = useCallback(
    (
      sessionId: string,
      announcement: EndGameAnnouncement,
      { coversNewBest }: { coversNewBest: boolean },
    ) => {
      if (srsFailActiveRef.current) return;
      // It stands in for any best up to the finish. When the finish is itself the new
      // best, that was the drill's only announcement, so replaying the finish after a
      // takeback stays quiet. A best from a later move waits: this save was a slow one.
      if (coversNewBest) newBestSessionRef.current = sessionId;
      setNewBestRun((run) => (run !== null && run > DRILL_CLEAR_RUN ? run : null));
      endGameFanfareNonceRef.current += 1;
      setEndGameFanfare({ id: endGameFanfareNonceRef.current, announcement });
    },
    [],
  );
  const handleEndGameFanfareDone = useCallback((id: number) => {
    setEndGameFanfare((prev) => (prev?.id === id ? null : prev));
  }, []);
  const [drillFailInfo, setDrillFailInfo] = useState<DrillFailInfo | null>(null);
  // The same correction as banner text. Separate from drillFailInfo because the
  // banner outlives the arrows: history navigation clears drillFailInfo, while
  // this lasts until the drill is no longer stopped (g-pas3x).
  const [drillCorrection, setDrillCorrection] =
    useState<DrillStopCorrection | null>(null);
  const drillCorrectionNonceRef = useRef(0);
  // Rewind a stopped drill to the position before the failed move and show what
  // should have been played. Callers handle a finished game first: a final
  // position stays on the board and gets the fanfare instead.
  const presentDrillCorrection = useCallback(
    (
      reason: DrillTerminalReason,
      result: Extract<PlayerMoveApplyResult, { applied: true }>,
      playedMoveUci: string,
      suggestionUcis: string[],
      correctionFen: string,
    ) => {
      setDrillFailInfo({
        playedMoveUci,
        suggestionUcis,
        correctionFen,
        moveIndex: result.moveIndex,
      });
      if (reason === "accuracy" || reason === "off_route") {
        drillCorrectionNonceRef.current += 1;
        setDrillCorrection({
          id: drillCorrectionNonceRef.current,
          reason,
          playedSan: sanForUciMove(result.fenBefore, playedMoveUci),
          suggestionSans: suggestionUcis.map((uci) =>
            sanForUciMove(result.fenBefore, uci),
          ),
        });
      } else {
        setDrillCorrection(null);
      }
      // Nothing may cover the arrows or compete with them. The game is not over here,
      // so this cannot drop a genuine game-end card.
      setEndGameFanfare(null);
      setNewBestRun(null);
      setClearNotice(null);
      setViewIndex(result.moveIndex - 1);
    },
    [setClearNotice, setViewIndex],
  );
  const [showPostGamePrompt, setShowPostGamePrompt] = useState(false);
  const [analysisMapSnapshot, setAnalysisMapSnapshot] = useState(
    () => analysisStore.getState().analysisMap,
  );
  const [perfectStreak, setPerfectStreak] = useState({
    current: 0,
    bestInHistory: 0,
    personalBest: 0,
  });
  const [streakToast, setStreakToast] = useState<PerfectStreakEvent | null>(
    null,
  );
  const perfectStreakPersonalBestRef = useRef(0);
  const perfectStreakRecordBaselineRef = useRef<number | null>(null);
  const [isPerfectStreakBaselineLoaded, setIsPerfectStreakBaselineLoaded] =
    useState(false);
  const previousPerfectStreakRef =
    useRef<PreviousPerfectStreakState | null>(null);
  const celebratedPerfectStreakKeysRef = useRef<Set<string>>(new Set());
  const isRated = useGameStore((s) => s.isRated);
  const isPracticeContinuation = useGameStore((s) => s.isPracticeContinuation);
  const [showRevertWarning, setShowRevertWarning] = useState(false);
  const [isRevertPendingState, setIsRevertPendingState] = useState(false);
  const [revertError, setRevertError] = useState<string | null>(null);
  const [showResignWarning, setShowResignWarning] = useState(false);
  const playerRating = useGameStore((s) => s.playerRating);
  const isProvisional = useGameStore((s) => s.isProvisional);
  const ratingScores = useGameStore((s) => s.ratingScores);
  const scoreChanges = useGameStore((s) => s.scoreChanges);
  const openingScoreDelta = useGameStore((s) => s.openingScoreDelta);
  const isDrillDeltaPending =
    openingScoreDelta?.sessionId === sessionId &&
    openingScoreDelta.freshness === "pending";
  // Score changes render only for the session that earned them.
  const openingScoreChanges = useMemo(
    () =>
      openingScoreDelta?.sessionId === sessionId ? openingScoreDelta.items : null,
    [openingScoreDelta, sessionId],
  );
  const openingDeltaRefetchClaimRef = useRef<{
    sessionId: string | null;
    claimed: boolean;
  }>({ sessionId: null, claimed: false });
  if (openingDeltaRefetchClaimRef.current.sessionId !== sessionId) {
    openingDeltaRefetchClaimRef.current = {
      sessionId,
      claimed: false,
    };
  }
  if (openingScoreChanges) {
    openingDeltaRefetchClaimRef.current.claimed = true;
  }
  const ratingChange = useGameStore((s) => s.ratingChange);
  const [pendingPromotion, setPendingPromotion] = useState<{ from: string; to: string } | null>(null);
  const [selectedSquare, setSelectedSquare] = useState<string | null>(null);
  const [optionSquares, setOptionSquares] = useState<
    Record<string, React.CSSProperties>
  >({});
  const [boardInstanceKey, setBoardInstanceKey] = useState(0);
  const isRevertPendingRef = useRef(isRevertPendingState);
  const isPreparingAnalysisRef = useRef(false);
  const [isPreparingAnalysis, setIsPreparingAnalysis] = useState(false);
  // Error surfaced inside the stopped-drill actions (e.g. abandon failed).
  // engineMessage is hidden while isStoppedDrill, so this needs its own slot.
  const [analyzeError, setAnalyzeError] = useState<string | null>(null);
  // Failed-move index for a stopped drill. Held in a ref so it survives history
  // navigation (which clears the transient drillFailInfo state) — the Analyze
  // barrier and snapshot still target the right ply afterwards.
  const drillFailedMoveIndexRef = useRef<number | null>(null);
  const setIsRevertPending = useCallback((update: SetStateAction<boolean>) => {
    const nextValue =
      typeof update === "function"
        ? (update as (prev: boolean) => boolean)(isRevertPendingRef.current)
        : update;
    isRevertPendingRef.current = nextValue;
    setIsRevertPendingState(nextValue);
  }, []);
  const isRevertPending = isRevertPendingState;

  // ---- Drill state --------------------------------------------------
  const [isDrillMode, setIsDrillMode] = useState(false);
  const [drillSelection, setDrillSelection] = useState<DrillSelection | null>(null);
  // Each incoming drill navigation replaces the open panel's selection draft,
  // including a rejected one that leaves drillSelection null -> null.
  const [drillSelectionEpoch, setDrillSelectionEpoch] = useState(0);
  // Always null on every panel open (g-09mu force-always): no saved pref or
  // store value pre-selects a strictness tier — the user must consciously pick
  // one each time. The committed cp lives in the game store, not here.
  const [drillStrictnessCp, setDrillStrictnessCp] = useState<number | null>(null);
  // Non-committed seed for the start panel's difficulty (play + drill). The panel
  // drafts from this and commits to the store only on Start, so opening/cancelling
  // the popup never mutates the live engineElo (g-fxrm).
  const [seedEngineElo, setSeedEngineElo] = useState(
    () => useGameStore.getState().engineElo,
  );
  // Drill side is independent of normal-play's store playerColorChoice (which
  // also feeds normal-game random); drill never offers Random.
  const [drillPlayerColor, setDrillPlayerColor] = useState<"white" | "black">("white");
  const [openingFamilies, setOpeningFamilies] = useState<Array<{ family_name: string; roots: OpeningRootItem[] }> | null>(null);
  const [isLoadingOpenings, setIsLoadingOpenings] = useState(false);
  const [drillRecovery, setDrillRecovery] = useState<DrillRecovery | null>(null);
  // The drill root confirmation barrier, owned by useGameStore so it outlives a
  // remount the way the board it is about does (see the field's comment). NON-NULL
  // ⇒ engaged, covering both the in-flight and the failed case: a root-reaching
  // move has been applied but the backend has not confirmed it, so the drill is
  // NOT root-reached and no further gameplay may proceed.
  const drillOpponentExpired = useGameStore((s) => s.drillOpponentExpired);
  const stopExpiredDrill = useCallback((requestSessionId: string) => {
    useGameStore.getState().markDrillOpponentExpired(requestSessionId);
    setDrillRecovery(null);
    setEngineMessage("This drill has expired. Start a new drill or abandon this one.");
  }, [setEngineMessage]);
  useEffect(() => {
    if (drillOpponentExpired) {
      setEngineMessage("This drill has expired. Start a new drill or abandon this one.");
    }
  }, [drillOpponentExpired, setEngineMessage]);
  const rootConfirm = useGameStore((s) => s.drillRootConfirm);
  const setRootConfirmBarrier = useGameStore((s) => s.setDrillRootConfirm);
  // Its player-arrival counterpart: the applied move whose route-check has not
  // settled. Durable for the same reasons — see the store field's comment.
  const pendingRouteMove = useGameStore((s) => s.drillPendingRouteMove);
  const setPendingRouteMove = useGameStore((s) => s.setDrillPendingRouteMove);
  const pendingDrillSetupRef = useRef<{ openingKey: string; playerColor: string; line?: string[] | null; routeMode?: DrillSelection["routeMode"] } | null>(null);
  // Set when handleAgainSettings seeds the setup panel from live store state, so
  // the localStorage prefill effect doesn't clobber the exact store values.
  const skipStickyPrefillRef = useRef(false);
  const navColorRef = useRef(false);
  const drillOpeningKey = useGameStore((s) => s.drillOpeningKey);
  const drillOpeningName = useGameStore((s) => s.drillOpeningName);
  const drillAssignment = useGameStore((s) => s.drillAssignment);
  const drillGuides = useGameStore((s) => s.drillGuides);
  const drillState = useGameStore((s) => s.drillState);
  const isStoppedDrill = drillOpeningKey !== null && drillState === "failed";
  const isActiveDrill =
    drillOpeningKey !== null &&
    isGameActive &&
    (drillState === "active" || drillState === "root_reached");
  // A live drill can be replaced without affecting Elo. Converted drills are
  // rated games from the conversion point onward, so they keep the regular
  // live-game guard and cannot open a replacement from an opening card.
  const canStartDrillWhileGameActive =
    drillOpeningKey !== null &&
    drillState !== null &&
    drillState !== "converted" &&
    isGameActive;
  const drillTerminalReason = useGameStore((s) => s.drillTerminalReason);
  const drillRootReachedPly = useGameStore((s) => s.drillRootReachedPly);
  const drillAcceptedPly = useGameStore((s) => s.drillAcceptedPly);
  const drillRecord = useGameStore((s) => s.drillRecord);
  const drillClearStatus = useGameStore((s) => s.drillClearStatus);
  const drillMiss = useGameStore((s) => s.drillMiss);
  const isLeavingDrill = useGameStore((s) => s.isLeavingDrill);
  const isDrillFocusExited = useGameStore((s) => s.isDrillFocusExited);
  const hasReplyTree = useGameStore(
    (s) => s.drillReplyTreeVersion === REPLY_TREE_VERSION,
  );
  const drillFocus = effectiveDrillFocus({ drillAssignment, isDrillFocusExited });
  const drillFocusMove = useMemo(
    () => drillFocus && focusMove(drillFocus),
    [drillFocus],
  );
  const drillAnchorName =
    drillAssignment?.anchor.opening_name ?? drillOpeningName ?? "the opening";
  const drillReview = useDrillReview(sessionId);
  // Set only once the server has ended the drill. From then on it, and not the drill's
  // lifecycle, says what the player is looking at.
  const finishedDrill = isGameActive ? null : (drillReview?.finished ?? null);
  // Next on a cleared drill goes straight to the next one. Its result is shown only if
  // that fails.
  const isReplacingClearedDrill =
    finishedDrill !== null &&
    finishedDrill.terminalReason === null &&
    isStartingGame &&
    drillReview?.tree.status === "idle";
  const stopReason = finishedDrill
    ? finishedDrill.terminalReason
    : drillTerminalReason;
  const drillReply =
    drillAssignment?.target && drillAssignment.route
      ? numberedMove(drillAssignment.route.length, drillAssignment.target.san)
      : null;
  // Past the target it would show the player their next move.
  const drillGuide =
    isActiveDrill && drillState === "active"
      ? remainingGuide(drillGuides, moveHistory, STARTING_FEN)
      : null;
  // Without a schedule, or past the end of the book, no reply is assigned when this is
  // pressed. Past the book Maia3 may still choose a different first reply.
  const nextDrillLabel =
    drillAssignment &&
    drillAssignment.fallback_reason !== "no_book_replies" &&
    drillAssignment.fallback_reason !== "anchor_off_book"
      ? "Next variation"
      : undefined;
  // A converted drill is an ordinary game again.
  const isDrillSession = drillOpeningKey !== null && drillState !== "converted";
  const currentDrillRun = drillRun(
    drillRootReachedPly,
    drillAcceptedPly,
    playerColor,
  );
  const drillBestRun = drillRecord?.bestRun ?? null;
  const drillProgress = useMemo(
    () =>
      drillRootReachedPly === null
        ? null
        : {
            run: currentDrillRun,
            bestRun: drillBestRun,
            isCleared: drillClearStatus === "saved",
          },
    [currentDrillRun, drillBestRun, drillClearStatus, drillRootReachedPly],
  );
  const drillVariations = useGameStore((s) => s.drillVariations);
  const drillClears = useGameStore((s) => s.drillClears);
  const tallyCleared = useDrillTallyStore((s) => s.cleared);
  const tallyFirsts = useDrillTallyStore((s) => s.firsts);
  const challenges = useMemo(
    () =>
      isDrillSession
        ? variationChallenges(
            moveHistory,
            drillRootReachedPly,
            drillAcceptedPly,
            playerColor,
          )
        : [],
    [isDrillSession, moveHistory, drillRootReachedPly, drillAcceptedPly, playerColor],
  );
  const variation = currentVariation(challenges, moveHistory.length);
  const drillRecap = useMemo(() => {
    if (!isDrillSession || drillRootReachedPly === null) return null;
    const arrival = moveHistory[drillRootReachedPly - 1];
    return {
      // Before a clear, the headline is about the miss.
      target:
        drillClearStatus === "saved" && arrival
          ? `${drillOpeningName ?? "Opening"}, ${numberedMove(drillRootReachedPly, arrival.san)}`
          : null,
      runText: drillRunText(currentDrillRun, drillBestRun, "previous best"),
      deeperText: deeperChangesText({
        clears: drillClears,
        challenges,
        variations: drillVariations,
        targetFen: drillOpeningKey,
      }),
      tallyText: drillTallyText(tallyCleared, tallyFirsts),
    };
  }, [
    isDrillSession,
    drillRootReachedPly,
    moveHistory,
    drillClearStatus,
    drillOpeningName,
    currentDrillRun,
    drillBestRun,
    drillClears,
    challenges,
    drillVariations,
    drillOpeningKey,
    tallyCleared,
    tallyFirsts,
  ]);
  // -------------------------------------------------------------------

  // Recording/SRS decision state (blunderRecorded, contextMap, pendingSrsMap,
  // frontier, committedDecisionIndex) now lives on the coordinator-owned
  // DecisionOwner (g-2m0p), not on React refs.
  const moveMessagesRef = useRef<Map<number, MoveMessage[]>>(new Map());
  const [moveMessagesVersion, setMoveMessagesVersion] = useState(0);
  const previousOpponentPresentationKindRef =
    useRef<OpponentPresentation["kind"] | null>(null);
  // Guards the opening opponent-move effect against re-entrancy: the effect is
  // async (backend round-trip) and its guard conditions stay true during the
  // await, so volatile deps re-running it would fire a second concurrent
  // request and apply an illegal move on an already-moved board.
  const openingOpponentMoveInFlightRef = useRef(false);
  const handleGameEndRef = useRef<() => Promise<void>>(async () => {});
  const blunderBoardTimerRefs = useRef<ReturnType<typeof setTimeout>[]>([]);
  const handleGameEndStable = useCallback(
    () => handleGameEndRef.current(),
    [],
  );

  const displayedFen = useMemo(() => {
    if (viewIndex === null) {
      return fen; // Live position
    }
    if (viewIndex === -1) {
      return STARTING_FEN; // Starting position
    }
    return moveHistory[viewIndex]?.fen ?? fen;
  }, [viewIndex, fen, moveHistory]);
  const handleCopyPosition = useCallback(() => {
    const clipboard = navigator.clipboard;
    if (!clipboard) {
      console.error("[Clipboard] Clipboard API is unavailable");
      showCopyPositionNotice("error");
      return;
    }
    void (async () => {
      try {
        await clipboard.writeText(displayedFen);
        showCopyPositionNotice("success");
      } catch (error) {
        console.error("[Clipboard] Failed to copy position FEN:", error);
        showCopyPositionNotice("error");
      }
    })();
  }, [displayedFen, showCopyPositionNotice]);
  const displayedIndex = useMemo(() => {
    if (viewIndex === null) {
      return moveHistory.length - 1;
    }
    return viewIndex;
  }, [moveHistory.length, viewIndex]);
  const displayedIndexRef = useRef(displayedIndex);
  displayedIndexRef.current = displayedIndex;
  const isBlunderBoardOverrideActive = blunderAlert !== null || drillFailInfo !== null;

  const clearBlunderBoardOverride = useCallback(() => {
    for (const timer of blunderBoardTimerRefs.current) {
      clearTimeout(timer);
    }
    blunderBoardTimerRefs.current = [];
  }, []);

  const lastMoveSquares = useMemo((): Record<string, React.CSSProperties> => {
    return deriveLastMoveSquares(moveHistory, viewIndex);
  }, [moveHistory, viewIndex]);

  // Compute arrows from review fail modal or blunder alert
  const blunderArrows = useMemo(() => {
    return deriveBlunderArrows(reviewFailModal, blunderAlert, drillFailInfo);
  }, [reviewFailModal, blunderAlert, drillFailInfo]);

  // Live opening-lineage hierarchy (broadest -> deepest), driven from the active
  // session. Local moves fetch immediately, then each fulfilled incremental
  // upload changes a coordinator-owned revision so enrichment is causally
  // ordered after durability instead of guessed with timers. The terminal flag
  // remains independent because final_full uploads do not use that channel.
  const uploadCommitRevision = useSessionUploadCommitRevision(
    coordinator,
    sessionId,
  );
  useOpeningBoundaryDelta(
    coordinator,
    sessionId,
    isDrillMode,
    liveOpeningPlyCount,
  );

  // Post-game accuracy for the banner (g-frlfp). Regular games only: drills take
  // an earlier banner branch and get no stat stack, so there is nothing to fetch
  // for them. Bounded polling lives in the hook; this only says WHEN it applies.
  const { accuracy: postGameAccuracy, status: postGameAccuracyStatus } =
    useSessionAccuracy(
      sessionId,
      showPostGamePrompt && gameResult !== null && !drillOpeningKey,
    );
  const openingLineageRefetchKey = JSON.stringify([
    moveHistory.length,
    openingDeltaRefetchClaimRef.current.claimed,
    uploadCommitRevision,
  ]);
  const {
    lineage: openingLineageFromServer,
    playerColor: openingLineagePlayerColor,
    startPly: openingLineageServerStartPly,
    scoreStatus: openingScoreStatus,
  } = useSessionOpenings(sessionId, {
    // A tuple-shaped primitive keeps independent invalidators collision-free:
    // a revert can shrink move count while an upload revision rises, and those
    // opposite changes must not cancel as they could under arithmetic addition.
    refetchKey: openingLineageRefetchKey,
  });

  // Display lineage: derived from LOCAL move history so a card renders on the
  // same tick as the move that crossed its root, with the server response
  // merged in for scores only (g-a5v3). Gating display on the server response
  // made cards appear seconds late — it is not causally ordered with the move.
  const {
    lineage: openingLineage,
    startPly: openingLineageLocalStartPly,
    pendingScoreIndices: openingLineagePendingScoreIndices,
  } = useLiveOpeningLineage(
    moveHistory,
    openingLineageFromServer,
    sessionId,
  );

  // Prefer the server's authoritative start ply once it has answered; the local
  // derivation covers the window before that (and matches it in every case we
  // can construct — see useLiveOpeningLineage.test.ts).
  const openingLineageStartPly =
    openingLineageFromServer.length > 0
      ? openingLineageServerStartPly
      : openingLineageLocalStartPly;

  // Whether the user can make moves (must be viewing live position)
  const isViewingLive = viewIndex === null;

  // During a LIVE game, washes the board when the user is reviewing a past move
  // (navigated back, or a blunder/drill-fail jumped backward). Uses displayedIndex
  // (latest normalized to last ply) rather than `viewIndex !== null` so a non-null
  // latest index — e.g. a graph click on the rightmost point — does NOT wash.
  const isReviewingPast = isGameActive && displayedIndex < moveHistory.length - 1;

  // Nonce bumped on a board interaction (click OR drag) while reviewing a past
  // move, so BoardStage can shake the board (g-1y68 A3). A monotonic counter
  // re-arms the shake on every attempt even when the reviewing state itself
  // hasn't changed.
  const [reviewNudge, setReviewNudge] = useState(0);
  const triggerReviewShake = useCallback(() => {
    setReviewNudge((n) => n + 1);
  }, []);

  const isPlayerMoveIndex = useCallback(
    (index: number) => {
      if (index < 0) return false;
      const isWhiteMove = index % 2 === 0;
      return playerColor === "white" ? isWhiteMove : !isWhiteMove;
    },
    [playerColor],
  );

  const clearMoveHighlights = useCallback(() => {
    setSelectedSquare(null);
    setOptionSquares({});
  }, []);

  const handleNavigate = useCallback(
    (index: number | null) => {
      if (isRevertPendingRef.current) {
        return;
      }
      setViewIndex(index);
      setReviewFailModal(null);
      setSrsFailTrigger(null);
      setDrillFailInfo(null);
      if (pendingPromotion) {
        setPendingPromotion(null);
        clearMoveHighlights();
      }

      // Re-show blunder alert when clicking on a player's blunder move
      if (index !== null && index >= 0) {
        const { analysisMap } = analysisStore.getState();
        const history = useGameStore.getState().moveHistory;
        const analysis = analysisMap.get(index);
        if (
          analysis?.blunder &&
          analysis.delta !== null &&
          isPlayerMoveIndex(index)
        ) {
          const moveSan = history[index]?.san ?? analysis.move;
          setBlunderAlert(
            buildBlunderAlert({
              moveHistory: history,
              moveIndex: index,
              moveSan,
              moveUci: analysis.move,
              bestMoveUci: analysis.bestMove,
              delta: analysis.delta,
            }),
          );
          return;
        }
      }

      // Clear blunder alert when navigating to a non-blunder move
      clearBlunderBoardOverride();
      setBlunderAlert(null);
    },
    [analysisStore, clearBlunderBoardOverride, clearMoveHighlights, isPlayerMoveIndex, pendingPromotion, setViewIndex],
  );

  // Return-to-live for the floating board pill (g-1y68 A1) — the same path the
  // move list's ⟩⟩ button uses. Firing it nulls viewIndex, which flips
  // isReviewingPast false and unmounts every reviewing cue in one commit.
  const handleReturnToLive = useCallback(() => {
    handleNavigate(null);
  }, [handleNavigate]);

  const getMoveOptions = useCallback(
    (square: string): boolean => {
      if (!isSquare(square)) {
        return false;
      }

      const moves = chess.moves({ square, verbose: true });
      if (moves.length === 0) {
        return false;
      }

      const sourcePiece = chess.get(square);
      const newSquares: Record<string, React.CSSProperties> = {};
      for (const move of moves) {
        const target = chess.get(move.to);
        const isCapture =
          sourcePiece != null &&
          target != null &&
          target.color !== sourcePiece.color;
        newSquares[move.to] = {
          background: isCapture
            ? "rgba(255, 0, 0, 0.4)"
            : "radial-gradient(circle, rgba(0,0,0,.1) 25%, transparent 25%)",
          borderRadius: "50%",
        };
      }

      newSquares[square] = {
        background: "rgba(255, 255, 0, 0.4)",
      };

      setOptionSquares(newSquares);
      return true;
    },
    [chess],
  );

  const isPlayersTurn = chess.turn() === (playerColor === "white" ? "w" : "b");
  const moveCount = moveHistory.length;
  const isReviewMomentActive =
    hasReviewTargetAtFen(blunderReviewId, blunderTargetFen, fen) &&
    isGameActive &&
    isPlayersTurn &&
    isViewingLive &&
    !chess.isGameOver();
  const isBoardPromptOpen =
    (showStartOverlay &&
      (!isGameActive || isStoppedDrill || canStartDrillWhileGameActive)) ||
    showRevertWarning ||
    showResignWarning ||
    pendingPromotion !== null ||
    blunderAlert !== null;
  const blocksStreakToast =
    isBoardPromptOpen ||
    isReviewMomentActive ||
    resolvedReview !== null ||
    showRehookToast;
  // Ghost review notices are left out: they stay on the board, away from the strip, and
  // resolvedReview would hold back a clear earned by answering one.
  const isCardOrSpotlightUp = endGameFanfare !== null || srsFailTrigger !== null;
  const isClearNoticeShown =
    clearNotice !== null && !isBoardPromptOpen && !isCardOrSpotlightUp;
  const isBestToastShown =
    newBestRun !== null &&
    clearNotice === null &&
    isActiveDrill &&
    !blocksStreakToast &&
    !isCardOrSpotlightUp;
  // The run may have grown since. A takeback shortens it, but not the best.
  const announcedBest =
    newBestRun === null ? null : Math.max(newBestRun, currentDrillRun);

  const statusText = deriveStatusText(chess);

  const appendMoveMessage = useCallback(
    (moveIndex: number, msg: MoveMessage) => {
      const map = moveMessagesRef.current;
      const existing = map.get(moveIndex);
      if (existing) {
        existing.push(msg);
      } else {
        map.set(moveIndex, [msg]);
      }
      setMoveMessagesVersion((v) => v + 1);
    },
    [],
  );

  // Build a stable snapshot for passing to ConnectedMoveList.
  // Preserves per-index array references when that index's messages haven't changed,
  // so MoveRow memoization can skip unchanged rows.
  // Invariant: appendMoveMessage only pushes (never edits in place at constant length).
  // A future "replace message" path would need to invalidate differently.
  const prevMoveMessagesSnapshotRef = useRef<ReadonlyMap<number, MoveMessage[]>>(new Map());

  const moveMessages = useMemo(() => {
    void moveMessagesVersion; // depend on version counter
    const prev = prevMoveMessagesSnapshotRef.current;
    const next = new Map<number, MoveMessage[]>();
    for (const [moveIndex, messages] of moveMessagesRef.current) {
      const prevArr = prev.get(moveIndex);
      if (prevArr && prevArr.length === messages.length) {
        // No new messages appended — reuse previous array reference
        next.set(moveIndex, prevArr);
      } else {
        next.set(moveIndex, [...messages]);
      }
    }
    const result = next as ReadonlyMap<number, MoveMessage[]>;
    prevMoveMessagesSnapshotRef.current = result;
    return result;
  }, [moveMessagesVersion]);

  const opponentColor = playerColor === "white" ? "black" : "white";

  /**
   * Confirm an applied root-reaching move against the position the backend
   * recorded, and transition the drill only if it agrees.
   *
   * Serving a route move is no longer a transition — the drill becomes
   * root_reached here, or not at all. Every exit path re-checks
   * `isStillCurrentRootConfirm` because this awaits a network round trip that a
   * revert, an abandon, or a new game can outlive.
   */
  const confirmDrillRoot = useCallback(
    async (request: DrillRootConfirmRequest): Promise<boolean> => {
      if (useGameStore.getState().drillOpponentExpired) return false;
      // A fresh object per attempt, so its REFERENCE is this attempt's ownership
      // token for the barrier. Retry and the remount resume both re-submit the
      // same `request`, so an attempt must never treat the request's own identity
      // as proof of ownership.
      const claim: DrillRootConfirmRequest = { ...request };
      // Synchronous, before any await: the barrier must be engaged by the time
      // this function yields, or a drop between the serve and the first await
      // would slip through applyPlayerMove's guard.
      setRootConfirmBarrier(claim);
      // Clearing here is what makes every attempt look the same, retries
      // included. Left set, a retry would keep the Retry button mounted for the
      // whole second request and invite a concurrent confirmation on top of the
      // in-flight one. In flight ⇒ no recovery ⇒ Abandon only.
      setDrillRecovery((current) =>
        current?.kind === "root-confirm" ? null : current,
      );
      setEngineMessage("Confirming the opening root…");

      // Attempt ownership, checked before ANY write on a late response. A
      // confirmation can outlive an abandon, and the drill that replaces it can
      // engage a barrier of its own; without this check the older attempt would
      // settle stale and clear the NEWER attempt's barrier, re-enabling the board
      // while that confirmation is still unresolved. An attempt that no longer
      // owns the barrier is discarded whole — including a successful answer,
      // which the owning attempt will obtain for itself.
      const ownsBarrier = () =>
        useGameStore.getState().drillRootConfirm === claim;

      // Identity, not shape. Session id + history length + "not reverting" all
      // still match after abandoning the drill, and after replaying a DIFFERENT
      // branch back to the same ply — a late response would then stamp
      // root_reached onto an abandoned or non-root position.
      const isStillCurrentRootConfirm = () => {
        const current = useGameStore.getState();
        return (
          current.sessionId === request.sessionId &&
          !current.drillOpponentExpired &&
          current.isGameActive &&
          current.drillOpeningKey !== null &&
          current.drillState === "active" &&
          current.moveHistory.length === request.ply &&
          current.moveHistory[request.ply - 1]?.uci === request.uci &&
          chess.fen() === request.fen &&
          !isRevertPendingRef.current
        );
      };

      try {
        const route = await checkDrillRoute(
          request.sessionId,
          {
            current_fen: request.fen,
            current_ply: request.ply,
            ...(request.decisionId ? { decision_id: request.decisionId } : {}),
          },
          { signal: AbortSignal.timeout(ROUTE_CHECK_TIMEOUT_MS) },
        );
        if (!ownsBarrier()) {
          return false;
        }
        if (!isStillCurrentRootConfirm()) {
          setRootConfirmBarrier(null);
          return false;
        }
        if (route.status === "root_reached") {
          setRootConfirmBarrier(null);
          useGameStore
            .getState()
            .setDrillRootReachedPly(route.drill_root_reached_ply ?? null);
          useGameStore.getState().setDrillState("root_reached");
          setDrillRecovery(null);
          setEngineMessage("Opening root reached. Drill is live.");
          return true;
        }
        // Anything else is a confirmation the backend would not make. Keep the
        // barrier engaged and offer recovery; the applied board is untouched.
        setDrillRecovery({ kind: "root-confirm", request });
        setEngineMessage(
          "Could not confirm the opening root. Try again or abandon the drill.",
        );
        return false;
      } catch (error) {
        if (!ownsBarrier()) {
          return false;
        }
        if (!isStillCurrentRootConfirm()) {
          setRootConfirmBarrier(null);
          return false;
        }
        if (isOpponentSessionExpired(error)) {
          stopExpiredDrill(request.sessionId);
          return false;
        }
        setDrillRecovery({ kind: "root-confirm", request });
        setEngineMessage(
          error instanceof Error && error.name === "TimeoutError"
            ? "Confirming the opening root timed out. Try again or abandon the drill."
            : "Could not confirm the opening root. Try again or abandon the drill.",
        );
        return false;
      }
    },
    [chess, setEngineMessage, setRootConfirmBarrier, stopExpiredDrill],
  );

  const isDrillRootConfirmPending = useCallback(
    () => useGameStore.getState().drillRootConfirm !== null,
    [],
  );

  // The barrier's invariant: it may only be engaged while the exact position it is
  // about is still on the board. This clears it on revert, new game, reset and
  // resign without any of those paths having to know it exists. A late response
  // that arrives afterwards is separately rejected by isStillCurrentRootConfirm.
  useEffect(() => {
    if (rootConfirm && (!isGameActive || moveHistory.length !== rootConfirm.ply)) {
      setRootConfirmBarrier(null);
      setDrillRecovery((current) =>
        current?.kind === "root-confirm" ? null : current,
      );
    }
  }, [isGameActive, moveHistory.length, rootConfirm, setRootConfirmBarrier]);

  // The same invariant for the player-arrival confirmation: a pending route move is
  // only pending while that exact move is still live history. A revert-and-replace
  // must drop it, or the Retry it keeps mounted would submit a proof for a move no
  // longer on the board — which the backend can prove and stamp regardless.
  useEffect(() => {
    if (
      pendingRouteMove &&
      (!isGameActive ||
        moveHistory[pendingRouteMove.moveIndex]?.uci !== pendingRouteMove.moveUci)
    ) {
      setPendingRouteMove(null);
      setDrillRecovery((current) =>
        current?.kind === "player-route" ? null : current,
      );
    }
  }, [isGameActive, moveHistory, pendingRouteMove, setPendingRouteMove]);

  const { applyPlayerMove, handleDrop, applyEngineMove, applyGhostMove } =
    useChessGameController({
      chess,
      blunderReviewId,
      blunderReviewSrs,
      blunderTargetFen,
      decisionOwner: coordinator.decisionOwner,
      markSkipped,
      setEngineMessage,
      setBlunderAlert,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setShowGhostInfo,
      resolvedReview,
      setResolvedReview,
      analyzeMove,
      evaluatePosition,
      handleGameEnd: handleGameEndStable,
      clearMoveHighlights,
      clearBlunderBoardOverride,
      confirmDrillRoot,
      isDrillRootConfirmPending,
    });

  const {
    opponentPresentation,
    isLocalFallback,
    applyOpponentMove,
    resetPresentation: resetOpponentPresentation,
  } = useOpponentMove({
    sessionId,
    canApplyResult: (requestSessionId, requestFen) => {
      const store = useGameStore.getState();
      // Callers must pass the exact live chess.fen(); normalized/store FENs can fail the pre-dispatch guard.
      return (
        store.isGameActive &&
        !store.drillOpponentExpired &&
        (requestFen === undefined || chess.fen() === requestFen) &&
        store.sessionId === requestSessionId &&
        store.drillState !== "failed" &&
        !isRevertPendingRef.current &&
        // An unconfirmed root is not a root: no opponent move may be applied on
        // top of a position the drill has not yet been proven to have reached.
        store.drillRootConfirm === null
      );
    },
    onApplyBackendMove: async (...args) => {
      if (!useGameStore.getState().isGameActive) {
        return { committed: false, reason: "inactive" };
      }
      if (isRevertPendingRef.current) {
        return { committed: false, reason: "revert_pending" };
      }
      return applyGhostMove(...args);
    },
    onApplyLocalFallback: async (onCommitted) => {
      if (!useGameStore.getState().isGameActive) {
        return { committed: false, reason: "inactive" };
      }
      if (isRevertPendingRef.current) {
        return { committed: false, reason: "revert_pending" };
      }
      return applyEngineMove(onCommitted);
    },
    shouldUseLocalFallback: () => {
      const store = useGameStore.getState();
      return !(store.drillOpeningKey && (store.drillState === "active" || store.drillState === "root_reached"));
    },
    onBackendFailure: async (error) => {
      const store = useGameStore.getState();
      if (isOpponentSessionExpired(error) && store.sessionId) {
        stopExpiredDrill(store.sessionId);
        return;
      }
      if (store.drillOpeningKey && store.drillState === "root_reached") {
        setDrillRecovery({
          kind: "opponent",
          fen: chess.fen(),
          uciHistory: store.moveHistory.map((move) => move.uci),
        });
        setEngineMessage("Opponent move is unavailable. Try again or abandon the drill.");
        return;
      }
      setEngineMessage("Drill steering is unavailable. Try again or abandon the drill.");
    },
  });

  useEffect(() => {
    setShowGhostInfo(false);
  }, [opponentPresentation]);

  // The rehook signal is pre-gated here so useBoardNotice only sees a rising
  // edge it should surface (mirrors the old warning-stack guard).
  const showRehookNotice =
    isGameActive &&
    opponentPresentation.kind === "targeted_ghost" &&
    showRehookToast;
  const boardNotice = useBoardNotice({
    isReviewMomentActive,
    resolvedReview,
    showRehookNotice,
    isLocalFallback: isGameActive && isLocalFallback,
    isViewingLive,
  });

  const checkPostPlayerDrillRoute = useCallback(
    async (result: Extract<PlayerMoveApplyResult, { applied: true }>) => {
      const store = useGameStore.getState();
      if (store.drillOpponentExpired) return false;
      if (!store.sessionId || !store.drillOpeningKey || store.drillState !== "active") {
        return true;
      }
      const requestSessionId = store.sessionId;
      // Identity, not shape — and the ply this request CLAIMS (`current_ply` below
      // is `uciHistory.length`) must still be the live ply. The played move's uci
      // at its own index is not enough on its own: it still matches after the game
      // moved on past it, which is exactly what a concurrent attempt does when it
      // completes first and appends the opponent's reply.
      const isStillCurrentRouteCheck = () => {
        const current = useGameStore.getState();
        const live = current.moveHistory[result.moveIndex];
        return (
          current.sessionId === requestSessionId &&
          current.isGameActive &&
          !current.drillOpponentExpired &&
          current.moveHistory.length === result.uciHistory.length &&
          live?.uci === result.moveUci &&
          live?.fen === result.fenAfter &&
          current.drillOpeningKey !== null &&
          current.drillState === "active" &&
          !isRevertPendingRef.current
        );
      };

      // Checked BEFORE dispatch, not only after. A retry re-submits a move the
      // player may since have reverted and replaced, and AT the root the backend
      // would replay `previous_fen` + `played_uci`, prove that arrival, and stamp
      // state and boundary for a move no longer on the board — something no
      // post-await guard can undo. The invariant effect on `drillPendingRouteMove`
      // disarms every retry path that can reach here today, so this is the last
      // line rather than the first: it survives that effect's dependency list or
      // declaration order being changed by someone who does not know about this.
      if (!isStillCurrentRouteCheck()) {
        return false;
      }
      // Durable record of the pending confirmation, cleared on every settled
      // outcome below. It survives a remount so the interrupted continuation can be
      // resumed instead of stranding the drill with the opponent to move.
      store.setDrillPendingRouteMove(result);

      // Attempt ownership, checked before ANY write on a late response — the same
      // whole-response rule the root confirmation uses. `result`'s REFERENCE is this
      // attempt's token: the remount resume and Retry both spread the durable record
      // into a fresh object, so a second attempt for the same move owns a different
      // token. Without this, an attempt whose component unmounted mid-flight still
      // passes every identity field and goes on to request and apply an opponent move
      // through its own dead Chess instance — while the resumed attempt does the same,
      // appending twice to the one shared history. An attempt that no longer owns the
      // record is discarded whole, successful answers included; the owning attempt
      // obtains its own.
      const ownsPending = () =>
        useGameStore.getState().drillPendingRouteMove === result;
      // Unconditional: every call site below is gated on ownsPending() with no await
      // in between, so one ownership rule governs the whole response.
      const releasePending = () =>
        useGameStore.getState().setDrillPendingRouteMove(null);

      try {
        // current_ply is ordinary metadata away from the root; AT the root it is a
        // boundary claim, and this call becomes the confirmation for drills where
        // the PLAYER moves into the root. decision_id is deliberately absent —
        // the backend rejects it on a player arrival and proves the ply from
        // previous_fen + played_uci instead.
        //
        // Bounded for the same reason the opponent-arrival confirmation is: the
        // drill cannot advance until this settles, and the Retry that re-enters
        // here drops the recovery banner for the duration. Unbounded, a request
        // that never settles would strand the committed move with no message and
        // no way out.
        const route = await checkDrillRoute(
          requestSessionId,
          {
            current_fen: result.fenAfter,
            previous_fen: result.fenBefore,
            played_uci: result.moveUci,
            current_ply: result.uciHistory.length,
          },
          { signal: AbortSignal.timeout(ROUTE_CHECK_TIMEOUT_MS) },
        );
        if (!ownsPending()) {
          return false;
        }
        releasePending();
        if (!isStillCurrentRouteCheck()) {
          return false;
        }
        if (route.status === "failed") {
          setDrillRecovery(null);
          const reason = route.failure?.reason ?? null;
          useGameStore.getState().setDrillState("failed");
          useGameStore.getState().setDrillTerminalReason(reason);
          // No opening-score delta on an off-route fail: route-check is a
          // speculative per-move call, so we can't run the full-history upload
          // barrier before the backend reads session_moves, and going off-route
          // means the target opening was never reached. Clear any prior value so
          // DrillStopActions shows no (stale) delta.
          useGameStore.getState().clearOpeningDelta();
          drillFailedMoveIndexRef.current = result.moveIndex;
          setEngineMessage(drillStopEngineMessage(reason));
          // Preserve the durable drill failure, but do not briefly replace an
          // already-terminal board with its automatic correction presentation.
          // A drill-failing move that also mates records no gameResult, so there
          // is no game-end fanfare to defer to; with no rewind and no arrows it
          // is the stop that is hardest to spot, so it gets the card.
          if (chess.isGameOver()) {
            triggerDrillStopFanfare(reason);
            return false;
          }
          presentDrillCorrection(
            reason,
            result,
            route.failure?.played_move_uci ?? result.moveUci,
            route.suggestions.map((suggestion) => suggestion.uci),
            route.failure?.correction_fen ?? result.fenBefore,
          );
          return false;
        }
        if (route.status === "root_reached") {
          setDrillFailInfo(null);
          setDrillRecovery(null);
          useGameStore
            .getState()
            .setDrillRootReachedPly(route.drill_root_reached_ply ?? null);
          useGameStore.getState().setDrillState("root_reached");
          setEngineMessage("Opening root reached. Drill is live.");
          return true;
        }
        setDrillFailInfo(null);
        setDrillRecovery(null);
        if (route.guide_sans) {
          useGameStore.getState().addDrillGuide(result.fenAfter, route.guide_sans);
        }
        return true;
      } catch (error) {
        if (!ownsPending()) {
          return false;
        }
        if (!isStillCurrentRouteCheck()) {
          releasePending();
          return false;
        }
        if (isOpponentSessionExpired(error)) {
          stopExpiredDrill(requestSessionId);
          return false;
        }
        // This call can BE a boundary stamp (a player arrival at the root), so a
        // failure must be retryable as itself. Without a recovery the Retry button
        // falls through to applyOpponentMove and the drill advances with the
        // boundary never stamped — the exact outcome the two-phase transition
        // exists to prevent.
        // The pending record deliberately survives — it IS the retryable work.
        setDrillRecovery({ kind: "player-route" });
        const message =
          error instanceof Error && error.name === "TimeoutError"
            ? "Checking the opening route timed out."
            : error instanceof Error
              ? error.message
              : "Failed to check drill route.";
        setEngineMessage(`${message} Try again or abandon the drill.`);
        return false;
      }
    },
    [
      chess,
      presentDrillCorrection,
      setEngineMessage,
      stopExpiredDrill,
      triggerDrillStopFanfare,
    ],
  );

  const {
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
    uploadFullMoveHistoryBeforeEnd,
  } = useChessGameLifecycle({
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
    clearReviewedDrillReturn: () => setIsReviewedDrillReturn(false),
    onGameFinished: triggerEndGameFanfare,
    describeDrillDeparture: () => ({
      correction: drillCorrection,
      failedMoveIndex: drillFailedMoveIndexRef.current,
    }),
  });

  // "Analyze" drill-end action (g-a406): snapshot the just-played drill while
  // ChessGame + AnalysisEffects are still mounted, flush blunder/SRS/evidence
  // side effects BEFORE navigation, abandon the drill (unrated, hidden), then
  // open the ephemeral /drill-analysis surface. No conversion, rating, or
  // history entry is created.
  const handleAnalyzeDrill = useCallback(async () => {
    if (isPreparingAnalysisRef.current) {
      return;
    }
    isPreparingAnalysisRef.current = true;
    setIsPreparingAnalysis(true);
    setAnalyzeError(null);
    // Pin the session this Analyze refers to. If the user starts a new drill
    // mid-preparation, every awaited step bails out before snapshotting or
    // abandoning the wrong session.
    const originalSessionId = useGameStore.getState().sessionId;
    const isStillOriginalSession = () =>
      useGameStore.getState().sessionId === originalSessionId;
    try {
      const failedMoveIndex = drillFailedMoveIndexRef.current;
      let warning: string | null = null;

      // Targeted barrier: only the off-route failed move may still be pending.
      if (
        failedMoveIndex !== null &&
        !analysisStore.getState().analysisMap.has(failedMoveIndex)
      ) {
        try {
          await coordinator.waitForAnalysis(failedMoveIndex);
          // Recording is coordinator-owned (g-2m0p) and runs regardless of
          // AnalysisEffects mount, but yield a frame so the resolved outcome's
          // synchronous recording decision + outbox enqueue lands before navigation.
          await new Promise((resolve) =>
            requestAnimationFrame(() => resolve(null)),
          );
        } catch {
          warning = PARTIAL_REVIEW_WARNING;
        }
        if (!isStillOriginalSession()) return;
      }

      // Flush normal evidence uploads before unmounting AnalysisEffects.
      await coordinator.flushPendingUploads().catch((err) =>
        console.error("[Drill] flushPendingUploads failed:", err),
      );
      if (!isStillOriginalSession()) return;

      // Finalize the stopped drill: unrated, hidden, game inactive. If the
      // backend abandon fails, abandonStoppedDrill throws — keep the drill
      // active locally (do not clear/navigate) so cleanup can be retried.
      try {
        await abandonStoppedDrill();
      } catch (err) {
        console.error("[Drill] abandonStoppedDrill failed:", err);
        setAnalyzeError("Couldn't end the drill. Try Analyze again.");
        return;
      }
      if (!isStillOriginalSession()) return;

      const store = useGameStore.getState();
      // Bind the snapshot to the exact drill session it describes. The session
      // is still present in the store post-abandon (only isGameActive/drillState
      // changed), so this is the identity used to validate a later return.
      if (!store.sessionId) return;
      const snapshot = buildDrillAnalysisSnapshot(
        store.moveHistory,
        analysisStore.getState().analysisMap,
        STARTING_FEN,
        playerColor,
        failedMoveIndex,
        store.sessionId,
      );
      useDrillAnalysisStore.getState().setSnapshot({ ...snapshot, warning });

      // Let the live analysis session idle-shut down; snapshot is already copied.
      coordinator.clearSession();

      navigate("/drill-analysis");
    } finally {
      isPreparingAnalysisRef.current = false;
      setIsPreparingAnalysis(false);
    }
  }, [
    abandonStoppedDrill,
    analysisStore,
    coordinator,
    navigate,
    playerColor,
  ]);

  useEffect(() => {
    handleGameEndRef.current = handleGameEnd;
  }, [handleGameEnd]);

  useEffect(() => {
    const unsubscribe = analysisStore.subscribe((state, previous) => {
      if (state.analysisMap !== previous.analysisMap) {
        setAnalysisMapSnapshot(state.analysisMap);
      }
    });
    return unsubscribe;
  }, [analysisStore]);

  useEffect(() => {
    let cancelled = false;
    void getStatsAchievements()
      .then((achievements) => {
        if (cancelled) return;
        const nextBest = achievements.perfect_streak.personal_best;
        perfectStreakRecordBaselineRef.current = nextBest;
        perfectStreakPersonalBestRef.current = Math.max(
          perfectStreakPersonalBestRef.current,
          nextBest,
        );
        setPerfectStreak((current) => ({
          ...current,
          personalBest: Math.max(current.personalBest, nextBest),
        }));
        setIsPerfectStreakBaselineLoaded(true);
      })
      .catch(() => {
        // The live streak remains useful even if the all-time best is unavailable.
      });

    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    // Drills count good moves instead, so their moves never reach the streak or its
    // record.
    if (moveHistory.length === 0 || isDrillSession) {
      previousPerfectStreakRef.current = null;
      celebratedPerfectStreakKeysRef.current = new Set();
      setStreakToast(null);
      setPerfectStreak((current) => ({
        current: 0,
        bestInHistory: 0,
        personalBest: Math.max(
          current.personalBest,
          perfectStreakPersonalBestRef.current,
        ),
      }));
      return;
    }

    const result = derivePerfectStreak({
      moveHistory,
      analysisMap: analysisMapSnapshot,
      playerColor,
      previousPersonalBest: perfectStreakPersonalBestRef.current,
      recordPersonalBest: isPerfectStreakBaselineLoaded
        ? perfectStreakRecordBaselineRef.current
        : null,
      previousState: previousPerfectStreakRef.current,
      celebratedEventKeys: celebratedPerfectStreakKeysRef.current,
    });

    previousPerfectStreakRef.current = {
      current: result.current,
      bestInHistory: result.bestInHistory,
      personalBest: result.personalBest,
      recordPersonalBest: isPerfectStreakBaselineLoaded
        ? perfectStreakRecordBaselineRef.current
        : null,
    };
    perfectStreakPersonalBestRef.current = result.personalBest;
    setPerfectStreak((current) =>
      current.current === result.current &&
      current.bestInHistory === result.bestInHistory &&
      current.personalBest === result.personalBest
        ? current
        : {
            current: result.current,
            bestInHistory: result.bestInHistory,
            personalBest: result.personalBest,
          },
    );

    if (result.event) {
      celebratedPerfectStreakKeysRef.current.add(result.event.key);
      if (
        !blocksStreakToast &&
        (result.event.type === "record" || result.event.streak >= 5)
      ) {
        setStreakToast(result.event);
      }
    }
  }, [
    analysisMapSnapshot,
    blocksStreakToast,
    isDrillSession,
    isPerfectStreakBaselineLoaded,
    moveHistory,
    playerColor,
  ]);

  // Sync coordinator with existing active session on mount (e.g., after refresh)
  useEffect(() => {
    const {
      sessionId: sid,
      isGameActive: active,
      moveLineRevision,
    } = useGameStore.getState();
    if (sid && active && coordinator.sessionId !== sid) {
      coordinator.startSession(sid, moveLineRevision);
    }
  }, [coordinator]);

  // ---- Drill effects ------------------------------------------------
  // Consume the one-shot "return from drill analysis" marker so a refresh/back
  // can't re-trigger it. This only clears the router input — isReviewedDrillReturn
  // was already decided synchronously on mount and is NOT recomputed here.
  useEffect(() => {
    const marker = (location.state as ReturnFromDrillAnalysisMarker | null)
      ?.returnFromDrillAnalysis;
    if (!marker) return;
    navigate(location.pathname, { replace: true, state: null });
  }, [location.state, navigate, location.pathname]);

  const incomingDrillSetup = (location.state as { drillSetup?: DrillSetupNavigation } | null)?.drillSetup;
  const incomingDrillSelection = useMemo(
    () => navigationDrillSelection(incomingDrillSetup), [incomingDrillSetup],
  );
  // Complete navigation seeds take priority even in the effect commit before
  // their queued state update becomes visible to sticky/pending effects.
  useEffect(() => {
    if (!incomingDrillSetup) return;
    setIsDrillMode(true);
    setDrillSelectionEpoch((epoch) => epoch + 1);
    if (incomingDrillSelection) {
      setDrillSelection(incomingDrillSelection);
      setDrillPlayerColor(incomingDrillSetup.playerColor === "black" ? "black" : "white");
      navColorRef.current = true;
      pendingDrillSetupRef.current = null;
    } else {
      setDrillSelection(null);
      // An explicit opening key or a legacy FEN-only target resolves through
      // the registered roots. A rejected tree route leaves the selection unset
      // and must not let sticky prefs restore automatic guidance instead.
      const pendingKey = pendingNavigationOpeningKey(incomingDrillSetup);
      if (pendingKey) {
        pendingDrillSetupRef.current = {
          openingKey: pendingKey,
          playerColor: incomingDrillSetup.playerColor,
        };
      } else {
        pendingDrillSetupRef.current = null;
        skipStickyPrefillRef.current = true;
      }
    }

    setShowStartOverlay(true);

    navigate(location.pathname, { replace: true, state: null });

  }, [incomingDrillSetup, incomingDrillSelection, navigate, location.pathname]);

  // Fetch opening roots when drill mode active and overlay shown
  useEffect(() => {
    if (!showStartOverlay || !isDrillMode) return;
    let cancelled = false;
    setIsLoadingOpenings(true);
    loadOpeningRootFamilies()
      .then((families) => {
        if (cancelled) return;
        setOpeningFamilies(families);
      })
      .catch(() => {
        if (cancelled) return;
        setOpeningFamilies(null);
        setDrillSelection((current) => isCompleteDrillSelection(current) ? current : null);
      })
      .finally(() => {
        if (cancelled) return;
        setIsLoadingOpenings(false);
      });
    return () => { cancelled = true; };
  }, [showStartOverlay, isDrillMode]);

  // Load sticky drill prefs once per overlay opening; reseeds never reset edits.
  const stickyOverlayOpenRef = useRef(false);
  useEffect(() => {
    const opened = showStartOverlay && !stickyOverlayOpenRef.current;
    stickyOverlayOpenRef.current = showStartOverlay;
    if (!showStartOverlay) return;
    // Consume both one-shot guards even when navigation or a lineage card
    // reseeds an already-open overlay; neither may leak into its next opening.
    const skipNavColor = navColorRef.current;
    const skipStickyPrefill = skipStickyPrefillRef.current;
    navColorRef.current = false;
    skipStickyPrefillRef.current = false;
    if (!opened || incomingDrillSelection) return;
    // handleAgainSettings already seeded the panel from live store state; don't
    // let localStorage clobber those values.
    if (skipStickyPrefill) return;
    try {
      const raw = localStorage.getItem("ghostreplay_drill_prefs");
      if (!raw) return;
      const prefs = JSON.parse(raw);
      // Strictness is never prefilled (g-09mu force-always): the panel opens
      // with no tier selected so the user makes a conscious choice every time.
      // Difficulty is NOT seeded here: it is always a fresh sample near the
      // player's rating (g-ncvm), set by the idle rating fetch / New Game / gear.
      // Loading the stored prefs.engineElo would clobber that sample (g-fxrm).
      if (!skipNavColor) {
        if (prefs.playerColor === "white" || prefs.playerColor === "black") {
          setDrillPlayerColor(prefs.playerColor);
        } else if (prefs.playerColor === "random") {
          // Legacy stored drill pref: coerce dropped "random" to White.
          setDrillPlayerColor("white");
        }
      }
      // Don't seed a registered-root pending setup while an ad-hoc drill is the
      // active selection — its synthetic selection must not be overridden by the
      // roots-match effect.
      const prefsOpeningKey = storedPrefsOpeningKey(prefs);
      if (prefsOpeningKey && !pendingDrillSetupRef.current && !isCompleteDrillSelection(drillSelection)) {
        pendingDrillSetupRef.current = {
          openingKey: prefsOpeningKey,
          playerColor: prefs.playerColor ?? "random",
        };
      }
    } catch {
      // ignore corrupted storage
    }
    // incomingDrillSetup re-runs this while the overlay is already open, so a
    // rejected navigation's skip guard is consumed instead of leaking.
  }, [showStartOverlay, incomingDrillSetup, incomingDrillSelection, drillSelection]);

  // Match pending drill setup after openingFamilies loads
  useEffect(() => {
    if (incomingDrillSelection || isCompleteDrillSelection(drillSelection)) return;
    if (!openingFamilies || !pendingDrillSetupRef.current) return;
    const pendingKey = pendingDrillSetupRef.current.openingKey;
    // Registered keys are canonical 4-field FENs: normalize only the pending key
    // (a legacy 6-field or non-canonical FEN), never each of the many roots.
    const normalizedPendingKey = normalize_fen(pendingKey);
    const opening = openingFamilies
      .flatMap((f) => f.roots)
      .find((r) => r.opening_key === pendingKey || r.opening_key === normalizedPendingKey);
    if (opening) {
      setDrillSelection({ opening, line: pendingDrillSetupRef.current.line ?? null, routeMode: pendingDrillSetupRef.current.routeMode ?? "auto" });
    }
    const color = pendingDrillSetupRef.current.playerColor;
    setDrillPlayerColor(color === "black" ? "black" : "white");
    pendingDrillSetupRef.current = null;
  }, [openingFamilies, drillSelection, incomingDrillSelection, incomingDrillSetup]);
  // -------------------------------------------------------------------

  // Opening-lineage actions on /play (history parity).

  // Board navigation: jump the board to review the opening's position, mirroring
  // /history's handleSelectRoot. `item.moves` is the played SAN prefix up to and
  // INCLUDING the crossing move, so its last index is that move's index in the
  // session's move list (== moveHistory order) — a per-crossing index, so a
  // repeated opening root jumps to ITS crossing, not a first FEN match. Wired
  // during play AND post-game: it only reviews a past position (viewIndex), never
  // disturbing the live game.
  const handleLineageSelectRoot = useCallback(
    (item: OpeningLineageItem) => {
      const idx = item.moves.length - 1;
      if (idx >= 0 && idx < moveHistory.length) {
        handleNavigate(idx);
      }
    },
    [moveHistory, handleNavigate],
  );

  const handleLineageStartDrill = useCallback(
    (item: OpeningLineageItem, line: string[]) => {
      setIsDrillMode(true);
      setDrillSelection(lineageDrillSelection(item, line));
      pendingDrillSetupRef.current = null;
      skipStickyPrefillRef.current = true;
      setDrillPlayerColor(playerColor === "black" ? "black" : "white");
      setShowStartOverlay(true);
    },
    [playerColor],
  );

  const isPostRootMoveStillCurrent = useCallback(
    (
      capturedSessionId: string,
      result: Extract<PlayerMoveApplyResult, { applied: true }>,
    ) => {
      const store = useGameStore.getState();
      return (
        store.sessionId === capturedSessionId &&
        store.moveHistory[result.moveIndex]?.uci === result.moveUci &&
        store.drillState === "root_reached" &&
        !isRevertPendingRef.current
      );
    },
    [],
  );

  const stopPostRootDrillForAccuracy = useCallback(
    async (
      sessionId: string,
      result: Extract<PlayerMoveApplyResult, { applied: true }>,
      { bestMove, lossCp, source, evals }: DrillGrade,
      limitCp: number,
    ) => {
      // Durably upload the full move history before failDrill computes the
      // opening-score delta, so the recompute sees this drill's complete chain
      // (mirrors the natural-end barrier). Bounded; degrades on timeout.
      const [lineRevision] = await Promise.all([
        uploadFullMoveHistoryBeforeEnd(sessionId, "accuracy_fail"),
        settleDrillClear(sessionId),
      ]);
      if (lineRevision === undefined) return;
      const contract = await failDrill(sessionId, "accuracy", lineRevision, {
        acceptedPly: useGameStore.getState().drillAcceptedPly,
        missLossCp: lossCp,
      });
      if (!isPostRootMoveStillCurrent(sessionId, result)) {
        return;
      }
      const store = useGameStore.getState();
      store.setDrillState("failed");
      store.setDrillTerminalReason("accuracy");
      // A cache grade without a loss compared moves, not evals, so the engine may
      // still be working on them. Show the stop now and fill the numbers in later;
      // they never change the verdict.
      const awaitsEvals = evals === null && source === "position" && lossCp === null;
      const miss: DrillMiss = {
        playedSan: parseUciToSan(result.fenBefore, result.moveUci),
        bestSan: bestMove ? parseUciToSan(result.fenBefore, bestMove) : null,
        limitCp,
        evals: awaitsEvals ? "pending" : evals,
      };
      store.setDrillMiss(miss);
      if (awaitsEvals) {
        void coordinator
          .waitForAnalysis(result.moveIndex)
          .then((analysis) =>
            analysis.bestMove === bestMove
              ? drillEvalsFromAnalysis(analysis, result.moveIndex)
              : null,
          )
          .catch(() => null)
          .then((late) => store.settleDrillMissEvals(miss, late));
      }
      store.setTerminalOpeningDelta(
        sessionId,
        contract.opening_score_changes ?? null,
      );
      // Reconcile the warm delta to the provably-fresh value once the background
      // recompute lands (g-fix-end-latency).
      void pollFreshOpeningDelta(sessionId, "drill_accuracy_fail");
      drillFailedMoveIndexRef.current = result.moveIndex;
      setEngineMessage(drillStopEngineMessage("accuracy"));
      setDrillRecovery(null);
      // Preserve the durable accuracy failure without briefly replacing an
      // already-terminal board with its automatic correction presentation. It
      // gets the card for the same reason as the route-check path above.
      if (chess.isGameOver()) {
        triggerDrillStopFanfare("accuracy");
        return;
      }
      presentDrillCorrection(
        "accuracy",
        result,
        result.moveUci,
        // Trusted position best move (or honest worker best move) — never the
        // played move masquerading as best; null yields no suggestion.
        bestMove ? [bestMove] : [],
        result.fenBefore,
      );
    },
    [
      chess,
      coordinator,
      isPostRootMoveStillCurrent,
      presentDrillCorrection,
      uploadFullMoveHistoryBeforeEnd,
      setEngineMessage,
      triggerDrillStopFanfare,
    ],
  );

  const announceBestRun = useCallback((sessionId: string, run: number) => {
    if (
      newBestSessionRef.current === sessionId ||
      endGameFanfareActiveRef.current ||
      clearNoticeRef.current !== null
    ) {
      return;
    }
    newBestSessionRef.current = sessionId;
    setNewBestRun(run);
  }, []);

  // `newBest` is the run when the same move also passed the earlier best. It goes into
  // whichever notice is current, so replacing or ignoring one never loses it.
  const announceFirstClear = useCallback(
    (sessionId: string, clear: FirstClear, newBest: number | null) => {
      if (newBest !== null && newBestSessionRef.current !== sessionId) {
        newBestSessionRef.current = sessionId;
        setNewBestRun(newBest);
      }
      const current = clearNoticeRef.current;
      if (current === null || current.id < clear.id) setClearNotice(clear);
    },
    [setClearNotice],
  );

  // A graded pass after the target: extend the run, and from the third on save what it
  // cleared. The third finishes the line; each later one clears the book reply three
  // moves back. Saves are never awaited here, so the opponent replies as usual.
  const recordAcceptedDrillMove = useCallback(
    (
      sessionId: string,
      result: Extract<PlayerMoveApplyResult, { applied: true }>,
    ) => {
      const store = useGameStore.getState();
      if (store.drillRootReachedPly === null) return;
      const acceptedPly = result.moveIndex + 1;
      store.setDrillAcceptedPly(acceptedPly);
      const run = drillRun(
        store.drillRootReachedPly,
        acceptedPly,
        store.playerColor,
      );
      // Only against an earlier record, and only on the move that passes it.
      const bestRun = store.drillRecord?.bestRun ?? 0;
      const isNewBest = bestRun > 0 && run === bestRun + 1;
      if (run < DRILL_CLEAR_RUN) {
        if (isNewBest) announceBestRun(sessionId, run);
        return;
      }
      const isFinish = run === DRILL_CLEAR_RUN;
      const arrival = store.moveHistory[store.drillRootReachedPly - 1];
      const targetLabel = arrival
        ? numberedMove(store.drillRootReachedPly, arrival.san)
        : null;
      // Read now: a takeback can change the line before the save returns.
      const replyLabel = drillClearLabel(store.moveHistory, acceptedPly);
      drillSaveNonceRef.current += 1;
      const saveId = drillSaveNonceRef.current;
      // The server ignores a repeat, so a move replayed after a takeback is sent again.
      void saveDrillClear(
        sessionId,
        {
          cleared_ply: acceptedPly,
          reply: drillClearReply(store.moveHistory, acceptedPly, STARTING_FEN),
        },
        { isFinish },
      ).then((response) => {
        const current = useGameStore.getState();
        if (
          result.gameOver ||
          current.sessionId !== sessionId ||
          !current.isGameActive ||
          current.drillState !== "root_reached" ||
          current.isLeavingDrill
        ) {
          return;
        }
        const announcement = drillClearAnnouncement(response?.finish, targetLabel);
        if (announcement) {
          triggerDrillClearFanfare(sessionId, announcement, {
            coversNewBest: isNewBest,
          });
        }
        // The card stands in for a new best, so nothing below repeats it.
        const newBest = isNewBest && !announcement ? run : null;
        const variation = response?.variation;
        if (
          replyLabel !== null &&
          variation?.is_new &&
          variation.kind === "first" &&
          variation.position_fen !== current.drillOpeningKey
        ) {
          announceFirstClear(sessionId, { id: saveId, label: replyLabel }, newBest);
        } else if (newBest !== null) {
          announceBestRun(sessionId, newBest);
        }
      });
    },
    [announceBestRun, announceFirstClear, triggerDrillClearFanfare],
  );

  const continueAfterPlayerMove = useCallback(
    async (result: Extract<PlayerMoveApplyResult, { applied: true }>) => {
      const captured = useGameStore.getState();
      const capturedSessionId = captured.sessionId;
      const capturedDrillState = captured.drillState;

      if (!capturedSessionId) {
        if (result.gameOver) {
          await handleGameEnd();
        } else if (!isRevertPendingRef.current) {
          await applyOpponentMove(result.fenAfter, result.uciHistory);
        }
        return;
      }

      if (captured.drillOpeningKey && capturedDrillState === "root_reached") {
        const threshold = resolveStrictnessCp(
          useGameStore.getState().drillStrictnessCp,
          useGameStore.getState().drillStrictness,
        );
        // Drill-truth-first grade (g-position-analysis Phase 6): strictness-0
        // exact-best reads trusted position truth, and threshold grading reads
        // the backend-derived loss — both WITHOUT waiting on the worker when the
        // cache is sufficient. Falls back to the worker (waitForAnalysis) only
        // when no cache loss exists. Rejects only when nothing is scheduled and
        // no settled data exists (-> same recovery path as before).
        let drill: DrillGrade;
        try {
          drill = await coordinator.waitForDrillGrade(
            result.moveIndex,
            result.moveUci,
            threshold,
          );
        } catch (error) {
          if (!isPostRootMoveStillCurrent(capturedSessionId, result)) {
            return;
          }
          setDrillRecovery({ kind: "analysis", result });
          const message =
            error instanceof Error ? error.message : "Move analysis is unavailable.";
          setEngineMessage(`${message}. Try again or abandon the drill.`);
          return;
        }

        if (!isPostRootMoveStillCurrent(capturedSessionId, result)) {
          return;
        }

        // The player is leaving and the line has been uploaded, so this grade can no
        // longer count. Keep it retryable in case the drill could not be ended.
        if (useGameStore.getState().isLeavingDrill) {
          setDrillRecovery({ kind: "analysis", result });
          return;
        }

        // Tri-state grade: a missing/non-finite eval is `unavailable` (NOT a
        // pass) and routes to the same recovery path as a failed analysis fetch
        // so the drill never silently advances on ungraded moves. At 0cp the
        // drill requires the exact best move; above 0cp, the eval-loss boundary
        // passes (failsDrill uses strict `>`).
        if (drill.grade === "unavailable") {
          setDrillRecovery({ kind: "analysis", result });
          setEngineMessage(
            "Move analysis is unavailable. Try again or abandon the drill.",
          );
          return;
        }
        if (drill.grade === "fail") {
          try {
            await stopPostRootDrillForAccuracy(
              capturedSessionId,
              result,
              drill,
              threshold,
            );
          } catch (error) {
            if (!isPostRootMoveStillCurrent(capturedSessionId, result)) {
              return;
            }
            setDrillRecovery({ kind: "analysis", result });
            const message =
              error instanceof Error ? error.message : "Failed to record drill failure.";
            setEngineMessage(`${message}. Try again or abandon the drill.`);
          }
          return;
        }
        recordAcceptedDrillMove(capturedSessionId, result);
      } else if (captured.drillOpeningKey && capturedDrillState === "active") {
        const canContinue = await checkPostPlayerDrillRoute(result);
        if (!canContinue) {
          return;
        }
      }

      if (result.gameOver) {
        await handleGameEnd();
      } else if (!isRevertPendingRef.current) {
        setDrillRecovery(null);
        await applyOpponentMove(result.fenAfter, result.uciHistory);
      }
    },
    [
      applyOpponentMove,
      checkPostPlayerDrillRoute,
      coordinator,
      handleGameEnd,
      isPostRootMoveStillCurrent,
      recordAcceptedDrillMove,
      stopPostRootDrillForAccuracy,
      setEngineMessage,
    ],
  );

  // Remount resume. Both pending confirmations survive navigation, but the requests
  // that issued them do not — their promises belonged to the unmounted component,
  // and so did the recovery message and the Retry button. Re-issue once per mount so
  // a returning player finds the drill moving again instead of a board frozen behind
  // a barrier, or a pre-root drill stranded with the opponent to move and nothing
  // left to drive it. Declared after both invariant effects above, whose synchronous
  // store writes have already dropped records the current board no longer matches.
  //
  // Only the pre-root route-check is resumed here: post-root, the pending work is a
  // local analysis grade with its own recovery, and re-running it on every mount
  // would raise a banner on an ordinary route round trip.
  const didResumeDrillWorkRef = useRef(false);
  useEffect(() => {
    if (didResumeDrillWorkRef.current) return;
    didResumeDrillWorkRef.current = true;
    const store = useGameStore.getState();
    if (store.drillOpponentExpired) return;
    if (store.drillRootConfirm) {
      void confirmDrillRoot(store.drillRootConfirm);
      return;
    }
    if (store.drillPendingRouteMove && store.drillState === "active") {
      void continueAfterPlayerMove({
        applied: true,
        ...store.drillPendingRouteMove,
      });
    }
  }, [confirmDrillRoot, continueAfterPlayerMove]);

  const applyPlayerMoveAndAdvance = useCallback(
    (sourceSquare: string, targetSquare: string, promotion?: string): boolean => {
      const result = applyPlayerMove(sourceSquare, targetSquare, promotion);
      if (!result.applied) {
        if (result.requiresPromotion) {
          setPendingPromotion({ from: sourceSquare, to: targetSquare });
          return true; // consume the click
        }
        return false;
      }

      if (!isRevertPending) {
        void continueAfterPlayerMove(result);
      }

      return true;
    },
    [applyPlayerMove, continueAfterPlayerMove, isRevertPending],
  );

  // Clear move messages when a new game starts
  useEffect(() => {
    if (moveHistory.length === 0) {
      moveMessagesRef.current = new Map();
      setMoveMessagesVersion((v) => v + 1);
      setDrillFailInfo(null);
    }
  }, [moveHistory.length]);

  useEffect(() => {
    if (!isGameActive) {
      previousOpponentPresentationKindRef.current = null;
      setShowRehookToast(false);
      return;
    }

    const previousKind = previousOpponentPresentationKindRef.current;
    if (
      previousKind !== null &&
      previousKind !== "targeted_ghost" &&
      opponentPresentation.kind === "targeted_ghost"
    ) {
      setShowRehookToast(true);
    }
    previousOpponentPresentationKindRef.current = opponentPresentation.kind;
  }, [isGameActive, opponentPresentation.kind]);

  const handleSquareClick = useCallback(
    ({ square }: { square: string }) => {
      if (pendingPromotion) {
        return; // picker is open, ignore board clicks (backdrop handles cancel)
      }

      if (isRevertPending) {
        clearMoveHighlights();
        return;
      }

      // Reviewing a past move: pieces can't be moved. Instead of a silent no-op
      // that leaves users confused, shake the board to point them at the
      // return-to-live pill (g-1y68 A3, click path; the drag path lives in
      // handleDropPiece). This runs BEFORE the blunder/drill-fail guard on
      // purpose: the rewind those trigger IS the core "blunder is shown, why
      // can't I move?" moment g-1y68 targets. Scoped to isReviewingPast — the
      // broader waiting-for-opponent case below stays a silent no-op.
      if (isReviewingPast) {
        clearMoveHighlights();
        triggerReviewShake();
        return;
      }

      if (isBlunderBoardOverrideActive) {
        clearMoveHighlights();
        return;
      }

      const playersTurn =
        chess.turn() === (playerColor === "white" ? "w" : "b");
      if (!isGameActive || !playersTurn || !isViewingLive) {
        clearMoveHighlights();
        return;
      }

      // If a square is already selected, try to make a move to the clicked square
      if (selectedSquare) {
        const result = applyPlayerMoveAndAdvance(selectedSquare, square);
        if (result) {
          return;
        }

        // Move was illegal — fall through to try selecting the new square
      }

      // Try to select a new piece
      if (!isSquare(square)) {
        clearMoveHighlights();
        return;
      }

      const piece = chess.get(square);
      const playerSide = playerColor === "white" ? "w" : "b";
      if (piece && piece.color === playerSide) {
        setSelectedSquare(square);
        getMoveOptions(square);
      } else {
        clearMoveHighlights();
      }
    },
    [
      chess,
      isGameActive,
      isBlunderBoardOverrideActive,
      isReviewingPast,
      isRevertPending,
      isViewingLive,
      pendingPromotion,
      selectedSquare,
      playerColor,
      applyPlayerMoveAndAdvance,
      clearMoveHighlights,
      getMoveOptions,
      triggerReviewShake,
    ],
  );

  useEffect(() => {
    if (!isGameActive) {
      // New/ended game resets the opening guard so the next game can fire.
      openingOpponentMoveInFlightRef.current = false;
      return;
    }

    if (isRevertPending) {
      return;
    }

    if (playerColor !== "black") {
      return;
    }

    if (moveCount > 0 || chess.turn() !== "w") {
      // Past the opening: clear the guard so a later reset/new game can fire.
      openingOpponentMoveInFlightRef.current = false;
      return;
    }

    if (engineStatus !== "ready" || isThinking || !isViewingLive) {
      return;
    }

    if (openingOpponentMoveInFlightRef.current) {
      return;
    }
    openingOpponentMoveInFlightRef.current = true;

    void applyOpponentMove(
      chess.fen(),
      useGameStore.getState().moveHistory.map((m) => m.uci),
    );
  }, [
    applyOpponentMove,
    chess,
    engineStatus,
    isGameActive,
    isRevertPending,
    isThinking,
    isViewingLive,
    moveCount,
    playerColor,
  ]);

  // Auto-dismiss flash after animation
  useEffect(() => {
    if (!showFlash) return;
    const timer = setTimeout(() => setShowFlash(false), 400);
    return () => clearTimeout(timer);
  }, [showFlash]);

  useEffect(() => {
    if (!blunderAlert) {
      clearBlunderBoardOverride();
      return;
    }

    if (!blunderAlert.shouldRewind) {
      clearBlunderBoardOverride();
      return;
    }

    // Terminal-before-review results are cleared by the arbiter below. Do not
    // remount or schedule a rewind while that cleanup is pending.
    if (chess.isGameOver()) {
      clearBlunderBoardOverride();
      return;
    }

    clearMoveHighlights();
    for (const timer of blunderBoardTimerRefs.current) {
      clearTimeout(timer);
    }
    blunderBoardTimerRefs.current = [];

    setBoardInstanceKey((current) => current + 1);
    const startIndex = displayedIndexRef.current;
    const targetDisplayIndex = blunderAlert.moveIndex - 1;
    setViewIndex(startIndex);

    if (startIndex <= targetDisplayIndex) {
      const timer = setTimeout(() => {
        setViewIndex(targetDisplayIndex);
      }, 125);
      blunderBoardTimerRefs.current.push(timer);
      return () => {
        clearBlunderBoardOverride();
      };
    }

    for (let index = startIndex - 1, step = 0; index >= targetDisplayIndex; index -= 1, step += 1) {
      const timer = setTimeout(() => {
        setViewIndex(index);
      }, 125 + step * 240);
      blunderBoardTimerRefs.current.push(timer);
    }

    return () => {
      clearBlunderBoardOverride();
    };
  }, [
    blunderAlert,
    chess,
    clearBlunderBoardOverride,
    clearMoveHighlights,
    setViewIndex,
  ]);

  useEffect(() => {
    if (
      !shouldRestoreLiveTerminalBoard(
        chess,
        blunderAlert,
        reviewFailModal,
        drillFailInfo,
      )
    ) {
      return;
    }

    // The completed live position wins over every automatic review presentation.
    // `fen` signals mutations of the stable Chess instance, while the owner
    // states cover automatic results that arrive after the terminal move.
    clearBlunderBoardOverride();
    if (useGameStore.getState().viewIndex !== null) {
      setBoardInstanceKey((current) => current + 1);
    }
    setViewIndex(null);
    if (blunderAlert?.shouldRewind) {
      setBlunderAlert(null);
    }
    if (reviewFailModal?.auto) {
      setReviewFailModal(null);
      setSrsFailTrigger(null);
    }
    if (drillFailInfo) {
      setDrillFailInfo(null);
      setDrillCorrection(null);
    }
  }, [
    blunderAlert,
    chess,
    clearBlunderBoardOverride,
    drillFailInfo,
    fen,
    reviewFailModal,
    setViewIndex,
  ]);

  // Auto-dismiss re-hook toast after 3 seconds
  useEffect(() => {
    if (!showRehookToast) return;
    const timer = setTimeout(() => setShowRehookToast(false), 3000);
    return () => clearTimeout(timer);
  }, [showRehookToast]);

  useEffect(() => {
    if (!copyPositionNotice) return;
    const noticeNonce = copyPositionNotice.nonce;
    const timer = window.setTimeout(() => {
      setCopyPositionNotice((current) =>
        current?.nonce === noticeNonce ? null : current,
      );
    }, 1800);
    return () => window.clearTimeout(timer);
  }, [copyPositionNotice]);

  useEffect(() => {
    if (!streakToast) return;
    const timer = setTimeout(() => setStreakToast(null), 2400);
    return () => clearTimeout(timer);
  }, [streakToast]);

  // These two count only time on screen, so an interrupted one gets its full time again.
  useEffect(() => {
    if (!isBestToastShown) return;
    const timer = setTimeout(() => setNewBestRun(null), 2400);
    return () => clearTimeout(timer);
  }, [isBestToastShown]);

  // Starts over for a newer clear, and for a best that joins this one late.
  useEffect(() => {
    if (!isClearNoticeShown) return;
    const timer = setTimeout(() => {
      setClearNotice(null);
      setNewBestRun(null);
    }, 2400);
    return () => clearTimeout(timer);
  }, [clearNotice, newBestRun, isClearNoticeShown, setClearNotice]);

  useEffect(() => {
    if (blocksStreakToast) setStreakToast(null);
  }, [blocksStreakToast]);

  // Close ghost info popover on click outside
  useEffect(() => {
    if (!showGhostInfo) return;
    const handler = (e: MouseEvent) => {
      if (ghostInfoAnchorRef.current && !ghostInfoAnchorRef.current.contains(e.target as Node)) {
        setShowGhostInfo(false);
      }
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [showGhostInfo]);

  const handleDropPiece = useCallback(
    ({
      sourceSquare,
      targetSquare,
    }: PieceDropHandlerArgs) => {
      if (isRevertPending || !targetSquare) {
        return false;
      }

      // Reviewing a past move (manual nav OR a blunder/drill-fail rewind):
      // dragging is enabled only so a drag ATTEMPT lands here (players make moves
      // by dragging, not just clicking). Reject the drop and shake to point at
      // the return-to-live pill (g-1y68 A3, drag path; the click path lives in
      // handleSquareClick). Runs before the blunder/drill-fail guard so the core
      // "blunder is shown" rewind gets the cue too.
      if (isReviewingPast) {
        triggerReviewShake();
        return false;
      }

      if (isBlunderBoardOverrideActive) {
        return false;
      }

      const result = handleDrop(sourceSquare, targetSquare);
      if (!result.applied) {
        if (result.requiresPromotion) {
          setPendingPromotion({ from: sourceSquare, to: targetSquare });
        }
        return false; // piece snaps back in both cases
      }

      if (!isRevertPending) {
        void continueAfterPlayerMove(result);
      }

      return true;
    },
    [
      continueAfterPlayerMove,
      handleDrop,
      isBlunderBoardOverrideActive,
      isReviewingPast,
      isRevertPending,
      triggerReviewShake,
    ],
  );

  const handlePromotionPick = useCallback(
    (piece: 'q' | 'r' | 'b' | 'n') => {
      if (!pendingPromotion) return;
      const store = useGameStore.getState();
      const isLive = store.viewIndex === null;
      const isCorrectTurn = chess.turn() === (store.playerColor === 'white' ? 'w' : 'b');
      if (!store.isGameActive || isRevertPending || !isLive || !isCorrectTurn) {
        setPendingPromotion(null);
        return;
      }
      const { from, to } = pendingPromotion;
      setPendingPromotion(null);
      applyPlayerMoveAndAdvance(from, to, piece);
    },
    [pendingPromotion, chess, applyPlayerMoveAndAdvance, isRevertPending],
  );

  const handlePromotionCancel = useCallback(() => {
    setPendingPromotion(null);
    clearMoveHighlights();
  }, [clearMoveHighlights]);

  const handleRevealSrsFail = useCallback(
    (detail: SrsFailDetail, moveIndex: number, auto = false) => {
      if (isRevertPendingRef.current) {
        return;
      }
      clearBlunderBoardOverride();
      setBlunderAlert(null);
      setReviewFailModal({
        userMoveSan: detail.userMoveSan,
        bestMoveSan: detail.bestMoveSan,
        userMoveUci: detail.userMoveUci,
        bestMoveUci: detail.bestMoveUci,
        evalLoss: 0,
        moveIndex,
        auto,
      });
      setViewIndex(moveIndex - 1);
    },
    [clearBlunderBoardOverride, setViewIndex],
  );

  // SRS fail spotlight: auto-reveal the blunder arrows + bubble (same path as a
  // manual reveal) and bump the nonce trigger so the full-screen spotlight
  // (re)starts cleanly even for back-to-back fails.
  const triggerSrsFailSpotlight = useCallback(
    (detail: SrsFailDetail, moveIndex: number) => {
      // The persisted repeated-mistake result still renders in the move list;
      // only its automatic historical board presentation is suppressed.
      if (chess.isGameOver()) {
        return;
      }
      handleRevealSrsFail(detail, moveIndex, true);
      srsFailNonceRef.current += 1;
      setSrsFailTrigger({ id: srsFailNonceRef.current, moveIndex });
    },
    [chess, handleRevealSrsFail],
  );

  const handleSrsFailDone = useCallback((id: number) => {
    setSrsFailTrigger((prev) => (prev?.id === id ? null : prev));
  }, []);

  const flipBoard = () => {
    setBoardOrientation((current) => (current === "white" ? "black" : "white"));
  };

  // "Resigned" would contradict the result that a finished drill still shows.
  const gameStatusBadge = deriveGameStatusBadge(
    isGameActive,
    finishedDrill ? null : gameResult,
  );
  const squareStyles = useMemo(
    () => ({ ...lastMoveSquares, ...optionSquares }),
    [lastMoveSquares, optionSquares],
  );

  const handleCloseStartOverlay = useCallback(() => {
    setShowStartOverlay(false);
    // Restore the natural-end banner if cancelling the gear/settings overlay.
    // Successful starts close the overlay via handleNewDrill, not this handler,
    // so the banner won't wrongly reappear after a started drill.
    if (useGameStore.getState().gameResult) {
      setShowPostGamePrompt(true);
    }
  }, []);

  // Put a failed start where the player asked for it. A drill that is still live shows
  // the message beside its own controls instead.
  const showDrillStartError = useCallback(
    (
      sourceSessionId: string,
      tab: DrillReviewTab | undefined,
      error: unknown,
      focus: DrillFocus | null,
    ) => {
      const store = useGameStore.getState();
      if (store.sessionId !== sourceSessionId) return;
      if (store.isGameActive && store.drillState !== "failed") return;
      const message = drillStartErrorText(error, focus);
      const { open, update } = useDrillReviewStore.getState();
      open(sourceSessionId);
      update(sourceSessionId, (review) => ({
        error: { tab: tab ?? review.tab, message },
        exhaustedFocusFens:
          focus && isFocusExhaustedError(error)
            ? [...review.exhaustedFocusFens, focus.fen]
            : review.exhaustedFocusFens,
      }));
    },
    [],
  );

  const handleStartDrill = useCallback(async (draft: StartDrillDraft) => {
    // The draft carries the committed values from the start panel; the panel
    // guards against a null opening (Start is disabled until one is picked).
    const s = useGameStore.getState();
    const isSameChoice =
      draft.selection.opening.opening_key === storedDrillAnchor(s).openingKey &&
      draft.playerColor === s.playerColor;
    const focus = isSameChoice ? effectiveDrillFocus(s) : null;
    const result = await handleNewDrill({
      openingKey: draft.selection.opening.opening_key,
      playerColor: draft.playerColor,
      engineElo: draft.engineElo,
      strictness: strictnessFromCp(draft.strictnessCp),
      strictnessCp: draft.strictnessCp,
      line: draft.selection.line ?? undefined,
      routeMode: draft.selection.routeMode,
      focus,
      // The start screen stays open and shows it.
      onStartError: (error) => setStartError(drillStartErrorText(error, focus)),
    });

    if (result) {
      setDrillSelection(storedDrillAnchor(useGameStore.getState()).selection);
      pendingDrillSetupRef.current = null;
      // Only discard the prior stopped drill's failed index once the
      // replacement drill is actually live — a failed start returns to the
      // old stopped drill, which still needs its targeted barrier/index.
      drillFailedMoveIndexRef.current = null;
      setAnalyzeError(null);
      if (chess.turn() !== (draft.playerColor === "white" ? "w" : "b")) {
        void applyOpponentMove(result.fen, result.uciHistory);
      }
    }
  }, [handleNewDrill, chess, applyOpponentMove]);

  // Open the drill setup overlay for changing settings (gear button / fallback).
  // Does NOT clear gameResult, so the natural-end banner is preserved and can be
  // restored if the overlay is cancelled (see handleCloseStartOverlay).
  const handleAgainSettings = useCallback(() => {
    // Leaving the reviewed-return presentation for the setup overlay: clear it
    // up front, then seed the overlay from the retained exact store settings.
    setIsReviewedDrillReturn(false);
    const s = useGameStore.getState();
    const anchor = storedDrillAnchor(s);
    if (anchor.openingKey != null) {
      // Seed the setup panel from the live (exact) store state. Guard the
      // localStorage prefill effect so it doesn't clobber these values.
      skipStickyPrefillRef.current = true;
      // Strictness is NOT reseeded from the store (g-09mu force-always): the
      // reopened panel starts with no tier selected, forcing a fresh pick.
      setDrillStrictnessCp(null);
      // Re-randomize opponent difficulty (g-ncvm) across the full bin ladder
      // (g-acsr); the user can still adjust the slider before Start. Seeds the
      // panel draft only — the store commits on Start, not on open (g-fxrm).
      setSeedEngineElo(sampleDrillEloBin());
      setDrillPlayerColor(s.playerColor === "black" ? "black" : "white");
      const retained = anchor.selection;
      const registered = openingFamilies?.flatMap((family) => family.roots)
        .find((root) => root.opening_key === anchor.openingKey);
      if (retained || registered) {
        setDrillSelection(retained ?? { opening: registered!, line: anchor.line, routeMode: anchor.routeMode });
        pendingDrillSetupRef.current = null;
      } else if (anchor.line != null && anchor.routeMode === "auto") {
        // Compatibility for old off-book in-memory sessions without metadata.
        setDrillSelection({
          opening: { opening_key: anchor.openingKey, opening_name: s.drillOpeningName ?? "Custom line", opening_family: "", eco: null, depth: anchor.line.length },
          line: anchor.line, routeMode: "auto",
        });
        pendingDrillSetupRef.current = null;
      } else {
        setDrillSelection(null);
        pendingDrillSetupRef.current = {
          openingKey: anchor.openingKey, playerColor: s.playerColor,
          line: anchor.line, routeMode: anchor.routeMode,
        };
      }
    }
    // When no drill state exists, fall back to the localStorage-prefill effects.

    setIsDrillMode(true);
    setShowPostGamePrompt(false);
    setShowStartOverlay(true);
  }, [openingFamilies]);

  // Start another drill of the chosen opening, with its side and strictness. The server
  // picks the reply unless this is a retry or names one.
  const isRestartingRef = useRef(false);
  const restartDrill = useCallback(async ({
    tab,
    focus: requestedFocus,
    ...options
  }: {
    engineElo: number;
    retryOfSessionId?: string;
    reply?: DrillReplyPick;
    /** Null drops the current focus. Leave it out to keep it. */
    focus?: DrillFocus | null;
    /**
     * Where the player asked, and where an error belongs. Left out for the result banner,
     * which is beside both tabs: the error then goes to the open one.
     */
    tab?: DrillReviewTab;
  }) => {
    const s = useGameStore.getState();
    const anchor = storedDrillAnchor(s);
    const sourceSessionId = s.sessionId;
    if (
      // A second click can arrive before the buttons render as disabled.
      isRestartingRef.current ||
      !sourceSessionId ||
      !anchor.openingKey ||
      s.drillStrictness == null ||
      s.drillStrictnessCp == null
    ) {
      return;
    }
    const focus =
      requestedFocus === undefined ? effectiveDrillFocus(s) : requestedFocus;
    isRestartingRef.current = true;
    useDrillReviewStore.getState().update(sourceSessionId, { error: null });
    try {
      const result = await handleNewDrill({
        openingKey: anchor.openingKey,
        playerColor: s.playerColor,
        strictness: s.drillStrictness,
        strictnessCp: s.drillStrictnessCp,
        line: anchor.line ?? undefined,
        routeMode: anchor.routeMode,
        focus,
        ...options,
        // handleNewDrill clears the end state only after a successful start, so what the
        // player was looking at is still there.
        onStartError: (error) =>
          showDrillStartError(sourceSessionId, tab, error, focus),
      });
      if (!result) return;
      drillFailedMoveIndexRef.current = null;
      setAnalyzeError(null);
      // handleNewDrill already cleared isReviewedDrillReturn in its success path.
      // Opponent-first restarts (player is black) are driven by the
      // opponent-move effect, which runs after the new session is committed to
      // the store. Calling applyOpponentMove directly here would capture the
      // pre-restart sessionId and fire a request against the abandoned session.
    } finally {
      isRestartingRef.current = false;
    }
  }, [handleNewDrill, showDrillStartError]);

  // Instantly restart the drill: opening/side/strictness replay exactly, but
  // opponent difficulty is re-randomized uniformly over every bin (g-ncvm,
  // widened by g-acsr).
  const handleAgainDrill = useCallback(async (
    surface: "drill_stop" | "drill_cleared" | "post_game",
    event?: ReactMouseEvent<HTMLButtonElement>,
  ) => {
    const s = useGameStore.getState();
    // Another exit already owns this drill.
    if (isStartingGame || s.isLeavingDrill) return;
    const matchingDelta =
      s.sessionId != null && s.openingScoreDelta?.sessionId === s.sessionId
        ? s.openingScoreDelta
        : null;

    // The live store read is authoritative: rendering can race a fresh commit or
    // an unavailable transition. No restart side effect may precede this guard.
    if (matchingDelta?.freshness === "pending") {
      const snapshot = getOpeningDeltaPollSnapshot(s.sessionId!);
      captureEvent("drill_again_blocked", {
        surface,
        trigger: snapshot?.trigger ?? "unknown",
        wait_elapsed_ms: snapshot?.elapsedMs ?? null,
        input_method: classifyDrillAgainInput(event?.nativeEvent),
        visibility: getOpeningDeltaVisibility(),
      });
      return;
    }

    const openingDeltaStateAtClick =
      matchingDelta?.freshness === "fresh"
        ? "fresh"
        : matchingDelta?.freshness === "unavailable"
          ? "unavailable"
          : "not_applicable";
    // Exact replay is impossible without the exact cp — open the overlay
    // instead (it samples its own Elo). Sample AFTER this guard so the value
    // logged in telemetry is exactly the value actually used.
    if (!s.drillOpeningKey || s.drillStrictness == null || s.drillStrictnessCp == null) {
      captureEvent("drill_again_clicked", {
        opening_key: storedDrillAnchor(s).openingKey,
        player_color: s.playerColor,
        engine_elo: null, // no Elo committed here; the overlay will sample
        surface,
        opening_delta_state_at_click: openingDeltaStateAtClick,
      });
      handleAgainSettings();
      return;
    }

    // Re-randomize opponent difficulty (g-ncvm) uniformly across the whole bin
    // ladder rather than around the player's rating (g-acsr), so repeated Agains
    // draw out a wider spread of replies; opening/side/strictness stay fixed.
    const nextEngineElo = sampleDrillEloBin();
    captureEvent("drill_again_clicked", {
      opening_key: storedDrillAnchor(s).openingKey,
      player_color: s.playerColor,
      engine_elo: nextEngineElo, // logged value == value actually used
      surface,
      opening_delta_state_at_click: openingDeltaStateAtClick,
    });

    await restartDrill({
      engineElo: nextEngineElo,
      tab: surface === "post_game" ? undefined : "moves",
    });
  }, [isStartingGame, restartDrill, handleAgainSettings]);

  // Replay the same opponent moves at the same strength. Unlike Again this does not wait
  // for the score, because a retry is about the line just missed.
  const handleRetryLine = useCallback(async () => {
    const s = useGameStore.getState();
    if (isStartingGame || s.isLeavingDrill || !s.sessionId) return;
    captureEvent("drill_retry_line_clicked", {
      opening_key: storedDrillAnchor(s).openingKey,
      player_color: s.playerColor,
      engine_elo: s.engineElo,
      cleared: s.drillClearStatus === "saved",
    });
    await restartDrill({
      engineElo: s.engineElo,
      retryOfSessionId: s.sessionId,
      tab: "moves",
    });
  }, [isStartingGame, restartDrill]);

  // Practice chosen in the replies. Neither waits for the score: the player has already
  // said what comes next, and only the server's own pick depends on it.
  const startFromReply = useCallback(
    (pick: { reply?: DrillReplyPick; focus: DrillFocus | null }) => {
      if (
        isStartingGame ||
        useGameStore.getState().isLeavingDrill ||
        isPreparingAnalysisRef.current
      ) {
        return;
      }
      void restartDrill({ engineElo: sampleDrillEloBin(), tab: "replies", ...pick });
    },
    [isStartingGame, restartDrill],
  );
  const handleDrillReply = useCallback(
    (reply: DrillTreeReply) =>
      startFromReply({
        reply: reply.pick,
        focus: reply.within_focus
          ? effectiveDrillFocus(useGameStore.getState())
          : null,
      }),
    [startFromReply],
  );
  const handleExploreReply = useCallback(
    (reply: DrillTreeReply) => {
      if (reply.focus_option) startFromReply({ focus: reply.focus_option });
    },
    [startFromReply],
  );

  const drillTabsId = useId();
  const handleSelectDrillTab = useCallback((tab: DrillReviewTab) => {
    const current = useGameStore.getState().sessionId;
    if (current) useDrillReviewStore.getState().update(current, { tab });
  }, []);
  // The button that opened the replies is gone or out of sight, so focus goes with it.
  const showReplies = useCallback(() => {
    handleSelectDrillTab("replies");
    requestAnimationFrame(() =>
      document.getElementById(`${drillTabsId}-replies-tab`)?.focus(),
    );
  }, [drillTabsId, handleSelectDrillTab]);
  const handleBackToMoves = useCallback(() => {
    handleSelectDrillTab("moves");
    document.getElementById(`${drillTabsId}-moves-tab`)?.focus();
  }, [drillTabsId, handleSelectDrillTab]);
  const handleFinishClearedDrill = useCallback(async () => {
    if (isStartingGame || isRevertPendingRef.current) return;
    await finishClearedDrill();
    const { sessionId: current, isGameActive: isLive } = useGameStore.getState();
    const review = useDrillReviewStore.getState().review;
    if (!isLive && review?.sessionId === current && review?.finished) showReplies();
  }, [finishClearedDrill, isStartingGame, showReplies]);
  const handleRefreshReplies = useCallback(() => {
    const current = useGameStore.getState().sessionId;
    if (current) loadReplyTree(current, { refresh: true });
  }, []);
  const handleReplyTreeView = useCallback((patch: Partial<ReplyTreeView>) => {
    const current = useGameStore.getState().sessionId;
    if (!current) return;
    useDrillReviewStore
      .getState()
      .update(current, ({ view }) => ({ view: { ...view, ...patch } }));
  }, []);
  // Local: it changes what the next drill may be, not the one that was played.
  const handleBackToOpening = useCallback(() => {
    const store = useGameStore.getState();
    store.setIsDrillFocusExited(true);
    if (!store.sessionId) return;
    useDrillReviewStore.getState().update(store.sessionId, ({ view }) => ({
      error: null,
      view: { ...view, selectedReplyId: null, isPreviewing: false, place: null },
    }));
  }, []);

  const handlePostGameDrillAgain = useCallback(
    (event: ReactMouseEvent<HTMLButtonElement>) => {
      void handleAgainDrill("post_game", event);
    },
    [handleAgainDrill],
  );
  const handleClearedDrillAgain = useCallback(
    (event: ReactMouseEvent<HTMLButtonElement>) => {
      void handleAgainDrill("drill_cleared", event);
    },
    [handleAgainDrill],
  );
  const handleStoppedDrillAgain = useCallback(
    (event: ReactMouseEvent<HTMLButtonElement>) => {
      void handleAgainDrill("drill_stop", event);
    },
    [handleAgainDrill],
  );

  // Reviewed-return "View analysis": the saved snapshot is still in the store
  // (it was never cleared on return), so just re-open the review. Never rebuild
  // via handleAnalyzeDrill here — the live analysis map was cleared on the way
  // out and a rebuild would overwrite the good snapshot with an empty one.
  const handleViewDrillReview = useCallback(() => {
    if (useDrillAnalysisStore.getState().snapshot) {
      navigate("/drill-analysis");
    }
  }, [navigate]);

  const handleSwitchToDrillMode = useCallback(() => setIsDrillMode(true), []);
  const handleSwitchToPlayMode = useCallback(() => setIsDrillMode(false), []);

  const handleStartPlay = useCallback(
    (side: "white" | "random" | "black", elo: number) => {
      // Commit the drafted difficulty to the store, then start: handleNewGame
      // reads engineElo via getState(), and Zustand's set is synchronous.
      setEngineElo(elo as (typeof MAIA_ELO_BINS)[number]);
      void handleNewGame(side);
    },
    [handleNewGame, setEngineElo],
  );
  const handleToggleGhostInfo = useCallback(
    () => setShowGhostInfo((v) => !v),
    [],
  );
  const handleCloseGhostInfo = useCallback(
    () => setShowGhostInfo(false),
    [],
  );
  const canRetryDrillSteering =
    !drillOpponentExpired &&
    Boolean(engineMessage) &&
    drillOpeningKey !== null &&
    isGameActive &&
    !isRevertPending &&
    isViewingLive &&
    (drillRecovery?.kind === "root-confirm"
      ? // A failed root confirmation. The opponent already moved into the root, so
        // it IS the player's turn — the !isPlayersTurn gate below cannot apply.
        drillState === "active"
      : // Everything else must never fall through to applyOpponentMove while a
        // confirmation is outstanding: that would advance the drill past a root it
        // has not been proven to have reached.
        rootConfirm === null &&
        !isPlayersTurn &&
        (drillState === "active" ||
          (drillState === "root_reached" && drillRecovery !== null)));
  const handleRetryDrillSteering = useCallback(() => {
    if (!canRetryDrillSteering) return;
    setEngineMessage(null);
    if (drillRecovery?.kind === "analysis") {
      const result = drillRecovery.result;
      coordinator.restartAnalysisWorker();
      coordinator.analyzeMove(result.fenBefore, result.moveUci, playerColor, result.moveIndex);
      void continueAfterPlayerMove(result);
      return;
    }
    if (drillRecovery?.kind === "root-confirm") {
      void confirmDrillRoot(drillRecovery.request);
      return;
    }
    if (drillRecovery?.kind === "player-route") {
      // Re-entry is safe and complete: the move is already applied to `chess` and
      // drillState is still "active", so continueAfterPlayerMove re-runs the
      // route-check and, on success, carries on to handleGameEnd or the opponent
      // request exactly as the first pass would have. The move comes from the
      // durable record, and checkPostPlayerDrillRoute re-validates its identity
      // before dispatching.
      const pending = useGameStore.getState().drillPendingRouteMove;
      if (pending) {
        void continueAfterPlayerMove({ applied: true, ...pending });
      }
      return;
    }
    if (drillRecovery?.kind === "opponent") {
      void applyOpponentMove(drillRecovery.fen, drillRecovery.uciHistory);
      return;
    }
    void applyOpponentMove(
      chess.fen(),
      useGameStore.getState().moveHistory.map((m) => m.uci),
    );
  }, [
    applyOpponentMove,
    canRetryDrillSteering,
    chess,
    confirmDrillRoot,
    continueAfterPlayerMove,
    coordinator,
    drillRecovery,
    playerColor,
    setEngineMessage,
  ]);

  const canDragLiveMove =
    !drillOpponentExpired &&
    !isLeavingDrill &&
    isGameActive &&
    isPlayersTurn &&
    !isRevertPending &&
    isViewingLive &&
    !isBlunderBoardOverrideActive &&
    rootConfirm === null;
  // Also let the piece lift while reviewing a past move — not to allow a move
  // (handleDropPiece rejects it) but so a drag ATTEMPT fires onPieceDrop and can
  // trigger the return-to-live shake (g-1y68 A3 drag path). Includes the
  // blunder/drill-fail rewind (the core g-1y68 case); only the revert dialog,
  // a true modal, stays non-interactive.
  const allowDragging =
    canDragLiveMove || (isReviewingPast && !isRevertPending);
  const showEndedScrim = !isGameActive && gameResult !== null && !showStartOverlay;
  const hasBelowBoardContent = moveHistory.length > 0 || !isGameActive;
  // The banner only earns a grid row when it actually renders (g-frlfp); an
  // always-mounted empty area would cost a --game-layout-gap above the move list
  // for the whole game. Derived from the banner's own branch predicate so the
  // two cannot drift.
  const hasPostGameBanner = shouldRenderPostGameBanner({
    isGameActive,
    showPostGamePrompt,
    gameResult,
    isReviewedDrillReturn,
    isFinishedDrill: finishedDrill !== null,
  });

  const hasDrillStopActions =
    !isReplacingClearedDrill &&
    ((isGameActive && isStoppedDrill && !gameResult) ||
      isReviewedDrillReturn ||
      finishedDrill !== null);
  // The start screen hides the banner for a while, but the drill is as over as before.
  const isDrillEndedInPlace =
    isDrillSession &&
    !isGameActive &&
    gameResult !== null &&
    (showPostGamePrompt || showStartOverlay);
  const hasDrillTabs =
    hasReplyTree &&
    isDrillSession &&
    !isReplacingClearedDrill &&
    (hasDrillStopActions || isDrillEndedInPlace);
  const drillTab = hasDrillTabs ? (drillReview?.tab ?? "moves") : null;
  // Not while the next drill is being set up: it may be about to replace this one.
  const needsReplyTree = hasDrillTabs && !isStartingGame;
  useEffect(() => {
    if (needsReplyTree && sessionId) loadReplyTree(sessionId);
  }, [needsReplyTree, sessionId]);

  const isDrillFocusExhausted =
    drillFocus !== null &&
    drillReview?.exhaustedFocusFens.includes(drillFocus.fen) === true;
  // Next is out of use then, also beside the tab that did not ask for it.
  const drillTabError = (tab: DrillReviewTab) =>
    drillReview?.error?.tab === tab
      ? drillReview.error.message
      : isDrillFocusExhausted
        ? focusExhaustedText(drillFocusMove)
        : null;
  const movesError = drillTabError("moves");
  const backToOpeningButton = isDrillFocusExhausted ? (
    <button className="chess-button" type="button" onClick={handleBackToOpening}>
      {`Back to ${drillAnchorName}`}
    </button>
  ) : null;
  // Shown until the drill is cleared: the player asked for something below the focus.
  const drillFallbackText = useMemo(() => {
    const focus = drillAssignment?.focus;
    return focus ? focusFallbackText(drillAssignment, focusMove(focus)) : null;
  }, [drillAssignment]);

  // Drop the fanfare nonce whenever the terminal display state ends (g-8079).
  // Required for correctness on top of the render gate below: unmounting the
  // child (gate → null) runs its timer cleanup, so onDone may never fire and the
  // nonce would linger forever; and reopening→cancelling the post-game start
  // overlay (showEndedScrim false→true) would otherwise replay the stale nonce.
  // Clearing on the false transition covers new game (isGameActive→true), reset
  // (gameResult→null), and start-overlay open in one place, and never clobbers
  // the just-set trigger at game end (that render has showEndedScrim === true).
  useEffect(() => {
    if (!showEndedScrim) setEndGameFanfare(null);
  }, [showEndedScrim]);

  // Keep the ref above in step, and drop a drill-stop card the moment the
  // repeated-mistake spotlight takes over. Covers the opposite order to the
  // triggerDrillStopFanfare guard: the card was already up when the spotlight
  // started. Clearing the state (not just hiding it) is what stops the card
  // from replaying in full once the spotlight finishes.
  useEffect(() => {
    srsFailActiveRef.current = srsFailTrigger !== null;
    if (srsFailTrigger !== null) {
      setEndGameFanfare((prev) =>
        prev?.announcement.outcome === "drill-stop" ||
        prev?.announcement.outcome === "drill-clear"
          ? null
          : prev,
      );
    }
  }, [srsFailTrigger]);

  // Nothing about one drill's clear or its unfinished grade belongs to the next.
  useEffect(() => {
    setDrillRecovery(null);
    setNewBestRun(null);
    setClearNotice(null);
    setEndGameFanfare((prev) =>
      prev?.announcement.outcome === "drill-clear" ? null : prev,
    );
  }, [sessionId, setClearNotice]);

  // Drill-stop counterpart (g-kfc6w). showEndedScrim stays false across an
  // entire drill stop, so the effect above never re-runs for one and cannot
  // clear it. Clear on the falling edge of isStoppedDrill instead — i.e. when
  // the next drill starts. The outcome check keeps a genuine game-end trigger
  // (which can coexist with isStoppedDrill flipping false) intact. The banner's
  // correction belongs to the same stop and ends with it.
  useEffect(() => {
    if (!isStoppedDrill) {
      setDrillCorrection(null);
      setEndGameFanfare((prev) =>
        prev?.announcement.outcome === "drill-stop" ? null : prev,
      );
    }
  }, [isStoppedDrill]);

  // Mobile portrait: when below-board content (the analysis graph) first
  // appears, scroll the nav/hamburger header out of view so the graph lands in
  // the viewport. Only on a false→true transition while narrow; seed on first
  // run so an initial mount with existing moves does not jump.
  const isNarrow = useMediaQuery(GAME_MOBILE_QUERY);

  // Best streak per opening. Drills neither raise nor show it, and narrow screens
  // have a bar in place of the cards. While a game is starting, playerColor can already be
  // the next game's while sessionId is still the last one's.
  const showsStreakRecords =
    sessionId !== null && !isDrillSession && !isNarrow && !isStartingGame;
  // Ending the game or taking a move back uploads the line before these flags
  // change, so the refetch includes that game. It misses analysis that finishes
  // after the upload's short wait. Later practice moves are never saved.
  const isLineSaved = !isGameActive || isPracticeContinuation;
  const streakRecords = useOpeningStreakRecords(
    showsStreakRecords ? playerColor : null,
    JSON.stringify([sessionId, isLineSaved]),
  );
  const sectionRef = useRef<HTMLElement | null>(null);
  const prevHasBelowRef = useRef<boolean | undefined>(undefined);
  useEffect(() => {
    const prev = prevHasBelowRef.current;
    prevHasBelowRef.current = hasBelowBoardContent;
    if (prev === undefined) return; // seed only — no scroll on first run
    if (!isNarrow) return;
    if (prev || !hasBelowBoardContent) return; // only false→true transitions
    const behavior: ScrollBehavior = window.matchMedia(
      "(prefers-reduced-motion: reduce)",
    ).matches
      ? "auto"
      : "smooth";
    sectionRef.current?.scrollIntoView({ block: "start", behavior });
  }, [hasBelowBoardContent, isNarrow]);

  // Opponent captures (panel) use the opposite perspective; player captures
  // (controls row) use the player's. Only supplied in portrait via CSS, but the
  // values are always threaded — the targets render conditionally.
  const panelMaterialFen = isNarrow ? displayedFen : undefined;
  const controlsMaterialFen = isNarrow ? displayedFen : undefined;

  // Phones show both of these in one bar above the graph (g-xzphb), not in the panel.
  const hasOpenings =
    (isGameActive || gameResult !== null) && openingLineage.length > 0;
  const variationPill =
    isActiveDrill && variation ? (
      <DrillVariationPill
        label={variation.label}
        run={variation.run}
        status={variationStatus(drillVariations, variation.positionFen)}
      />
    ) : null;
  // Unlike the pill, the focus stays on the way to the target, past the book and between
  // drills, because it decides what Next will pick.
  const drillFocusLabel = (isOperable: boolean) =>
    drillFocus && isDrillSession ? (
      <DrillFocusLabel
        move={drillFocusMove}
        openingName={drillAnchorName}
        onBack={isOperable ? handleBackToOpening : undefined}
        disabled={isStartingGame}
      />
    ) : null;
  const drillContext = (isOperable: boolean) => {
    const label = drillFocusLabel(isOperable);
    return label ? (
      <div className="drill-context">
        {variationPill}
        {label}
      </div>
    ) : (
      variationPill
    );
  };

  return (
    <AnalysisStoreProvider value={analysisStore}>
      <section className="chess-section" ref={sectionRef}>
        {/* Always mounted: a live region has to exist before its text changes to
            be announced, and the stop panel mounts only at the stop. */}
        <div className="sr-only" role="status">
          {drillCorrection
            ? deriveDrillCorrectionAnnouncement(drillCorrection)
            : ""}
        </div>
        <div
          className={`chess-layout${hasBelowBoardContent ? ' has-graph' : ''}${hasPostGameBanner ? ' has-banner' : ''}`}
        >
          <GameInfoPanel
            statusText={statusText}
            gameStatusBadge={gameStatusBadge}
            isRated={isRated}
            isPracticeContinuation={isPracticeContinuation}
            isStoppedDrill={isStoppedDrill}
            isGameActive={isGameActive}
            isActiveDrill={isActiveDrill}
            drillOpeningName={drillOpeningName}
            drillReply={drillReply}
            drillProgress={drillProgress}
            playerColorChoice={playerColorChoice}
            playerColor={playerColor}
            playerRating={playerRating}
            isProvisional={isProvisional}
            ratingScores={ratingScores}
            opponentPresentation={opponentPresentation}
            opponentName={MAIA_BOT_NAMES[engineElo as keyof typeof MAIA_BOT_NAMES]}
            engineElo={engineElo}
            gameResult={gameResult}
            showGhostInfo={showGhostInfo}
            onToggleGhostInfo={handleToggleGhostInfo}
            onCloseGhostInfo={handleCloseGhostInfo}
            ghostInfoAnchorRef={ghostInfoAnchorRef}
            boardOrientation={boardOrientation}
            openingLineageSlot={
              hasOpenings && !isNarrow ? (
                <div className="chess-panel__openings">
                  <GameOpeningLineage
                    playerColor={openingLineagePlayerColor}
                    lineage={openingLineage}
                    startPly={openingLineageStartPly}
                    scoreChanges={openingScoreChanges}
                    hideScoreChangeBadges={isDrillSession}
                    streakRecords={isDrillSession ? undefined : streakRecords}
                    scoreStatus={openingScoreStatus}
                    pendingScoreIndices={openingLineagePendingScoreIndices}
                    revealIdentity={sessionId ?? "no-session"}
                    // Keep the expanded card in sync with the board (g-m1xc).
                    // displayedIndex — not viewIndex — is the board's move
                    // cursor: it normalizes "live/latest" to the last ply and
                    // keeps -1 for the starting position.
                    activeMoveIndex={displayedIndex}
                    // Board navigation works during play AND post-game (history
                    // parity): selecting a card only REVIEWS the opening's past
                    // position (viewIndex) — it never disturbs the live game.
                    // Rated live games keep the Elo-integrity guard. Active,
                    // root-reached, and stopped drills can be replaced safely.
                    onSelectRoot={handleLineageSelectRoot}
                    onStartDrill={
                      gameResult !== null || canStartDrillWhileGameActive
                        ? handleLineageStartDrill
                        : undefined
                    }
                  />
                </div>
              ) : null
            }
            variationSlot={
              !isNarrow
                ? drillContext(true)
                : // Without a bar to put it in, the way out of the focus goes here.
                  hasOpenings
                  ? null
                  : drillFocusLabel(true)
            }
            perfectStreak={isDrillSession ? null : perfectStreak}
            materialFen={panelMaterialFen}
            materialPerspective={opponentColor}
            showSoundToggle={!isNarrow}
          />

          <div className="chessboard-wrapper">
            <div className="chessboard-board-with-eval">
              <ConnectedEvalBar />
              <BoardStage
                boardInstanceKey={boardInstanceKey}
                boardOrientation={boardOrientation}
                displayedFen={displayedFen}
                onPieceDrop={handleDropPiece}
                onSquareClick={handleSquareClick}
                allowDragging={allowDragging}
                squareStyles={squareStyles}
                arrows={blunderArrows}
                showStartOverlay={showStartOverlay}
                isGameActive={isGameActive}
                canStartDrillWhileGameActive={canStartDrillWhileGameActive}
                isReviewingPast={isReviewingPast}
                onReturnToLive={handleReturnToLive}
                reviewNudge={reviewNudge}
                isStoppedDrill={isStoppedDrill}
                isStartingGame={isStartingGame}
                onCloseStartOverlay={handleCloseStartOverlay}
                maiaEloBins={MAIA_ELO_BINS}
                seedEngineElo={seedEngineElo}
                seedStrictnessCp={drillStrictnessCp}
                seedColor={drillPlayerColor}
                seedSelection={drillSelection}
                seedSelectionEpoch={drillSelectionEpoch}
                playerRating={playerRating}
                isNextProvisional={
                  ratingScores.elo.next_is_provisional ?? isProvisional
                }
                onStartPlay={handleStartPlay}
                startError={startError}
                showRevertWarning={showRevertWarning}
                isRevertPending={isRevertPending}
                revertError={revertError}
                onRevertAnyway={executeRevert}
                onCancelRevert={cancelRevert}
                showResignWarning={showResignWarning}
                isPracticeContinuation={isPracticeContinuation}
                onResignAnyway={executeResign}
                onCancelResign={cancelResign}
                showEndedScrim={showEndedScrim}
                showFlash={showFlash}
                pendingPromotion={pendingPromotion}
                playerColor={playerColor}
                onPromotionPick={handlePromotionPick}
                onPromotionCancel={handlePromotionCancel}
                streakToast={blocksStreakToast ? null : streakToast}
                runToast={isBestToastShown ? announcedBest : null}
                boardNotice={boardNotice}
                copyPositionNotice={copyPositionNotice}
                isDrillMode={isDrillMode}
                onSwitchToPlayMode={handleSwitchToPlayMode}
                onSwitchToDrillMode={handleSwitchToDrillMode}
                openingFamilies={openingFamilies}
                onStartDrill={handleStartDrill}
                isLoadingOpenings={isLoadingOpenings}
                srsFailTrigger={srsFailTrigger}
                onSrsFailDone={handleSrsFailDone}
                endGameFanfareTrigger={
                  endGameFanfare &&
                  !pendingPromotion &&
                  (endGameFanfare.announcement.outcome === "drill-stop" ||
                    endGameFanfare.announcement.outcome === "drill-clear" ||
                    showEndedScrim)
                    ? endGameFanfare
                    : null
                }
                onEndGameFanfareDone={handleEndGameFanfareDone}
                // Navigating away nulls drillFailInfo, which ends the pulse with
                // the arrows and cannot replay it.
                correctionPulseId={
                  drillFailInfo && drillCorrection ? drillCorrection.id : null
                }
              />
            </div>
          </div>
          {hasPostGameBanner && (
            <div className="chess-banner-area">
              <PostGameBanner
                isGameActive={isGameActive}
                isPracticeContinuation={isPracticeContinuation}
                showPostGamePrompt={showPostGamePrompt}
                gameResult={gameResult}
                drillOpeningKey={drillOpeningKey}
                drillState={drillState}
                isReviewedDrillReturn={isReviewedDrillReturn}
                isFinishedDrill={finishedDrill !== null}
                drillRecap={drillRecap}
                onNewDrill={handlePostGameDrillAgain}
                newDrillLabel={nextDrillLabel}
                isNewDrillUnavailable={isDrillFocusExhausted}
                onSeeReplies={hasDrillTabs ? showReplies : undefined}
                onAnotherDrillSettings={handleAgainSettings}
                drillActionsDisabled={isStartingGame}
                drillAgainPending={isDrillDeltaPending}
                ratingChange={ratingChange}
                scoreChanges={scoreChanges}
                accuracy={postGameAccuracy}
                accuracyStatus={postGameAccuracyStatus}
                // Share the current session's reconciled scores with the lineage cards.
                openingScoreChanges={openingScoreChanges}
                openingDeltaFreshness={
                  openingScoreDelta?.sessionId === sessionId
                    ? openingScoreDelta.freshness
                    : null
                }
                onViewAnalysis={handleViewAnalysis}
                onShowStartOverlay={handleShowStartOverlay}
              />
            </div>
          )}
          {hasBelowBoardContent && (
            <div className="chess-graph-area">
              <ConnectedAnalysisGraph
                onSelectMove={handleNavigate}
                openingPlyCount={liveOpeningPlyCount}
              />
            </div>
          )}

          <div className="moves-column">
            {drillTab && (
              <DrillTabs
                id={drillTabsId}
                tab={drillTab}
                onSelect={handleSelectDrillTab}
              />
            )}
            <MovesColumnPane
              id={drillTabsId}
              tab="moves"
              selectedTab={drillTab}
              sessionId={sessionId}
            >
              <MaterialDisplay fen={displayedFen} perspective={opponentColor} />
              {isGameActive && lineSyncDiagnostic && (
                <div className="line-sync-alert" role="alert">
                  <p>
                    The saved move line could not be synchronized. Move uploads and
                    further takebacks are paused for this session.
                  </p>
                  <button
                    className="chess-button"
                    type="button"
                    onClick={() => void handleNewGame()}
                  >
                    Start new game
                  </button>
                </div>
              )}
              {hasDrillStopActions && (
                <DrillStopActions
                  terminalReason={stopReason}
                  correction={finishedDrill ? finishedDrill.correction : drillCorrection}
                  miss={drillMiss}
                  clearStatus={drillClearStatus}
                  recap={drillRecap}
                  // An off-route stop has no line past the target to replay, and an
                  // older server (no drillRecord) cannot replay one.
                  onRetryLine={
                    stopReason === "accuracy" && drillRecord !== null
                      ? handleRetryLine
                      : undefined
                  }
                  onAnotherDrill={handleStoppedDrillAgain}
                  anotherDrillLabel={nextDrillLabel}
                  isAnotherDrillUnavailable={isDrillFocusExhausted}
                  onAnotherDrillSettings={handleAgainSettings}
                  drillAgainPending={isDrillDeltaPending}
                  // Live stop rebuilds + opens the review; once the drill has been
                  // left, this just re-opens the saved snapshot (rebuilding would wipe
                  // it, since the live analysis map was cleared on the way out).
                  onAnalyze={
                    isReviewedDrillReturn || finishedDrill
                      ? handleViewDrillReview
                      : handleAnalyzeDrill
                  }
                  analyzeEnabled={moveHistory.length > 0}
                  isPreparing={isPreparingAnalysis}
                  disabled={isStartingGame || isLeavingDrill}
                  errorMessage={movesError ?? analyzeError}
                  errorAction={backToOpeningButton}
                />
              )}
              {!hasDrillStopActions && !isGameActive && movesError && (
                <div className="chess-start-error" role="alert">
                  <p>{movesError}</p>
                  {backToOpeningButton}
                </div>
              )}
              {isActiveDrill && drillClearStatus === "none" && drillFallbackText && (
                <p className="drill-guide" role="note">
                  {drillFallbackText}
                </p>
              )}
              {drillGuide && <DrillGuide reply={drillReply} moves={drillGuide} />}
              {(isActiveDrill || isReplacingClearedDrill) && drillClearStatus !== "none" && (
                <DrillClearStrip
                  status={drillClearStatus}
                  runText={drillRecap?.runText ?? null}
                  tallyText={drillRecap?.tallyText ?? null}
                  notice={
                    isClearNoticeShown ? { ...clearNotice, best: announcedBest } : null
                  }
                  onAgain={handleClearedDrillAgain}
                  againLabel={nextDrillLabel}
                  againPending={isDrillDeltaPending}
                  onSeeReplies={
                    hasReplyTree && drillClearStatus === "saved"
                      ? handleFinishClearedDrill
                      : undefined
                  }
                  isSeeRepliesDisabled={
                    isRevertPending ||
                    showRevertWarning ||
                    chess.isGameOver() ||
                    isDrillGradePending(moveHistory, drillAcceptedPly, playerColor)
                  }
                  disabled={isStartingGame || isLeavingDrill}
                />
              )}
              {isGameActive && drillOpeningKey && engineMessage && !isStoppedDrill && (
                <div className="chess-start-error" role="alert">
                  <p>{engineMessage}</p>
                  <div className="chess-post-game-actions">
                    {canRetryDrillSteering && (
                      <button
                        className="chess-button primary"
                        type="button"
                        onClick={handleRetryDrillSteering}
                      >
                        Retry
                      </button>
                    )}
                    {drillState !== "converted" && (
                      <button
                        className="chess-button"
                        type="button"
                        onClick={handleResignClick}
                      >
                        Abandon
                      </button>
                    )}
                  </div>
                </div>
              )}
              {isGameActive && !isStoppedDrill && !isPlayersTurn && (
                <span className="turn-label">
                  <span>
                    Waiting<span className="turn-label__detail"> for opponent</span>
                  </span>
                  <span className="turn-label-spinner" aria-hidden="true" />
                </span>
              )}
              <ConnectedMoveList
                onNavigate={handleNavigate}
                messages={moveMessages}
                onRevealSrsFail={handleRevealSrsFail}
                revealedSrsFailIndex={reviewFailModal?.moveIndex ?? null}
                onResign={handleResignClick}
                isResignDisabled={!isGameActive || chess.isGameOver()}
                onRevert={handleRevertClick}
                isRevertDisabled={
                  moveHistory.length === 0 ||
                  chess.isGameOver() ||
                  // A stopped drill is over, and the banner still names the move.
                  isStoppedDrill ||
                  (!isRated &&
                    !isPracticeContinuation &&
                    !canTransitionMoveLine)
                }
                onFlipBoard={flipBoard}
                onCopyPosition={handleCopyPosition}
                onReset={handleReset}
                isGameActive={isGameActive}
                isInteractionDisabled={isRevertPending}
                suppressKeyboardNavigation={drillTab === "replies"}
                materialFen={controlsMaterialFen}
              />
              {isGameActive && !isStoppedDrill && isPlayersTurn && (
                <span className="turn-label">Your turn</span>
              )}
              <MaterialDisplay fen={displayedFen} perspective={playerColor} />
            </MovesColumnPane>
            {drillTab && (
              <MovesColumnPane
                id={drillTabsId}
                tab="replies"
                selectedTab={drillTab}
                sessionId={sessionId}
              >
                <DrillReplyTree
                  openingName={drillAnchorName}
                  tree={drillReview?.tree ?? NO_REPLY_TREE}
                  view={drillReview?.view ?? NEW_REPLY_TREE_VIEW}
                  errorMessage={drillTabError("replies")}
                  focusMove={drillFocusMove}
                  hasFocus={drillFocus !== null}
                  exhaustedFocusFens={drillReview?.exhaustedFocusFens ?? NO_FENS}
                  disabled={isStartingGame || isLeavingDrill || isPreparingAnalysis}
                  onViewChange={handleReplyTreeView}
                  onRefresh={handleRefreshReplies}
                  onBackToMoves={handleBackToMoves}
                  onBackToOpening={handleBackToOpening}
                  onDrillReply={handleDrillReply}
                  onExplore={handleExploreReply}
                />
              </MovesColumnPane>
            )}
          </div>

          {isNarrow && hasOpenings && (
            <OpeningsBar
              // A new game or drill starts with the list closed.
              key={sessionId ?? "no-session"}
              lineage={openingLineage}
              startPly={openingLineageStartPly}
              scoreChanges={openingScoreChanges}
              scoreStatus={openingScoreStatus}
              pendingScoreIndices={openingLineagePendingScoreIndices}
              variationSlot={drillContext(true)}
              variationPlaceholder={drillContext(false)}
            />
          )}
        </div>

        <AnalysisEffects
          appendMoveMessage={appendMoveMessage}
          setBlunderAlert={setBlunderAlert}
          setShowFlash={setShowFlash}
          setResolvedReview={setResolvedReview}
          onSrsFail={triggerSrsFailSpotlight}
          coordinator={coordinator}
        />
      </section>
    </AnalysisStoreProvider>
  );
};

export default ChessGame;
