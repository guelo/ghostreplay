import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { useEffect } from "react";
import { Chess } from "chess.js";
import { cleanup } from "@testing-library/react";
import { render, screen, fireEvent, waitFor, act, within } from "../test/utils";
import ChessGame from "./ChessGame";
import { A46_FEN, CYCLIC_LINE, E4_C5_FEN, NF3_D4_FEN, NF3_D4_LINE, fenAfter } from "../openings/__fixtures__/drillLines";
import { useDrillTallyStore } from "../stores/drillTallyStore";
import { useDrillReviewStore } from "../stores/drillReviewStore";
import { useGameStore } from "../stores/useGameStore";
import { makeReplyTree } from "../test/replyTreeFixture";
import { STARTING_FEN, MAIA_ELO_BINS, MAIA_BOT_NAMES } from "./chess-game/config";
import { setMatchMedia } from "../test/setup";
import { GAME_MOBILE_QUERY } from "../styles/breakpoints";
import {
  DRILL_CLEAR_FANFARE_HOLD_MS,
  END_GAME_FANFARE_SHRINK_MS,
} from "./chess-game/ui/EndGameFanfare";
import { SRS_FAIL_SHRINK_MS } from "./chess-game/ui/SrsFailSpotlight";
import type { AnalysisResult } from "../hooks/useMoveAnalysis";
import { ApiError } from "../utils/api";

const expiryError = () => new ApiError("Request failed", {
  status: 410, code: "http_410", details: { error_code: "OPPONENT_SESSION_EXPIRED" },
});

const startGameMock = vi.fn();
const endGameMock = vi.fn();
const uploadSessionMovesMock = vi.fn();
const getNextOpponentMoveMock = vi.fn();
const failDrillMock = vi.fn();
const checkDrillRouteMock = vi.fn();
const naturalEndDrillMock = vi.fn();
const abandonDrillMock = vi.fn();
const clearDrillMock = vi.fn();
const getDrillProgressMock = vi.fn(async (): Promise<unknown> => ({ variations: {} }));
const startDrillMock = vi.fn();
const getOpeningRootsMock = vi.fn();
const recordBlunderMock = vi.fn();
const recordManualBlunderMock = vi.fn();
const reviewSrsBlunderMock = vi.fn();
const fetchCurrentRatingMock = vi.fn();
const getStatsAchievementsMock = vi.fn();
const fetchSessionOpeningsMock = vi.fn();
const fetchOpeningStreakRecordsMock = vi.fn();
const fetchAnalysisMock = vi.fn();
const pollFreshOpeningDeltaMock = vi.fn();
const getOpeningDeltaPollSnapshotMock = vi.fn();
const audioPlayMock = vi.fn();
const audioCtorSpy = vi.fn();
const captureEventMock = vi.fn();

vi.mock("../analytics/posthog", () => ({
  captureEvent: (...args: unknown[]) => captureEventMock(...args),
}));

// Spread the real module so ApiError/errorCodeOf stay intact — the
// coordinator-owned DecisionOwner (g-2m0p) depends on them for retry
// classification; only the listed endpoints are spied.
vi.mock("../utils/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../utils/api")>();
  return {
    ...actual,
    startGame: (...args: unknown[]) => startGameMock(...args),
    endGame: (...args: unknown[]) => endGameMock(...args),
    uploadSessionMoves: (...args: unknown[]) => uploadSessionMovesMock(...args),
    newClientRequestId: () => "final-request-123",
    getNextOpponentMove: (...args: unknown[]) => getNextOpponentMoveMock(...args),
    failDrill: (...args: unknown[]) => failDrillMock(...args),
    checkDrillRoute: (...args: unknown[]) => checkDrillRouteMock(...args),
    naturalEndDrill: (...args: unknown[]) => naturalEndDrillMock(...args),
    abandonDrill: (...args: unknown[]) => abandonDrillMock(...args),
    clearDrill: (...args: unknown[]) => clearDrillMock(...args),
    getDrillProgress: () => getDrillProgressMock(),
    getDrillReplyTree: (...args: unknown[]) => getDrillReplyTreeMock(...args),
    startDrill: (...args: unknown[]) => startDrillMock(...args),
    getOpeningRoots: (...args: unknown[]) => getOpeningRootsMock(...args),
    fetchCurrentRating: (...args: unknown[]) => fetchCurrentRatingMock(...args),
    getStatsAchievements: (...args: unknown[]) => getStatsAchievementsMock(...args),
    recordBlunder: (...args: unknown[]) => recordBlunderMock(...args),
    recordManualBlunder: (...args: unknown[]) => recordManualBlunderMock(...args),
    reviewSrsBlunder: (...args: unknown[]) => reviewSrsBlunderMock(...args),
    // The live opening-lineage hook (useSessionOpenings) calls this; without an
    // override it would fall through to the real network helper in every test.
    fetchSessionOpenings: (...args: unknown[]) =>
      fetchSessionOpeningsMock(...args),
    fetchOpeningStreakRecords: (...args: unknown[]) =>
      fetchOpeningStreakRecordsMock(...args),
    // The post-game accuracy row (useSessionAccuracy) polls this at game end.
    fetchAnalysis: (...args: unknown[]) => fetchAnalysisMock(...args),
  };
});

// The drill accuracy-fail handler fires the reconcile-poll (g-fix-end-latency).
// The api mock above spreads importOriginal, so the real helper would hit the
// network — stub it as a spy and assert it fires with the failing session id.
vi.mock("../utils/openingDeltaPoll", () => ({
  pollFreshOpeningDelta: (...args: unknown[]) =>
    pollFreshOpeningDeltaMock(...args),
  getOpeningDeltaPollSnapshot: (...args: unknown[]) =>
    getOpeningDeltaPollSnapshotMock(...args),
  getOpeningDeltaVisibility: () => "visible",
  abortOpeningDeltaPolls: () => {},
}));

const evaluatePositionMock = vi.fn();
const getDrillReplyTreeMock = vi.fn();
const lookupOpeningByFenMock = vi.fn();
let stockfishStatus = "ready";

vi.mock("../hooks/useStockfishEngine", () => ({
  useStockfishEngine: () => ({
    status: stockfishStatus,
    error: null,
    info: [],
    isThinking: false,
    evaluatePosition: evaluatePositionMock,
    resetEngine: vi.fn(),
  }),
}));

vi.mock("../openings/openingBook", () => ({
  lookupOpeningByFen: (...args: unknown[]) => lookupOpeningByFenMock(...args),
  prewarmOpeningBook: () => {},
}));

// Mutable router state so individual tests can supply location.state (e.g. the
// "return from drill analysis" marker) and assert replace navigation.
let mockLocation: { state: unknown; pathname: string } = {
  state: null,
  pathname: "/play",
};
const mockNavigate = vi.fn();
vi.mock("react-router-dom", () => ({
  useLocation: () => mockLocation,
  useNavigate: () => mockNavigate,
  // The expanded opening-lineage card renders a "View in Openings" Link footer.
  Link: ({
    to,
    children,
    ...rest
  }: {
    to: string;
    children?: import("react").ReactNode;
    className?: string;
  }) => (
    <a href={to} {...rest}>
      {children}
    </a>
  ),
}));

import { gameAnalysisStore } from "../stores/createAnalysisStore";
import { useDrillAnalysisStore } from "../stores/drillAnalysisStore";
import {
  DecisionOwner,
  type DecisionOwnerGameState,
} from "../services/DecisionOwner";
import type {
  AnalysisOutcome,
  LineSyncDiagnostic,
} from "../services/GameAnalysisCoordinator";
import { drillEvalsFromAnalysis, gradeDrillMove } from "../workers/analysisUtils";
import { resetOpeningRootsCacheForTests } from "../openings/openingRootsLoader";

// Fresh coordinator-lifetime DecisionOwner per test (g-2m0p). The controller
// registers blunder-context/SRS on this owner; AnalysisEffects leases its UI
// callbacks onto it; the store bridge below routes resolved analyses into it.
const createTestDecisionOwner = () =>
  new DecisionOwner({
    getGameState: (): DecisionOwnerGameState => {
      const s = useGameStore.getState();
      return {
        sessionId: s.sessionId,
        isGameActive: s.isGameActive,
        isPracticeContinuation: s.isPracticeContinuation,
        playerColor: s.playerColor,
        moveHistory: s.moveHistory,
      };
    },
  });

/** The live FEN after 1.e4 — the position an opponent-reached root confirmation is
 *  about, and what the barrier's staleness guard compares against. */
const E4_FEN = (() => {
  const board = new Chess();
  board.move("e4");
  return board.fen();
})();

/**
 * A served route move that REACHES the drill root. Serving it transitions nothing:
 * the client must apply it and then confirm before the drill is root-reached.
 */
const openingRootPendingResponse = (decisionId: string | null = "decision-1") => ({
  mode: "ghost" as const,
  move: { uci: "e2e4", san: "e4" },
  target_blunder_id: null,
  decision_source: "ghost_path" as const,
  ...(decisionId === null ? {} : { decision_id: decisionId }),
  drill_route: {
    status: "root_pending" as const,
    target_fen: E4_FEN,
    resulting_fen: E4_FEN,
    plies_to_target: 0,
    reaches_root: true,
  },
});

const benignResult = (moveIndex: number, uci: string): AnalysisResult => ({
  id: `auto-${moveIndex}`,
  move: uci,
  bestMove: uci,
  bestLine: null,
  bestEval: 0,
  playedEval: 0,
  currentPositionEval: 0,
  playedEvalMate: null,
  currentPositionEvalMate: null,
  moveIndex,
  delta: 0,
  classification: "good",
  blunder: false,
  recordable: false,
});

const mockAnalyzeMove = vi.fn();
let capturedOutcomeListener: ((o: unknown) => void) | null = null;
let mockUploadCommitSessionId: string | null = null;
let mockUploadCommitRevision = 0;
const mockUploadCommitListeners = new Set<() => void>();
let mockLineSyncDiagnostic: LineSyncDiagnostic | null = null;
let mockCanTransitionMoveLine = true;
const mockLineSyncDiagnosticListeners = new Set<() => void>();

const emitUploadCommit = (sessionId: string) => {
  if (sessionId === mockUploadCommitSessionId) {
    mockUploadCommitRevision += 1;
  }
  for (const listener of mockUploadCommitListeners) listener();
};

const mockCoordinator = {
  analyzeMove: mockAnalyzeMove,
  waitForAnalysis: vi.fn((moveIndex: number) => {
    const analysis = gameAnalysisStore.getState().analysisMap.get(moveIndex);
    return analysis
      ? Promise.resolve(analysis)
      : Promise.reject(new Error("Analysis was not scheduled for this move"));
  }),
  // Default delegates to waitForAnalysis + the REAL gradeDrillMove so existing
  // post-root tests (which mock waitForAnalysis) drive grading unchanged. Tests
  // exercising the position-truth channel override this per call.
  waitForDrillGrade: vi.fn(),
  restartAnalysisWorker: vi.fn(),
  clearAnalysis: vi.fn(),
  // Session changes drive the owner's full reset (in production via emitReset);
  // the mock routes them directly so blunderReserved/frontier reset between games.
  startSession: vi.fn((sessionId: string) => {
    mockUploadCommitSessionId = sessionId;
    mockUploadCommitRevision = 0;
    mockCanTransitionMoveLine = true;
    for (const listener of mockUploadCommitListeners) listener();
    for (const listener of mockLineSyncDiagnosticListeners) listener();
    mockCoordinator.decisionOwner.handleReset({ generation: 0, sessionId: null });
  }),
  clearSession: vi.fn(() => {
    mockUploadCommitSessionId = null;
    mockUploadCommitRevision = 0;
    mockCanTransitionMoveLine = false;
    for (const listener of mockUploadCommitListeners) listener();
    for (const listener of mockLineSyncDiagnosticListeners) listener();
    mockCoordinator.decisionOwner.handleReset({ generation: 0, sessionId: null });
  }),
  flushPendingUploads: vi.fn().mockResolvedValue(undefined),
  stopSessionUploads: vi.fn(() => {
    mockCanTransitionMoveLine = false;
    for (const listener of mockLineSyncDiagnosticListeners) listener();
  }),
  resumeSessionUploads: vi.fn(() => {
    mockCanTransitionMoveLine = true;
    for (const listener of mockLineSyncDiagnosticListeners) listener();
  }),
  settleWithin: vi.fn().mockResolvedValue(undefined),
  ensurePendingAnalysis: vi.fn().mockReturnValue(false),
  getLineRevision: vi.fn(() => useGameStore.getState().moveLineRevision),
  armLateEvaluationRepair: vi.fn().mockReturnValue(false),
  releaseLateEvaluationRepair: vi.fn(),
  cancelLateEvaluationRepair: vi.fn(),
  get sessionId() {
    return mockUploadCommitSessionId;
  },
  getUploadCommitRevision: vi.fn((sessionId: string | null) =>
    sessionId !== null && sessionId === mockUploadCommitSessionId
      ? mockUploadCommitRevision
      : 0,
  ),
  addUploadCommitListener: vi.fn((listener: () => void) => {
    mockUploadCommitListeners.add(listener);
    return () => mockUploadCommitListeners.delete(listener);
  }),
  getOpeningBoundaryRevision: vi.fn(() => 0),
  getOpeningBoundarySnapshot: vi.fn(() => null),
  addOpeningBoundaryListener: vi.fn(() => () => {}),
  getLineSyncDiagnostic: vi.fn(() => mockLineSyncDiagnostic),
  canTransitionMoveLine: vi.fn(() => mockCanTransitionMoveLine),
  transitionMoveLine: vi.fn((_afterPly: number) => false),
  addLineSyncDiagnosticListener: vi.fn((listener: () => void) => {
    mockLineSyncDiagnosticListeners.add(listener);
    return () => mockLineSyncDiagnosticListeners.delete(listener);
  }),
  store: gameAnalysisStore,
  markSkipped: vi.fn(),
  pruneFromMoveIndex: vi.fn((k: number) =>
    mockCoordinator.decisionOwner.handleReset({ generation: 0, sessionId: null, fromMoveIndex: k }),
  ),
  // Tracks the live store session id: the g-2nrn final-upload guard requires the
  // coordinator epoch and the store to agree before it stops uploads, so a
  // hardcoded null here would make every terminal path bail out.
  getEpoch: vi.fn(() => ({
    generation: 0,
    sessionId: useGameStore.getState().sessionId,
  })),
  addAnalysisResetListener: vi.fn(() => () => {}),
  addAnalysisOutcomeListener: vi.fn(() => () => {}),
  decisionOwner: createTestDecisionOwner(),
};

vi.mock("../contexts/useGameAnalysisCoordinator", () => ({
  useGameAnalysisCoordinator: () => mockCoordinator,
}));

// The default waitForDrillGrade: delegate to whatever waitForAnalysis is mocked
// to return for the move and grade it with the real comparator, mirroring the
// coordinator's worker-fallback path. Re-applied in beforeEach so a per-test
// override never leaks.
const defaultWaitForDrillGrade = async (
  moveIndex: number,
  playedMoveUci: string,
  strictnessCp: number,
) => {
  const analysis = await mockCoordinator.waitForAnalysis(moveIndex);
  return {
    grade: gradeDrillMove(analysis.delta, strictnessCp, analysis.bestMove === playedMoveUci),
    bestMove: analysis.bestMove,
    source: "worker" as const,
    lossCp: analysis.delta,
    evals: drillEvalsFromAnalysis(analysis, moveIndex),
  };
};

// Production resolveAnalysisResult both writes the store AND emits a `resolved`
// outcome into the coordinator-owned DecisionOwner. These integration tests
// simulate resolution by writing the store directly, so this bridge routes store
// writes into the owner (keyed by the controller's synthetic requestId so the
// BlunderContext lookup matches), draining earlier indices as benign `resolved`
// to advance the recording frontier (the owner treats `skipped`/`failed` as
// provisional-blocking, so terminal resolves are required to advance).
let bridgeLastEmittedIndex = -1;
const bridgeEmittedIndices = new Set<number>();
gameAnalysisStore.subscribe((state, prev) => {
  if (state.lastAnalysis === prev.lastAnalysis) return;
  const r = state.lastAnalysis;
  if (!r || r.moveIndex === null) return;
  const moveIndex = r.moveIndex;
  // Defer so the controller's post-analyzeMove context registration runs first
  // (the mock resolves synchronously inside analyzeMove).
  queueMicrotask(() => {
    const owner = mockCoordinator.decisionOwner;
    if (bridgeEmittedIndices.has(moveIndex)) return;
    bridgeEmittedIndices.add(moveIndex);
    const moveHistory = useGameStore.getState().moveHistory;
    // Mirror the controller's key: `analyzeMove() ?? synthetic`. Find the id the
    // analyzeMove mock returned for this index; fall back to the synthetic id.
    let returned: string | undefined;
    const calls = mockAnalyzeMove.mock.calls;
    for (let i = calls.length - 1; i >= 0; i--) {
      if (calls[i][3] === moveIndex) {
        returned = mockAnalyzeMove.mock.results[i]?.value as string | undefined;
        break;
      }
    }
    const uci = moveHistory[moveIndex]?.uci;
    const requestId =
      returned ?? (uci ? `analysis-${moveIndex}-${uci}` : r.id);
    for (let i = bridgeLastEmittedIndex + 1; i < moveIndex; i++) {
      owner.handleOutcome({
        seq: 0, generation: 0, sessionId: null,
        moveIndex: i, requestId: `auto-${i}`, status: "resolved",
        result: benignResult(i, moveHistory[i]?.uci ?? "0000"),
      });
    }
    owner.handleOutcome({
      seq: 0, generation: 0, sessionId: null,
      moveIndex, requestId, status: "resolved",
      result: { ...r, id: requestId },
    });
    bridgeLastEmittedIndex = Math.max(bridgeLastEmittedIndex, moveIndex);
  });
});

// Capture onPieceDrop from the Chessboard mock so tests can simulate moves
let capturedPieceDrop:
  | ((args: { sourceSquare: string; targetSquare: string }) => boolean)
  | null = null;
let capturedSquareClick: ((args: { square: string }) => void) | null = null;
let chessboardMountCount = 0;

vi.mock("react-chessboard", () => ({
  defaultPieces: {
    wK: () => <svg data-testid="piece-wK" />,
    bK: () => <svg data-testid="piece-bK" />,
  },
  Chessboard: ({ options }: { options: Record<string, unknown> }) => {
    useEffect(() => {
      chessboardMountCount += 1;
    }, []);
    capturedPieceDrop = options.onPieceDrop as typeof capturedPieceDrop;
    capturedSquareClick = options.onSquareClick as typeof capturedSquareClick;
    return (
      <div
        data-testid="chessboard"
        data-orientation={options.boardOrientation as string}
        data-position={options.position as string}
        data-allow-dragging={String(options.allowDragging)}
        data-arrow-count={String(((options.arrows as unknown[] | undefined) ?? []).length)}
        data-arrows={JSON.stringify(options.arrows ?? [])}
      />
    );
  },
}));

const initialGameStoreState = useGameStore.getInitialState();

const makeAnalysisPayload = (accuracy: number | null, isComplete: boolean) => ({
  session_id: "s",
  pgn: null,
  result: "1-0",
  moves: [],
  summary: {
    blunders: 0,
    mistakes: 0,
    inaccuracies: 0,
    average_centipawn_loss: 12,
    accuracy,
  },
  expected_total_moves: 2,
  analyzed_moves: isComplete ? 2 : 1,
  is_complete: isComplete,
  player_color: "white",
});

beforeEach(() => {
  chessboardMountCount = 0;
  stockfishStatus = "ready";
  naturalEndDrillMock.mockReset();
  mockLocation = { state: null, pathname: "/play" };
  mockNavigate.mockReset();
  useDrillAnalysisStore.getState().clear();
  useGameStore.setState(initialGameStoreState, true);
  mockUploadCommitSessionId = null;
  mockUploadCommitRevision = 0;
  mockUploadCommitListeners.clear();
  mockLineSyncDiagnostic = null;
  mockCanTransitionMoveLine = true;
  mockLineSyncDiagnosticListeners.clear();
  mockCoordinator.getUploadCommitRevision.mockClear();
  mockCoordinator.addUploadCommitListener.mockClear();
  mockCoordinator.getLineSyncDiagnostic.mockClear();
  mockCoordinator.addLineSyncDiagnosticListener.mockClear();
  // Isolate persisted drill prefs between tests — a successful drill start
  // writes ghostreplay_drill_prefs, which would otherwise leak into tests whose
  // overlay prefill reads it (e.g. the remount engine-ELO persistence test).
  localStorage.clear();
  // Fresh owner per test so blunderReserved/frontier/outbox don't leak across
  // tests; bind the direct-emit helper used by a few tests to it.
  mockCoordinator.decisionOwner = createTestDecisionOwner();
  capturedOutcomeListener = (o: unknown) =>
    mockCoordinator.decisionOwner.handleOutcome(o as AnalysisOutcome);
  bridgeLastEmittedIndex = -1;
  bridgeEmittedIndices.clear();
  mockCoordinator.addAnalysisOutcomeListener.mockClear();
  mockCoordinator.flushPendingUploads.mockClear();
  mockCoordinator.flushPendingUploads.mockResolvedValue(undefined);
  mockCoordinator.stopSessionUploads.mockClear();
  mockCoordinator.ensurePendingAnalysis.mockClear();
  mockCoordinator.ensurePendingAnalysis.mockReturnValue(false);
  mockCoordinator.getLineRevision.mockClear();
  // Restore the delegating drill-grade default so a per-test override never leaks.
  mockCoordinator.waitForDrillGrade.mockReset();
  mockCoordinator.waitForDrillGrade.mockImplementation(defaultWaitForDrillGrade);
  gameAnalysisStore.getState().clearAll();
  gameAnalysisStore.getState().setStatus("ready");
  class MockAudio {
    preload = "auto";
    currentTime = 0;

    play() {
      return Promise.resolve();
    }
  }
  vi.stubGlobal("Audio", MockAudio);
  fetchCurrentRatingMock.mockReset();
  fetchSessionOpeningsMock.mockReset();
  fetchSessionOpeningsMock.mockResolvedValue({
    player_color: "white",
    lineage: [],
    start_ply: 1,
  });
  fetchOpeningStreakRecordsMock.mockReset();
  // Never settles by default, so tests that ignore the records get no late state
  // update from them. The best-streak tests supply their own responses.
  fetchOpeningStreakRecordsMock.mockReturnValue(new Promise(() => {}));
  fetchAnalysisMock.mockReset();
  // Completed-but-unmeasurable is the quiet default: one request, no poll, and
  // no accuracy row, so tests that predate g-frlfp see exactly what they did.
  fetchAnalysisMock.mockResolvedValue(makeAnalysisPayload(null, true));
  captureEventMock.mockReset();
  getOpeningDeltaPollSnapshotMock.mockReset();
  getOpeningDeltaPollSnapshotMock.mockReturnValue(null);
  getStatsAchievementsMock.mockReset();
  getStatsAchievementsMock.mockResolvedValue({
    perfect_streak: { personal_best: 0 },
  });
  fetchCurrentRatingMock.mockResolvedValue({
    current_rating: 1200,
    is_provisional: true,
    games_played: 0,
  });
});

describe("ChessGame start flow", () => {
  beforeEach(() => {
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    failDrillMock.mockReset();
    checkDrillRouteMock.mockReset();
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.restartAnalysisWorker.mockReset();
    mockCoordinator.waitForAnalysis.mockImplementation((moveIndex: number) => {
      const analysis = gameAnalysisStore.getState().analysisMap.get(moveIndex);
      return analysis
        ? Promise.resolve(analysis)
        : Promise.reject(new Error("Analysis was not scheduled for this move"));
    });
    startDrillMock.mockReset();
    getOpeningRootsMock.mockReset();
    // The live opening-lineage derivation (g-a5v3) loads the root registry on
    // every mount, so it needs a well-behaved default; tests that care about
    // specific roots override it. The module-level registry cache is dropped
    // too, or the first test's roots would leak into every later test.
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();
    pollFreshOpeningDeltaMock.mockReset();
    getOpeningDeltaPollSnapshotMock.mockReset();
    getOpeningDeltaPollSnapshotMock.mockReturnValue(null);
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
    failDrillMock.mockResolvedValue({
      session_id: "session-characterization",
      mode: "drill",
      drill_state: "failed",
      opening_key: "target-fen",
      opening_name: "Target",
      opening_family: "Target",
      eco: null,
      depth: 1,
      player_color: "white",
      engine_elo: 1500,
      strictness: "standard",
      strictness_cp: 25,
      is_rated: false,
      rated_start_ply: null,
      normal_started_at: null,
      converted_at: null,
      terminal_reason: "accuracy",
    });
    // Default: backend returns engine-mode move
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("defaults to random color on Play", async () => {
    // Math.random is called multiple times: sampleEloBin on mount, sampleEloBin
    // when opening the overlay, and once for color resolution in handleNewGame.
    // Return 0.9 for all calls so the color resolves to "black" (0.9 >= 0.5).
    vi.spyOn(Math, "random").mockReturnValue(0.9);
    startGameMock.mockResolvedValueOnce({
      session_id: "session-123",
      engine_elo: 1500,
      player_color: "black",
    });

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play random/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalledWith(
        expect.any(Number),
        "black",
      );
    });

    await waitFor(() => {
      expect(screen.getByTestId("chessboard")).toHaveAttribute(
        "data-orientation",
        "black",
      );
    });
  });

  it("calls unified opponent-move endpoint when playing as black", async () => {
    const STARTING_FEN =
      "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
    startGameMock.mockResolvedValueOnce({
      session_id: "session-456",
      engine_elo: 1500,
      player_color: "black",
    });

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play black/i }));

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledWith(
        "session-456",
        STARTING_FEN,
        [],
      );
    });
  });
});

/** The move lines of the drill-stop banner, in order. */
const drillCorrectionMoves = () =>
  [...document.querySelectorAll(".drill-stop-banner__move")].map(
    (line) => line.textContent,
  );

/** The move list's button for a move; the stop banner can show the same SAN. */
const moveListButton = (san: string): HTMLElement =>
  screen
    .getAllByText(san)
    .map((element) => element.closest("button"))
    .find((button) => button !== null) as HTMLElement;

describe("ChessGame characterization safeguards", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    checkDrillRouteMock.mockReset();
    abandonDrillMock.mockReset();
    // The real post-fix response for a STOPPED drill: the server preserves the
    // terminal outcome across abandon (g-drill-failed-overwrite). The client
    // store's drillState is its own lifecycle sentinel and must still land on
    // "abandoned" — that mapping is what these tests exercise.
    abandonDrillMock.mockResolvedValue({ drill_state: "failed" });
    // An accuracy stop reads this response before it presents anything, so every
    // test needs one of its own rather than whatever an earlier test left behind.
    failDrillMock.mockReset();
    failDrillMock.mockResolvedValue({
      session_id: "session-characterization",
      drill_state: "failed",
      terminal_reason: "accuracy",
      opening_score_changes: null,
    });
    mockCoordinator.clearSession.mockClear();
    useDrillAnalysisStore.getState().clear();
    startDrillMock.mockReset();
    getOpeningRootsMock.mockReset();
    // The live opening-lineage derivation (g-a5v3) loads the root registry on
    // every mount, so it needs a well-behaved default; tests that care about
    // specific roots override it. The module-level registry cache is dropped
    // too, or the first test's roots would leak into every later test.
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;
    capturedSquareClick = null;

    endGameMock.mockResolvedValue({});
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const startGameAsWhite = async (
    onViewAnalysis?: (sessionId: string | null) => void,
  ) => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      engine_elo: 1500,
      player_color: "white",
    });

    render(<ChessGame onViewAnalysis={onViewAnalysis} />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });
  };

  it("keeps live pieces draggable when analysis engine readiness is degraded", async () => {
    stockfishStatus = "error";
    await startGameAsWhite();

    expect(screen.getByText("Your turn")).toBeInTheDocument();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-allow-dragging",
      "true",
    );
  });

  it("offers only new-session recovery for a failed move-line transition", async () => {
    useGameStore.setState({
      sessionId: "session-line-sync",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: STARTING_FEN,
    });

    await act(async () => {
      render(<ChessGame />);
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    act(() => {
      mockLineSyncDiagnostic = "move_line_sync_failed";
      for (const listener of mockLineSyncDiagnosticListeners) listener();
    });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "The saved move line could not be synchronized.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Start new game" }));
    await waitFor(() => expect(startGameMock).toHaveBeenCalledOnce());
  });

  it("shows the drilling label while a drill is active or at root, but not once converted", async () => {
    await startGameAsWhite();

    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillOpeningName: "Sicilian Defense",
        drillState: "active",
      });
    });
    await waitFor(() => {
      expect(screen.getByText("Drilling:")).toBeInTheDocument();
    });
    expect(screen.getByText("Sicilian Defense")).toBeInTheDocument();

    act(() => {
      useGameStore.setState({ drillState: "root_reached" });
    });
    await waitFor(() => {
      expect(screen.getByText("Drilling:")).toBeInTheDocument();
    });

    // A converted drill is normal rated play — the drilling label must clear.
    act(() => {
      useGameStore.setState({ drillState: "converted" });
    });
    await waitFor(() => {
      expect(screen.queryByText("Drilling:")).not.toBeInTheDocument();
    });
  });

  it("starts live drill play after a player-reached root before requesting the next opponent move", async () => {
    await startGameAsWhite();

    const line = new Chess();
    line.move("e4");
    const rootFen = line.fen();
    act(() => {
      useGameStore.setState({
        drillOpeningKey: rootFen,
        drillState: "active",
      });
    });
    checkDrillRouteMock.mockResolvedValueOnce({
      status: "root_reached",
      current_fen: rootFen,
      target_fen: rootFen,
      suggestions: [],
    });
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => undefined));

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledWith(
        "session-characterization",
        rootFen,
        ["e2e4"],
      );
    });
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
    // This call IS the boundary confirmation for a player arrival, and the drill
    // cannot advance until it settles — so it is bounded like the opponent one.
    expect(checkDrillRouteMock).toHaveBeenCalledWith(
      "session-characterization",
      expect.objectContaining({ current_ply: 1, played_uci: "e2e4" }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("starts live drill play after an opponent-reached root without an immediate opponent move", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      engine_elo: 1500,
      player_color: "black",
    });
    // Hold the opponent response so the drill can be armed before it lands — the
    // confirmation's staleness guard requires a live drill to act on.
    let serveRootReachingMove!: (response: unknown) => void;
    getNextOpponentMoveMock.mockReturnValueOnce(
      new Promise((resolve) => {
        serveRootReachingMove = resolve;
      }),
    );
    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play black/i }));

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    });
    act(() => {
      useGameStore.setState({
        drillOpeningKey: E4_FEN,
        drillState: "active",
      });
    });
    // The serve does not transition; only this confirmation does.
    checkDrillRouteMock.mockResolvedValueOnce({
      status: "root_reached",
      current_fen: E4_FEN,
      target_fen: E4_FEN,
      suggestions: [],
      drill_root_reached_ply: 1,
    });

    await act(async () => {
      serveRootReachingMove(openingRootPendingResponse());
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(screen.getByText("Opening Guide")).toBeInTheDocument();
    expect(screen.queryByText("Replay Ghost")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /toggle ghost info/i }),
    ).not.toBeInTheDocument();
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);

    getNextOpponentMoveMock.mockResolvedValueOnce({
      mode: "engine",
      move: { uci: "g1f3", san: "Nf3" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    (mockCoordinator.waitForAnalysis as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      id: "analysis-e5",
      move: "e7e5",
      bestMove: "e7e5",
      bestEval: 10,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 1,
      delta: 0,
      classification: "best",
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e7", targetSquare: "e5" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    });
  });

  // --- Two-phase drill root confirmation (g-root-confirm-cutover) -----------
  //
  // Serving a root-reaching route move transitions nothing. The client applies
  // it, then confirms the resulting position; until that succeeds the drill is
  // NOT root-reached and gameplay is barred. These drive the whole barrier
  // through the real component.

  /**
   * Start a drill as black, serve the root-reaching route move, and return once
   * the confirmation this triggers is in flight (or settled, if its mock
   * settles). The drill is armed after the request is issued but before the
   * response lands, which is the only ordering that reaches applyGhostMove with
   * a live drill in this harness.
   */
  const serveRootReachingRouteMove = async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      engine_elo: 1500,
      player_color: "black",
    });
    let serve!: (response: unknown) => void;
    getNextOpponentMoveMock.mockReturnValueOnce(
      new Promise((resolve) => {
        serve = resolve;
      }),
    );

    const view = render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play black/i }));
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    });

    act(() => {
      useGameStore.setState({
        drillOpeningKey: E4_FEN,
        drillState: "active",
      });
    });

    await act(async () => {
      serve(openingRootPendingResponse());
    });

    return view;
  };

  const rootReachedRouteResponse = {
    status: "root_reached",
    current_fen: E4_FEN,
    target_fen: E4_FEN,
    suggestions: [],
    drill_root_reached_ply: 1,
  };

  /** A promise the test settles by hand, plus its settlers. */
  const deferred = () => {
    let resolve!: (value: unknown) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    });
    // Attached so an eventual rejection is never an unhandled one.
    promise.catch(() => undefined);
    return { promise, resolve, reject };
  };

  it("confirms the applied root against the served decision, under a bounded signal", async () => {
    checkDrillRouteMock.mockResolvedValueOnce(rootReachedRouteResponse);

    await serveRootReachingRouteMove();

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(checkDrillRouteMock).toHaveBeenCalledWith(
      "session-characterization",
      {
        current_fen: E4_FEN,
        current_ply: 1,
        decision_id: "decision-1",
      },
      // Unbounded, this POST would block the board indefinitely.
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(screen.getByText("Opening Guide")).toBeInTheDocument();
    act(() => {
      useGameStore.setState({ drillState: "converted" });
    });
    expect(screen.getByText("Opening Guide")).toBeInTheDocument();
  });

  it("bars gameplay while the confirmation is in flight, offering only Abandon", async () => {
    const confirmation = deferred();
    checkDrillRouteMock.mockReturnValueOnce(confirmation.promise);

    await serveRootReachingRouteMove();

    // Applied, but not confirmed: the position is on the board and nothing else
    // has happened to the drill.
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(useGameStore.getState().drillState).toBe("active");
    expect(screen.getByText("Opening Guide")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /toggle ghost info/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("The haunting resumes")).not.toBeInTheDocument();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e7", targetSquare: "e5" });
    });

    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    // In flight ⇒ no recovery ⇒ Abandon only. A Retry here would invite a second
    // concurrent confirmation on top of the first.
    expect(await screen.findByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
  });

  it("retains the board and offers recovery when the confirmation fails, then Retry confirms", async () => {
    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));

    await serveRootReachingRouteMove();

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
    // The applied position survives the failure untouched.
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(useGameStore.getState().moveHistory[0]?.uci).toBe("e2e4");
    expect(useGameStore.getState().drillState).toBe("active");
    expect(screen.getByText("Opening Guide")).toBeInTheDocument();
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);

    checkDrillRouteMock.mockResolvedValueOnce(rootReachedRouteResponse);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
  });

  it("preserves an expired opponent root barrier and never retries on remount", async () => {
    checkDrillRouteMock.mockRejectedValueOnce(expiryError());
    const view = await serveRootReachingRouteMove();
    await waitFor(() => expect(useGameStore.getState().drillOpponentExpired).toBe(true));
    const before = useGameStore.getState();
    expect(before.drillState).toBe("active");
    expect(before.drillRootConfirm).not.toBeNull();
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
    view.unmount();
    render(<ChessGame />);
    await act(async () => { capturedPieceDrop?.({ sourceSquare: "e7", targetSquare: "e5" }); });
    expect(useGameStore.getState().moveHistory).toEqual(before.moveHistory);
    expect(useGameStore.getState().drillRootConfirm).toBe(before.drillRootConfirm);
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(1);
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
  });

  it("ignores an old root expiry after a new session owns the confirmation barrier", async () => {
    let reject!: (reason: unknown) => void;
    checkDrillRouteMock.mockReturnValueOnce(new Promise((_, r) => { reject = r; }));
    await serveRootReachingRouteMove();
    const oldBarrier = useGameStore.getState().drillRootConfirm!;
    const newBarrier = { ...oldBarrier, sessionId: "new-session" };
    act(() => {
      useGameStore.getState().beginSession("new-session");
      useGameStore.getState().setDrillRootConfirm(newBarrier);
    });
    await act(async () => { reject(expiryError()); });
    expect(useGameStore.getState().drillOpponentExpired).toBe(false);
    expect(useGameStore.getState().drillRootConfirm).toBe(newBarrier);
    expect(useGameStore.getState().drillState).toBe("active");
  });

  it("hides Retry while a retried confirmation is itself in flight", async () => {
    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    await serveRootReachingRouteMove();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });

    const retried = deferred();
    checkDrillRouteMock.mockReturnValueOnce(retried.promise);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    });

    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
  });

  it("routes a confirmation timeout into recovery with the board retained", async () => {
    // The shape AbortSignal.timeout produces.
    checkDrillRouteMock.mockRejectedValueOnce(
      new DOMException("timed out", "TimeoutError"),
    );

    await serveRootReachingRouteMove();

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(useGameStore.getState().drillState).toBe("active");
  });

  it("ignores a confirmation that lands after the drill was abandoned", async () => {
    const confirmation = deferred();
    checkDrillRouteMock.mockReturnValueOnce(confirmation.promise);
    await serveRootReachingRouteMove();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^abandon$/i }));
    });
    const resignDialog = screen.getByRole("alertdialog");
    await act(async () => {
      fireEvent.click(within(resignDialog).getByRole("button", { name: /^resign$/i }));
    });

    await act(async () => {
      confirmation.resolve(rootReachedRouteResponse);
    });

    // Session id, history length and "not reverting" all still match here — only
    // an identity guard rejects this.
    expect(useGameStore.getState().drillState).not.toBe("root_reached");
  });

  it("ignores a confirmation that lands after a different branch reached the same ply", async () => {
    const confirmation = deferred();
    checkDrillRouteMock.mockReturnValueOnce(confirmation.promise);
    await serveRootReachingRouteMove();

    // Revert-and-replay: same session, same ply, DIFFERENT move. A guard built on
    // shape rather than identity would stamp root_reached onto this position.
    act(() => {
      useGameStore.setState({
        moveHistory: [{ san: "d4", fen: "other-fen", uci: "d2d4" }],
      });
    });

    await act(async () => {
      confirmation.resolve(rootReachedRouteResponse);
    });

    expect(useGameStore.getState().drillState).not.toBe("root_reached");
  });

  it("keeps the barrier across a remount and resumes the confirmation", async () => {
    // Navigating away and back remounts ChessGame, which rebuilds the board from
    // the store. A barrier that did not survive with it would hand the player an
    // applied-but-unconfirmed root position to move from — straight off-route.
    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    const view = await serveRootReachingRouteMove();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });

    const resumed = deferred();
    checkDrillRouteMock.mockReturnValueOnce(resumed.promise);
    view.unmount();
    await act(async () => {
      render(<ChessGame />);
    });

    // The remount re-issues the confirmation rather than leaving the board frozen
    // behind a barrier whose Retry button unmounted with the old component.
    await waitFor(() => {
      expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
    });
    expect(useGameStore.getState().drillRootConfirm).not.toBeNull();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e7", targetSquare: "e5" });
    });
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(useGameStore.getState().drillState).toBe("active");

    await act(async () => {
      resumed.resolve(rootReachedRouteResponse);
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(useGameStore.getState().drillRootConfirm).toBeNull();
  });

  it("discards a confirmation that no longer owns the barrier", async () => {
    // A/B: the pre-remount confirmation settles AFTER the remount engaged a
    // barrier of its own. Every identity field still matches — same session, ply,
    // move and FEN — so only attempt ownership rejects it. Clearing the barrier
    // here would re-open the board while B is still unresolved.
    const first = deferred();
    checkDrillRouteMock.mockReturnValueOnce(first.promise);
    const view = await serveRootReachingRouteMove();

    const second = deferred();
    checkDrillRouteMock.mockReturnValueOnce(second.promise);
    view.unmount();
    await act(async () => {
      render(<ChessGame />);
    });
    await waitFor(() => {
      expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
    });

    await act(async () => {
      first.resolve(rootReachedRouteResponse);
    });
    expect(useGameStore.getState().drillState).toBe("active");
    expect(useGameStore.getState().drillRootConfirm).not.toBeNull();

    // The owning attempt still lands normally.
    await act(async () => {
      second.resolve(rootReachedRouteResponse);
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
  });

  /** Arm a white drill whose root is reached by the player's own e4. */
  const armPlayerArrivalDrill = () => {
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: STARTING_FEN,
    });
    const view = render(<ChessGame />);
    act(() => {
      useGameStore.setState({ drillOpeningKey: E4_FEN, drillState: "active" });
    });
    return view;
  };

  it.each(["root", "on-route", "off-route"])("stops an expired %s player route check across remounts", async (arrival) => {
    checkDrillRouteMock.mockRejectedValueOnce(expiryError());
    const view = armPlayerArrivalDrill();
    if (arrival !== "root") {
      act(() => useGameStore.setState({ drillOpeningKey: "later-root" }));
    }
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: arrival === "off-route" ? "d2" : "e2",
        targetSquare: arrival === "off-route" ? "d4" : "e4" });
    });
    await waitFor(() => expect(useGameStore.getState().drillOpponentExpired).toBe(true));
    const before = useGameStore.getState();
    expect(before.drillState).toBe("active");
    expect(before.drillPendingRouteMove).not.toBeNull();
    view.unmount();
    render(<ChessGame />);
    await act(async () => { await Promise.resolve(); });
    expect(useGameStore.getState().moveHistory).toEqual(before.moveHistory);
    expect(useGameStore.getState().drillPendingRouteMove).toBe(before.drillPendingRouteMove);
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(1);
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
  });

  it("ignores an old player-route expiry after a replacement session", async () => {
    let reject!: (reason: unknown) => void;
    checkDrillRouteMock.mockReturnValueOnce(new Promise((_, r) => { reject = r; }));
    armPlayerArrivalDrill();
    await act(async () => { capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" }); });
    const pending = useGameStore.getState().drillPendingRouteMove!;
    const newPending = { ...pending, sessionId: "new-session" };
    act(() => {
      useGameStore.getState().beginSession("new-session");
      useGameStore.getState().setDrillPendingRouteMove(newPending);
    });
    await act(async () => { reject(expiryError()); });
    expect(useGameStore.getState().drillOpponentExpired).toBe(false);
    expect(useGameStore.getState().drillPendingRouteMove).toBe(newPending);
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it.each(["active", "root_reached"] as const)("stops expired %s opponent requests across remounts", async (state) => {
    useGameStore.setState({ sessionId: "expired-drill", isGameActive: true,
      playerColor: "black", boardOrientation: "black", liveFen: STARTING_FEN,
      drillOpeningKey: E4_FEN, drillState: state });
    getNextOpponentMoveMock.mockRejectedValueOnce(expiryError());
    const view = render(<ChessGame />);
    await waitFor(() => expect(useGameStore.getState().drillOpponentExpired).toBe(true));
    expect(useGameStore.getState().drillState).toBe(state);
    expect(useGameStore.getState().moveHistory).toHaveLength(0);
    view.unmount();
    render(<ChessGame />);
    await act(async () => { await Promise.resolve(); });
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /^retry$/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^abandon$/i })).toBeInTheDocument();
  });

  it("drops a player-route retry whose move left live history", async () => {
    // Revert-and-replace: e4 reached the root and its check failed, then the player
    // reverted and played something else. The stale proof must not stay armed — the
    // backend can replay previous_fen + played_uci, prove that arrival, and stamp
    // state and boundary for a move no longer on the board.
    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    armPlayerArrivalDrill();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });
    expect(useGameStore.getState().drillPendingRouteMove).not.toBeNull();

    act(() => {
      useGameStore.setState({
        moveHistory: [{ san: "d4", fen: "other-fen", uci: "d2d4" }],
      });
    });

    expect(useGameStore.getState().drillPendingRouteMove).toBeNull();

    // Retry is still offered — but as ordinary drill steering, not as the stale
    // proof: no second route-check leaves the client.
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    });
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(1);
    expect(getNextOpponentMoveMock).toHaveBeenCalled();
  });

  it("never re-issues a route proof for a move that left live history", async () => {
    // A stale pending record found at mount: the player reverted e4 and played d4
    // in a session that never got to clear it. Neither the invariant nor the
    // pre-dispatch check may let that proof reach the backend.
    const afterD4 = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq - 0 1";
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: afterD4,
      moveHistory: [{ san: "d4", fen: afterD4, uci: "d2d4" }],
      drillOpeningKey: E4_FEN,
      drillState: "active",
      drillPendingRouteMove: {
        fenAfter: E4_FEN,
        fenBefore: STARTING_FEN,
        uciHistory: ["e2e4"],
        gameOver: false,
        moveIndex: 0,
        moveSan: "e4",
        moveUci: "e2e4",
      },
    });

    render(<ChessGame />);

    await waitFor(() => {
      expect(useGameStore.getState().drillPendingRouteMove).toBeNull();
    });
    expect(checkDrillRouteMock).not.toHaveBeenCalled();
    expect(useGameStore.getState().drillState).toBe("active");
  });

  it("resumes an interrupted player-arrival route-check after a remount", async () => {
    // Without a durable record the drill is stranded here: the move is applied, the
    // opponent is to move, and Retry unmounted with the component — nothing left
    // re-drives the drill (the opponent effect only covers the opening).
    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    const view = armPlayerArrivalDrill();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });

    const resumed = deferred();
    checkDrillRouteMock.mockReturnValueOnce(resumed.promise);
    getNextOpponentMoveMock.mockClear();
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => undefined));
    view.unmount();
    await act(async () => {
      render(<ChessGame />);
    });

    // Re-issued from the durable record — byte-identical to the first attempt.
    await waitFor(() => {
      expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
    });
    // Same session and same proof body; only the abort signal is a fresh object.
    expect(checkDrillRouteMock.mock.calls[1]?.slice(0, 2)).toEqual(
      checkDrillRouteMock.mock.calls[0]?.slice(0, 2),
    );

    await act(async () => {
      resumed.resolve(rootReachedRouteResponse);
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(useGameStore.getState().drillPendingRouteMove).toBeNull();
    // The continuation the interrupted pass owed: only now does the drill advance.
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    });
  });

  it("discards a player-route response that no longer owns the pending record", async () => {
    // A/B while A is still IN FLIGHT — the case the resume test above cannot reach,
    // because there the first request has already rejected. Every identity field
    // still matches when A lands: same session, ply, move and FEN. Only attempt
    // ownership rejects it. Left ungated, A confirms the root and applies an
    // opponent move through the unmounted component's own Chess instance while B is
    // still unresolved, and both attempts append to the one shared history.
    const first = deferred();
    checkDrillRouteMock.mockReturnValueOnce(first.promise);
    const view = armPlayerArrivalDrill();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillPendingRouteMove).not.toBeNull();
    });

    const second = deferred();
    checkDrillRouteMock.mockReturnValueOnce(second.promise);
    getNextOpponentMoveMock.mockClear();
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => undefined));
    view.unmount();
    await act(async () => {
      render(<ChessGame />);
    });
    await waitFor(() => {
      expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
    });

    await act(async () => {
      first.resolve(rootReachedRouteResponse);
    });
    expect(useGameStore.getState().drillState).toBe("active");
    // B's record survives A's settlement, and the board has not advanced.
    expect(useGameStore.getState().drillPendingRouteMove).not.toBeNull();
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();

    // The owning attempt still lands normally, once.
    await act(async () => {
      second.resolve(rootReachedRouteResponse);
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(useGameStore.getState().drillPendingRouteMove).toBeNull();
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    });
  });

  it("retries a failed player-arrival route-check as itself, not as an opponent request", async () => {
    // A player move INTO the root: this route-check is the boundary stamp, so its
    // failure must be retryable as a route-check. Falling through to an opponent
    // request would advance the drill with the boundary never stamped.
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: STARTING_FEN,
    });
    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: E4_FEN,
        drillState: "active",
      });
    });

    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    getNextOpponentMoveMock.mockClear();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(useGameStore.getState().drillState).toBe("active");
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();

    checkDrillRouteMock.mockResolvedValueOnce(rootReachedRouteResponse);
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => undefined));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("root_reached");
    });
    expect(checkDrillRouteMock).toHaveBeenCalledTimes(2);
    // Only after the boundary is stamped does the drill advance.
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    });
  });

  it("ends the game only after a retried player-arrival route-check succeeds", async () => {
    // The game-ending variant: the player's mating move is also the root arrival.
    // A failed route-check must not end the game — the boundary is unstamped, so
    // the drill would be finalized with no proof it ever reached its opening.
    // After f3 e5 g4, black mates with Qh4#.
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "black",
      boardOrientation: "black",
      liveFen: "rnbqkbnr/pppp1ppp/8/4p3/6P1/5P2/PPPPP2P/RNBQKBNR b KQkq g3 0 2",
    });
    render(<ChessGame />);
    act(() => {
      useGameStore.setState({ drillOpeningKey: E4_FEN, drillState: "active" });
    });

    checkDrillRouteMock.mockRejectedValueOnce(new Error("network down"));
    naturalEndDrillMock.mockResolvedValue({
      session_id: "session-characterization",
      drill_state: "root_reached",
      terminal_reason: "natural_end",
      opening_score_changes: null,
    });
    getNextOpponentMoveMock.mockClear();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "d8", targetSquare: "h4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /^retry$/i })).toBeInTheDocument();
    });
    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    // Unconfirmed root ⇒ the drill is not finalized, mate on the board or not.
    expect(naturalEndDrillMock).not.toHaveBeenCalled();

    checkDrillRouteMock.mockResolvedValueOnce(rootReachedRouteResponse);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));
    });

    await waitFor(() => {
      expect(naturalEndDrillMock).toHaveBeenCalled();
    });
    expect(useGameStore.getState().drillState).toBe("root_reached");
    // A terminal position never asks for another opponent move.
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it("seeds the New Game popup difficulty from the rating sample — not the stored drill pref — without mutating the committed store (g-fxrm)", async () => {
    // A conflicting sticky drill pref must NOT seed the popup difficulty.
    localStorage.setItem(
      "ghostreplay_drill_prefs",
      JSON.stringify({ openingKey: "k", engineElo: 2000, strictnessCp: 25, playerColor: "white" }),
    );
    // Known committed store value; idle-mount/New Game sampling must leave it alone.
    useGameStore.setState({ engineElo: 800 });
    // Math.random === 0 → sampleEloBin returns MAIA_ELO_BINS[0].
    vi.spyOn(Math, "random").mockReturnValue(0);

    render(<ChessGame />);

    // Overlay is open on mount (play mode). After the idle rating fetch resolves
    // the panel shows the sampled bot — and the committed store value is NOT
    // mutated (Finding 2: idle mount seeds the panel, not the store).
    await waitFor(() => {
      expect(
        screen.getByText(MAIA_BOT_NAMES[MAIA_ELO_BINS[0]]),
      ).toBeInTheDocument();
    });
    expect(useGameStore.getState().engineElo).toBe(800);

    // Close, then reopen via New Game. This is the closed→open transition that
    // re-runs the prefill AFTER the fresh sample — the case where a clobbering
    // prefill would overwrite the sampled bot with the stored 2000 pref. The
    // panel must still show the sampled bot, not the pref (Finding 1).
    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    });
    await waitFor(() => {
      expect(
        screen.getByText(MAIA_BOT_NAMES[MAIA_ELO_BINS[0]]),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(MAIA_BOT_NAMES[2000])).not.toBeInTheDocument();

    localStorage.removeItem("ghostreplay_drill_prefs");
  });

  describe("perfect streak records", () => {
    const line = ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O"];
    const game = new Chess();
    const history = line.map((san) => {
      const move = game.move(san);
      return { san, fen: game.fen(), uci: `${move.from}${move.to}` };
    });
    const bestMoves = new Map(
      [0, 2, 4, 6, 8].map((moveIndex): [number, AnalysisResult] => [
        moveIndex,
        {
          id: `analysis-${moveIndex}`,
          move: history[moveIndex].uci,
          bestMove: history[moveIndex].uci,
          bestEval: 20,
          playedEval: 20,
          currentPositionEval: 20,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 0,
          classification: "best",
          blunder: false,
          recordable: false,
        },
      ]),
    );

    const startSession = async (isDrill: boolean) => {
      await act(async () => {
        gameAnalysisStore.getState().clearAll();
        useGameStore.setState({
          sessionId: isDrill ? "session-drill" : "session-game",
          isGameActive: true,
          playerColor: "white",
          boardOrientation: "white",
          moveHistory: [],
          liveFen: STARTING_FEN,
          drillOpeningKey: isDrill ? "target-fen" : null,
          drillState: isDrill ? "root_reached" : null,
        });
      });
    };
    const showPlies = async (plies: number) => {
      await act(async () => {
        gameAnalysisStore.setState({ analysisMap: bestMoves });
        useGameStore.setState({
          moveHistory: history.slice(0, plies),
          liveFen: history[plies - 1].fen,
        });
      });
    };

    beforeEach(() => {
      getStatsAchievementsMock.mockResolvedValue({
        perfect_streak: { personal_best: 2 },
      });
    });

    it("leaves the best unchanged for the next game after a drill streak", async () => {
      await startSession(true);
      render(<ChessGame />);
      await act(async () => {});
      await showPlies(7);
      await showPlies(9);
      expect(screen.queryByText(/New record/)).not.toBeInTheDocument();

      await startSession(false);
      await showPlies(1);
      expect(
        screen.getByLabelText("Perfect streak 1, best 2"),
      ).toBeInTheDocument();
    });

    it("sets a record in a normal game", async () => {
      await startSession(false);
      render(<ChessGame />);
      await act(async () => {});
      await showPlies(7);
      await showPlies(9);

      expect(screen.getByText("New record: 5")).toBeInTheDocument();
      expect(
        screen.getByLabelText("Perfect streak 5, best 5"),
      ).toBeInTheDocument();
    });
  });

  it("stops a post-root drill when player analysis exceeds strictness", async () => {
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictness: "standard",
        drillStrictnessCp: 25,
      });
    });

    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: 40,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 30,
      classification: "mistake",
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(failDrillMock).toHaveBeenCalledWith(
        "session-characterization",
        "accuracy",
        0,
        { acceptedPly: null, missLossCp: 30 },
      );
      expect(useGameStore.getState().drillState).toBe("failed");
      expect(useGameStore.getState().drillTerminalReason).toBe("accuracy");
      expect(useGameStore.getState().viewIndex).toBe(-1);
    });
    expect(screen.queryByText("Waiting for opponent")).not.toBeInTheDocument();
    expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
    // The reconcile-poll fires for the failed drill session (g-fix-end-latency).
    expect(pollFreshOpeningDeltaMock).toHaveBeenCalledWith(
      "session-characterization",
      "drill_accuracy_fail",
    );
    // The full move history is durably uploaded BEFORE failDrill computes the
    // opening-score delta (g-xanz barrier). The bug was ordering-specific, so
    // assert the upload ran first — not merely that both were called.
    expect(uploadSessionMovesMock).toHaveBeenCalled();
    expect(uploadSessionMovesMock.mock.invocationCallOrder[0]).toBeLessThan(
      failDrillMock.mock.invocationCallOrder[0],
    );
    // g-y90g: the accuracy-fail path goes through uploadFullMoveHistoryBeforeEnd,
    // which stops the incremental uploader BEFORE this final upload (so no stray
    // mid-game upload races it) and flags it for the single opportunity recompute.
    // This is the structural guard for the final-upload ordering.
    expect(mockCoordinator.stopSessionUploads).toHaveBeenCalled();
    expect(
      vi.mocked(mockCoordinator.stopSessionUploads).mock.invocationCallOrder[0],
    ).toBeLessThan(uploadSessionMovesMock.mock.invocationCallOrder[0]);
    expect(uploadSessionMovesMock.mock.calls[0][2]).toEqual(
      expect.objectContaining({ recomputeOpportunity: true }),
    );
    // g-pas3x: the arrows are up at once with nothing over them, and the banner
    // gives the same two moves in chess notation.
    expect(document.querySelector(".end-game-fanfare")).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "2",
    );
    // g-9pxsn: with the evals, the loss and the limit that decided it.
    const expectNumbers = () => {
      expect(drillCorrectionMoves()).toEqual(["You: e4 (+0.10)", "Best: d4 (+0.40)"]);
      expect(screen.getByText("Loss: 30 cp · limit 25 cp")).toBeInTheDocument();
    };
    expectNumbers();
    expect(
      screen.getAllByText("Bad move. You played e4. Better move d4."),
    ).toHaveLength(1);

    // They outlast the arrows, which navigation clears.
    await act(async () => {
      fireEvent.click(moveListButton("e4"));
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute("data-arrow-count", "0");
    expectNumbers();

    // And the component, which unmounts for /drill-analysis.
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Analyze" }));
    });
    await waitFor(() => {
      expect(useDrillAnalysisStore.getState().snapshot).not.toBeNull();
    });
    await act(async () => {});
    cleanup();
    mockLocation = {
      state: {
        returnFromDrillAnalysis: { sourceSessionId: "session-characterization" },
      },
      pathname: "/play",
    };
    await act(async () => {
      render(<ChessGame />);
    });
    expectNumbers();
  });

  it("omits the suggestion when an accuracy stop has no trusted best move", async () => {
    useGameStore.setState({
      sessionId: "session-no-best-move",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });
    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail",
      bestMove: null,
      source: "position",
      lossCp: 30,
      evals: null,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "1",
    );
    expect(drillCorrectionMoves()).toEqual(["You played e4"]);
    expect(screen.getByText("Bad move. You played e4.")).toBeInTheDocument();
  });

  it("shows the correction alongside the repeated-mistake spotlight, with no card", async () => {
    // Reachable by construction: post-root drill opponent moves fall through to
    // the generic ghost-first path, so they can target a due blunder — and a
    // re-committed blunder is exactly the move most likely to also bust the
    // centipawn limit. The spotlight's scrim leaves the board bright, so the
    // correction arrows stay readable under it and no card may cover them, now or
    // once the spotlight finishes.
    useGameStore.setState({
      sessionId: "session-srs-drill-stop",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });

    // Move 1 passes the grade; the ghost reply carries the tracked blunder, so
    // the SRS review is registered against the player's NEXT move.
    reviewSrsBlunderMock.mockResolvedValue({
      blunder_id: 99,
      pass_streak: 0,
      priority: 0,
      next_expected_review: "2026-10-01T00:00:00Z",
    });
    failDrillMock.mockClear();
    failDrillMock.mockResolvedValue({
      session_id: "session-srs-drill-stop",
      drill_state: "failed",
      terminal_reason: "accuracy",
      opening_score_changes: null,
    });
    getNextOpponentMoveMock.mockClear();
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "ghost",
      move: { uci: "e7e5", san: "e5" },
      target_blunder_id: 99,
      target_fen:
        "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
      decision_source: "ghost_path",
    });
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "pass",
      bestMove: "e2e4",
      source: "position",
    });
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalled();
    });
    await waitFor(() => {
      expect(useGameStore.getState().moveHistory.length).toBe(2);
    });

    // Move 2 re-commits the tracked blunder AND busts the 25cp limit.
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail",
      bestMove: "g1f3",
      source: "position",
      lossCp: 50,
      evals: { playedCp: -10, bestCp: 40 },
    });
    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "srs-fail-during-drill-stop",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: -10,
            currentPositionEval: -10,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 50,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "srs-fail-during-drill-stop";
        }
      },
    );

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "b1", targetSquare: "a3" });
    });

    await waitFor(() => {
      expect(document.querySelector(".srs-fail-scrim")).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });

    expect(drillCorrectionMoves()).toEqual(["You: Na3 (−0.10)", "Best: Nf3 (+0.40)"]);
    expect(document.querySelector(".end-game-fanfare")).toBeNull();
    await act(async () => {
      fireEvent.click(document.querySelector(".srs-fail-scrim") as HTMLElement);
    });
    await waitFor(() => {
      expect(document.querySelector(".srs-fail-scrim")).not.toBeInTheDocument();
    });
    // Let the fanfare's own start effect run: it renders on the commit AFTER
    // its trigger becomes non-null, so a bare synchronous check here would pass
    // even against a deferred card.
    await act(async () => {
      await Promise.resolve();
    });
    expect(document.querySelector(".end-game-fanfare")).toBeNull();
    // The durable record of the stop is untouched.
    expect(
      screen.getByRole("region", {
        name: "Drill stopped — choose next action",
      }),
    ).toBeInTheDocument();
  });

  it("keeps a terminal post-root accuracy failure on the live board", async () => {
    const stalemateSourceFen = "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1";
    const terminalBoard = new Chess(stalemateSourceFen);
    terminalBoard.move("Qe6");
    const stalemateFen = terminalBoard.fen();

    useGameStore.setState({
      sessionId: "session-terminal-accuracy",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillOpeningKey: "target-fen",
      drillState: "root_reached",
      drillStrictnessCp: 25,
      liveFen: stalemateSourceFen,
      moveHistory: [],
    });
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail",
      bestMove: "f7f8",
      source: "position",
      lossCp: 900,
      evals: { playedCp: 0, bestCp: 900 },
    });

    render(<ChessGame />);
    const mountCountBeforeMove = chessboardMountCount;
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "f7", targetSquare: "e6" });
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });
    expect(new Chess(useGameStore.getState().liveFen).isStalemate()).toBe(true);
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      stalemateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
    expect(chessboardMountCount).toBe(mountCountBeforeMove);
    expect(useGameStore.getState().drillTerminalReason).toBe("accuracy");
    // No arrows to protect on a final position, so this stop keeps the card, and
    // the card's own status is the only announcement.
    expect(
      document.querySelector(
        ".end-game-fanfare--drill-stop .end-game-fanfare__headline",
      )?.textContent,
    ).toBe("Bad move");
    expect(drillCorrectionMoves()).toEqual(["You: Qe6 (0.00)", "Best: Qf8# (+9.00)"]);
    expect(screen.queryByText(/^Bad move\. You played/)).toBeNull();
  });

  it("disables takeback when an active unrated drill stops after accuracy failure", async () => {
    const board = new Chess();
    const move = board.move("e4");
    useGameStore.setState({
      sessionId: "session-accuracy-failed",
      isGameActive: true,
      isRated: false,
      isPracticeContinuation: false,
      playerColor: "white",
      boardOrientation: "white",
      drillOpeningKey: "target-fen",
      drillState: "root_reached",
      drillStrictnessCp: 25,
      moveHistory: [
        {
          san: move.san,
          fen: board.fen(),
          uci: move.from + move.to,
        },
      ],
      liveFen: board.fen(),
    });

    render(<ChessGame />);
    await waitFor(() => {
      expect(fetchCurrentRatingMock).toHaveBeenCalled();
    });
    expect(screen.getByTitle("Revert last move")).toBeEnabled();

    act(() => {
      useGameStore.getState().setDrillState("failed");
      useGameStore.getState().setDrillTerminalReason("accuracy");
      mockCoordinator.stopSessionUploads();
    });

    expect(screen.getByTitle("Revert last move")).toBeDisabled();
  });

  it("updates the opening score in the lineage without a change badge when a drill fails on accuracy", async () => {
    // The played opening lineage (separate from the drill target) hosts the badge.
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          score: 44,
          confidence: 0.5,
          coverage: 0.5,
          sample_size: 5,
          game_count: 2,
          path: [],
          moves: ["e4"],
        },
      ],
      start_ply: 1,
    });
    // The accuracy stop carries the opening-score delta on the failDrill contract.
    failDrillMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      drill_state: "failed",
      terminal_reason: "accuracy",
      opening_score_changes: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          before: 41,
          after: 44,
          delta: 3,
          is_new: false,
        },
      ],
    });

    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });

    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: 40,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 30,
      classification: "mistake",
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });

    // The card carries the new score, and nothing announces the change: playing past a
    // prepared line can lower a row even when every move was good.
    const region = await screen.findByRole("region", {
      name: "Openings played",
    });
    const card = await within(region).findByRole("button", {
      name: /King's Pawn Game/,
    });
    expect(within(card).getByText("44")).toBeInTheDocument();
    expect(card).not.toHaveAccessibleName(/score increased/i);
    expect(
      screen.queryByRole("img", { name: /score (in|de)creased/i }),
    ).not.toBeInTheDocument();
  });

  it("passes a post-root drill move whose loss exactly equals strictness (boundary passes)", async () => {
    useGameStore.setState({
      sessionId: "session-boundary",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });

    failDrillMock.mockClear();
    getNextOpponentMoveMock.mockClear();
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: 35,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 25, // exactly strictness — must PASS (strict `>` comparator)
      classification: "good",
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalled();
    });
    expect(failDrillMock).not.toHaveBeenCalled();
    expect(useGameStore.getState().drillState).not.toBe("failed");
  });

  it("routes an ungraded post-root move (null delta) to recovery instead of advancing", async () => {
    useGameStore.setState({
      sessionId: "session-unavailable",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });

    failDrillMock.mockClear();
    getNextOpponentMoveMock.mockClear();
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: null,
      playedEval: null,
      currentPositionEval: null,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: null, // unavailable — neither pass nor fail
      classification: null,
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByText(/analysis is unavailable/i)).toBeInTheDocument();
    });
    expect(failDrillMock).not.toHaveBeenCalled();
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it("post-root fail from the position channel suggests the trusted best move (not the played move)", async () => {
    useGameStore.setState({
      sessionId: "session-position-fail",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 0,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 0,
      });
    });

    failDrillMock.mockClear();
    // Strictness-0 position-truth grade: played e2e4 is not the trusted best c2c4.
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail",
      bestMove: "c2c4",
      source: "position",
      lossCp: null,
      evals: null,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(failDrillMock).toHaveBeenCalledWith(
        "session-position-fail",
        "accuracy",
        0,
        expect.objectContaining({ acceptedPly: null }),
      );
      expect(useGameStore.getState().drillState).toBe("failed");
    });
    expect(mockCoordinator.waitForDrillGrade).toHaveBeenCalledWith(0, "e2e4", 0);
    // Red played-move arrow (e2e4) + green trusted-best suggestion (c2c4): the
    // suggestion is the position best move, never the played move.
    expect(screen.getByTestId("chessboard")).toHaveAttribute("data-arrow-count", "2");
  });

  it("post-root pass from the position channel advances the drill", async () => {
    useGameStore.setState({
      sessionId: "session-position-pass",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 0,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 0,
      });
    });

    failDrillMock.mockClear();
    getNextOpponentMoveMock.mockClear();
    getNextOpponentMoveMock.mockResolvedValueOnce({
      mode: "engine",
      move: { uci: "g8f6", san: "Nf6" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    // Strictness-0 position-truth grade: played c2c4 IS the trusted best move.
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "pass",
      bestMove: "c2c4",
      source: "position",
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "c2", targetSquare: "c4" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalled();
    });
    expect(failDrillMock).not.toHaveBeenCalled();
    expect(useGameStore.getState().drillState).not.toBe("failed");
  });

  describe("evals that arrive after an exact-best stop", () => {
    /** Miss at limit 0 on a cache grade without evals, with the engine still running. */
    const stopBeforeAnalysis = async () => {
      let resolve!: (analysis: AnalysisResult) => void;
      let reject!: (error: Error) => void;
      mockCoordinator.waitForAnalysis.mockReset();
      mockCoordinator.waitForAnalysis.mockReturnValue(
        new Promise<AnalysisResult>((res, rej) => {
          resolve = res;
          reject = rej;
        }),
      );
      useGameStore.setState({
        sessionId: "session-late-evals",
        isGameActive: true,
        playerColor: "white",
        boardOrientation: "white",
        drillStrictnessCp: 0,
        liveFen: STARTING_FEN,
      });
      render(<ChessGame />);
      act(() => {
        useGameStore.setState({
          drillOpeningKey: "target-fen",
          drillState: "root_reached",
          drillStrictnessCp: 0,
        });
      });
      mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
        grade: "fail",
        bestMove: "c2c4",
        source: "position",
        lossCp: null,
        evals: null,
      });
      await act(async () => {
        capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
      });
      await waitFor(() => {
        expect(useGameStore.getState().drillState).toBe("failed");
      });
      expect(drillCorrectionMoves()).toEqual(["You: e4 (…)", "Best: c4 (…)"]);
      expect(screen.getByText("Loss: … · best only")).toBeInTheDocument();
      return {
        settle: (overrides: Partial<AnalysisResult> = {}) =>
          act(async () => {
            resolve({
              ...benignResult(0, "e2e4"),
              bestMove: "c2c4",
              bestEval: 30,
              playedEval: 18,
              delta: 12,
              ...overrides,
            });
          }),
        fail: () =>
          act(async () => {
            reject(new Error("worker crashed"));
          }),
      };
    };
    const expectNoEvals = () => {
      expect(drillCorrectionMoves()).toEqual(["You: e4", "Best: c4"]);
      expect(screen.getByText("Limit: best only")).toBeInTheDocument();
    };

    it("fills them in when the engine finishes", async () => {
      const { settle } = await stopBeforeAnalysis();
      await settle();
      expect(drillCorrectionMoves()).toEqual(["You: e4 (+0.18)", "Best: c4 (+0.30)"]);
      expect(screen.getByText("Loss: 12 cp · best only")).toBeInTheDocument();
    });

    it("shows none when the engine prefers a different move", async () => {
      const { settle } = await stopBeforeAnalysis();
      await settle({ bestMove: "d2d4" });
      expectNoEvals();
    });

    it("shows none when the analysis fails", async () => {
      const { fail } = await stopBeforeAnalysis();
      await fail();
      expectNoEvals();
    });

    it.each([
      ["a new drill", () => useGameStore.getState().beginSession("session-next")],
      ["the new-game reset", () => useGameStore.getState().clearDrillProgress()],
    ])("discards them after %s", async (_name, reset) => {
      const { settle } = await stopBeforeAnalysis();
      act(reset);
      await settle();
      expect(useGameStore.getState().drillMiss).toBeNull();
    });
  });

  const driveOffRouteFail = async () => {
    await startGameAsWhite();
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "active",
      });
    });
    checkDrillRouteMock.mockResolvedValueOnce({
      status: "failed",
      current_fen: STARTING_FEN,
      target_fen: "target-fen",
      suggestions: [{ uci: "d2d4" }],
      failure: {
        reason: "off_route",
        played_move_uci: "e2e4",
        correction_fen: STARTING_FEN,
      },
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });
  };

  it("shows the route correction for a pre-root off-route stop, with no card", async () => {
    await driveOffRouteFail();

    expect(document.querySelector(".end-game-fanfare")).toBeNull();
    expect(drillCorrectionMoves()).toEqual(["You played e4", "Route move d4"]);
    expect(
      screen.getByText("Off route. You played e4. Route move d4."),
    ).toBeInTheDocument();
  });

  it("disables takeback after an off-route stop", async () => {
    vi.mocked(mockCoordinator.stopSessionUploads).mockClear();
    await driveOffRouteFail();

    // Unlike an accuracy stop, nothing stopped the uploads here, so the move line
    // could still transition: only the stopped drill itself disables the button.
    expect(mockCoordinator.stopSessionUploads).not.toHaveBeenCalled();
    expect(mockCoordinator.canTransitionMoveLine()).toBe(true);
    expect(screen.getByTitle("Revert last move")).toBeDisabled();
  });

  it("keeps the correction in the banner after navigation clears the arrows and pulses", async () => {
    await driveOffRouteFail();
    const pulses = () =>
      document.querySelectorAll(
        ".drill-stop-perimeter, .chessboard-square-measure--correction",
      ).length;
    expect(pulses()).toBe(2);

    await act(async () => {
      fireEvent.click(moveListButton("e4"));
    });

    expect(pulses()).toBe(0);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
    expect(drillCorrectionMoves()).toEqual(["You played e4", "Route move d4"]);
    expect(
      screen.getByText("Off route. You played e4. Route move d4."),
    ).toBeInTheDocument();

    // Returning to the corrected position does not replay them.
    await act(async () => {
      fireEvent.click(screen.getByTitle("Go to starting position"));
    });
    expect(useGameStore.getState().viewIndex).toBe(-1);
    expect(pulses()).toBe(0);
  });

  it("replaces drill correction arrows when navigating to an analyzed blunder", async () => {
    await driveOffRouteFail();
    expect(JSON.parse(screen.getByTestId("chessboard").dataset.arrows ?? "[]"))
      .toEqual(
        expect.arrayContaining([
          expect.objectContaining({ startSquare: "d2", endSquare: "d4" }),
        ]),
      );

    const continuedLine = new Chess();
    continuedLine.move("e4");
    continuedLine.move("e5");
    act(() => {
      useGameStore.setState((state) => ({
        liveFen: continuedLine.fen(),
        moveHistory: [
          ...state.moveHistory,
          { san: "e5", fen: continuedLine.fen(), uci: "e7e5" },
        ],
      }));
    });

    await act(async () => {
      gameAnalysisStore.getState().resolveAnalysis(0, {
        id: "analysis-0-e2e4",
        move: "e2e4",
        bestMove: "g1f3",
        bestEval: 80,
        playedEval: -120,
        currentPositionEval: -120,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 200,
        classification: "blunder",
        blunder: true,
        recordable: true,
      });
      await Promise.resolve();
    });

    await act(async () => {
      fireEvent.click(moveListButton("e4"));
      await Promise.resolve();
    });

    expect(JSON.parse(screen.getByTestId("chessboard").dataset.arrows ?? "[]"))
      .toEqual([
        expect.objectContaining({ startSquare: "e2", endSquare: "e4" }),
        expect.objectContaining({ startSquare: "g1", endSquare: "f3" }),
      ]);
  });

  it("keeps a terminal drill move live while preserving the off-route failure", async () => {
    const mateSourceFen = "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1";
    const mate = new Chess(mateSourceFen);
    mate.move("Qe8#");
    const mateFen = mate.fen();

    useGameStore.setState({
      sessionId: "session-terminal-drill",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: mateSourceFen,
      moveHistory: [],
      drillOpeningKey: "unreached-target",
      drillState: "active",
    });
    checkDrillRouteMock.mockResolvedValueOnce({
      status: "failed",
      current_fen: mateFen,
      target_fen: "unreached-target",
      suggestions: [{ uci: "f7f8" }],
      failure: {
        reason: "off_route",
        played_move_uci: "f7e8",
        correction_fen: mateSourceFen,
      },
    });

    render(<ChessGame />);
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "f7", targetSquare: "e8" });
    });
    await waitFor(() => {
      expect(useGameStore.getState().drillState).toBe("failed");
    });

    expect(new Chess(useGameStore.getState().liveFen).isCheckmate()).toBe(true);
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      mateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
    expect(
      screen.getByText("That's not how you get to the opening"),
    ).toBeInTheDocument();
    // g-kfc6w: a drill-failing move that also mates records no gameResult, so
    // there is no game-end fanfare to defer to — the drill-stop card fires and
    // is purely additive over the preserved terminal board asserted above.
    const fanfare = document.querySelector(".end-game-fanfare--drill-stop");
    expect(fanfare).not.toBeNull();
    expect(
      fanfare?.querySelector(".end-game-fanfare__headline")?.textContent,
    ).toBe("Off route");
    expect(document.querySelector(".chessboard-ended-scrim")).toBeNull();

    // The next drill drops the card. showEndedScrim is false throughout this
    // test (asserted just above), so the pre-existing game-end clear never
    // re-runs here and this is the drill-stop clear doing the work.
    act(() => {
      useGameStore.setState({ drillState: "root_reached" });
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(document.querySelector(".end-game-fanfare")).toBeNull();
  });

  it("keeps a stalemate visible when automatic blunder analysis lands late", async () => {
    const stalemateSourceFen = "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1";
    const stalemate = new Chess(stalemateSourceFen);
    stalemate.move("Qe6");
    const stalemateFen = stalemate.fen();

    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    useGameStore.setState({
      sessionId: "session-stalemate",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      liveFen: stalemateSourceFen,
      moveHistory: [],
    });
    render(<ChessGame />);

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "f7", targetSquare: "e6" });
    });
    expect(new Chess(useGameStore.getState().liveFen).isStalemate()).toBe(true);

    const result: AnalysisResult = {
      id: "analysis-0-f7e6",
      move: "f7e6",
      bestMove: "f7f8",
      bestLine: null,
      bestEval: 500,
      playedEval: 0,
      currentPositionEval: 0,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 500,
      classification: "blunder",
      blunder: true,
      recordable: true,
    };
    await act(async () => {
      gameAnalysisStore.getState().resolveAnalysis(0, result);
      bridgeEmittedIndices.add(0);
      capturedOutcomeListener?.({
        seq: 0,
        generation: 0,
        sessionId: null,
        moveIndex: 0,
        requestId: result.id,
        status: "resolved",
        result,
      });
      await Promise.resolve();
    });

    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      stalemateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
  });

  it("Analyze awaits the pending failed-move analysis, then abandons and snapshots the drill", async () => {
    // Off-route failures do not pre-resolve the failed move's analysis, so the
    // targeted barrier must await it before snapshotting.
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockImplementation(async (idx: number) => {
      const result: AnalysisResult = {
        id: "analysis-e4",
        move: "e2e4",
        bestMove: "d2d4",
        bestEval: 40,
        playedEval: 10,
        currentPositionEval: 10,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: idx,
        delta: 30,
        classification: "mistake",
        blunder: false,
        recordable: false,
      };
      gameAnalysisStore.getState().resolveAnalysis(idx, result);
      return result;
    });

    await driveOffRouteFail();

    const analyze = await screen.findByRole("button", { name: "Analyze" });
    await act(async () => {
      fireEvent.click(analyze);
    });

    await waitFor(() => {
      expect(useDrillAnalysisStore.getState().snapshot).not.toBeNull();
    });

    // Targeted barrier ran for the failed move index (0).
    expect(mockCoordinator.waitForAnalysis).toHaveBeenCalledWith(0);
    expect(abandonDrillMock).toHaveBeenCalledWith(
      "session-characterization",
      0,
      null,
    );
    expect(mockCoordinator.clearSession).toHaveBeenCalled();
    expect(useGameStore.getState().isGameActive).toBe(false);
    // Server says 'failed' (outcome preserved); the client store finalizes to
    // 'abandoned', which is what isReviewedDrillReturnValid and the post-game
    // banner read (g-drill-failed-overwrite).
    expect(useGameStore.getState().drillState).toBe("abandoned");

    const snapshot = useDrillAnalysisStore.getState().snapshot!;
    // The late-resolved failed move's eval is included in the snapshot.
    expect(snapshot.moves[0]).toMatchObject({ move_san: "e4", eval_cp: 10 });
    // First-ply failure (failedMoveIndex 0) resolves one ply earlier, to the
    // starting-position sentinel (-1) (g-eflo).
    expect(snapshot.initialMoveIndex).toBe(-1);
    expect(snapshot.warning).toBeNull();
  });

  it("Analyze then return restores the reviewed drill, with the server preserving 'failed'", async () => {
    // End-to-end guard on the client-lifecycle pin (g-drill-failed-overwrite):
    // the abandon response says drill_state 'failed', and the reviewed-return
    // path — which requires drillState === "abandoned" — must still light up.
    // Driving the REAL Analyze flow is the point; a hand-seeded "abandoned"
    // store cannot prove the transition.
    // handleAnalyzeDrill discards this value — only resolve-vs-reject matters
    // (a reject would set the "Analysis unavailable" warning). Resolve with a
    // typed benign result rather than null, which the signature forbids.
    mockCoordinator.waitForAnalysis.mockResolvedValue(benignResult(0, "e2e4"));
    await driveOffRouteFail();
    act(() => {
      // A real drill carries strictness; the reviewed-return guard requires it.
      useGameStore.setState({ drillStrictness: "standard", drillStrictnessCp: 25 });
    });

    await act(async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Analyze" }));
    });
    await waitFor(() => {
      expect(useDrillAnalysisStore.getState().snapshot).not.toBeNull();
    });
    expect(useGameStore.getState().drillState).toBe("abandoned");
    // Drain the abandon/teardown continuations before unmounting, so no state
    // update lands on the outgoing tree outside act() (the pre-push gate rejects
    // "not wrapped in act(" as a hard failure).
    await act(async () => {});

    // Remount /play the way the round trip back from /drill-analysis does.
    cleanup();
    mockLocation = {
      state: {
        returnFromDrillAnalysis: { sourceSessionId: "session-characterization" },
      },
      pathname: "/play",
    };
    // The fresh mount fires its own async effects (rating fetch, opening-root
    // lineage); settle them inside act before asserting.
    await act(async () => {
      render(<ChessGame />);
    });

    // Reviewed-return presentation: drill actions restored, no generic banner.
    expect(screen.getByRole("button", { name: /^again$/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /new game/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /play white/i })).toBeNull();
  });

  it("keeps the stopped drill active and surfaces an error when abandon fails", async () => {
    gameAnalysisStore.getState().resolveAnalysis(0, {
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: 40,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 30,
      classification: "mistake",
      blunder: false,
      recordable: false,
    });
    abandonDrillMock.mockRejectedValueOnce(new Error("network down"));

    await driveOffRouteFail();

    const analyze = await screen.findByRole("button", { name: "Analyze" });
    await act(async () => {
      fireEvent.click(analyze);
    });

    await waitFor(() => {
      expect(screen.getByText(/couldn't end the drill/i)).toBeInTheDocument();
    });
    // Drill stays active; no snapshot, no session teardown, no navigation.
    expect(useGameStore.getState().isGameActive).toBe(true);
    expect(useDrillAnalysisStore.getState().snapshot).toBeNull();
    expect(mockCoordinator.clearSession).not.toHaveBeenCalled();
  });

  it("restarts analysis worker before retrying a post-root analysis failure", async () => {
    useGameStore.setState({
      sessionId: "session-characterization",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 25,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 25,
      });
    });
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis
      .mockRejectedValueOnce(new Error("Analysis worker unavailable"))
      .mockResolvedValueOnce({
        id: "analysis-e4",
        move: "e2e4",
        bestMove: "e2e4",
        bestEval: 10,
        playedEval: 10,
        currentPositionEval: 10,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 0,
        classification: "best",
        blunder: false,
        recordable: false,
      });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    const retry = await screen.findByRole("button", { name: /^retry$/i });

    await act(async () => {
      fireEvent.click(retry);
    });

    await waitFor(() => {
      expect(mockCoordinator.restartAnalysisWorker).toHaveBeenCalledTimes(1);
      expect(mockAnalyzeMove.mock.calls).toContainEqual([
        STARTING_FEN,
        "e2e4",
        "white",
        0,
      ]);
      expect(getNextOpponentMoveMock).toHaveBeenCalled();
    });
  });

  it("records resignation on revert, then continues in practice mode", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
    expect(
      screen.getByText("Reverting records this game as a resignation"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
    expect(
      screen.queryByText("Reverting records this game as a resignation"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/^practice$/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
    endGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      result: "resign",
      ended_at: "2026-04-19T00:00:00Z",
      rating: {
        rating_before: 1200,
        rating_after: 1184,
        is_provisional: true,
      },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
    });

    expect(
      screen.queryByText("Reverting records this game as a resignation"),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/^practice$/i)).toBeInTheDocument();
    expect(screen.getByText(/no moves yet/i)).toBeInTheDocument();
    expect(uploadSessionMovesMock).toHaveBeenCalledWith(
      "session-characterization",
      expect.any(Array),
      // Terminal resign-before-revert flags the single opportunity recompute (g-y90g).
      expect.objectContaining({ recomputeOpportunity: true }),
    );
    expect(endGameMock).toHaveBeenCalledWith(
      "session-characterization",
      "resign",
      expect.any(String),
      true,
      0,
    );

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "d2", targetSquare: "d4" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    });
  });

  it("keeps the revert modal open with an inline error when sealing resignation fails", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    uploadSessionMovesMock.mockRejectedValueOnce(new Error("Network down"));

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
    });

    expect(
      screen.getByText("Reverting records this game as a resignation"),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Network down");
    expect(screen.queryByText(/^practice$/i)).not.toBeInTheDocument();
  });

  it("freezes move entry while a rated revert is being sealed", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    let resolveUpload: ((value: { moves_inserted: number }) => void) | null = null;
    uploadSessionMovesMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveUpload = resolve;
      }),
    );
    endGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      result: "resign",
      ended_at: "2026-04-19T00:00:00Z",
      rating: {
        rating_before: 1200,
        rating_after: 1184,
        is_provisional: true,
      },
    });

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
    });

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /recording resignation/i }),
      ).toBeDisabled();
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-allow-dragging",
      "false",
    );

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "d2", targetSquare: "d4" });
    });

    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();

    await act(async () => {
      resolveUpload?.({ moves_inserted: 2 });
    });

    await waitFor(() => {
      expect(screen.getByText(/^practice$/i)).toBeInTheDocument();
    });
  });

  it("disables move-list actions while a rated revert is being sealed", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    let resolveUpload: ((value: { moves_inserted: number }) => void) | null = null;
    uploadSessionMovesMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveUpload = resolve;
      }),
    );
    endGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      result: "resign",
      ended_at: "2026-04-19T00:00:00Z",
      rating: {
        rating_before: 1200,
        rating_after: 1184,
        is_provisional: true,
      },
    });

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
    });

    await waitFor(() => {
      expect(screen.getByTitle("Reset game")).toBeDisabled();
    });

    expect(screen.getByTitle("Resign")).toBeDisabled();
    expect(screen.getByTitle("Revert last move")).toBeDisabled();
    expect(screen.getByTitle("Flip board")).toBeDisabled();

    await act(async () => {
      resolveUpload?.({ moves_inserted: 2 });
    });
  });

  it("drops an already in-flight opponent reply once revert sealing begins", async () => {
    await startGameAsWhite();

    let resolveOpponentMove!: (value: {
      mode: "engine";
      move: { uci: string; san: string };
      target_blunder_id: null;
      decision_source: "backend_engine";
    }) => void;
    getNextOpponentMoveMock.mockReset();
    getNextOpponentMoveMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOpponentMove = resolve;
      }),
    );

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));

    let resolveUpload!: (value: { moves_inserted: number }) => void;
    uploadSessionMovesMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveUpload = resolve;
      }),
    );
    endGameMock.mockResolvedValueOnce({
      session_id: "session-characterization",
      result: "resign",
      ended_at: "2026-04-19T00:00:00Z",
      rating: {
        rating_before: 1200,
        rating_after: 1184,
        is_provisional: true,
      },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
    });

    await act(async () => {
      resolveOpponentMove({
        mode: "engine",
        move: { uci: "d7d5", san: "d5" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });
    });

    expect(screen.queryByRole("button", { name: /d5/i })).not.toBeInTheDocument();

    await act(async () => {
      resolveUpload({ moves_inserted: 2 });
    });

    await waitFor(() => {
      expect(screen.getByText(/^practice$/i)).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: /d5/i })).not.toBeInTheDocument();
  });

  it("applies player move through square-click flow and requests opponent reply", async () => {
    await startGameAsWhite();
    expect(capturedSquareClick).not.toBeNull();

    await act(async () => {
      capturedSquareClick?.({ square: "e2" });
    });

    await act(async () => {
      capturedSquareClick?.({ square: "e4" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledWith(
        "session-characterization",
        expect.any(String),
        ["e2e4"],
      );
    });
  });

  it("closes ghost info when clicking outside the popover anchor", async () => {
    getNextOpponentMoveMock.mockResolvedValueOnce({
      mode: "ghost",
      move: { uci: "e7e5", san: "e5" },
      target_blunder_id: 42,
      target_blunder_srs: {
        blunder_id: 42,
        pass_count: 2,
        fail_count: 1,
        pass_streak: 1,
        last_reviewed_at: "2026-02-01T12:00:00Z",
        created_at: "2026-01-15T12:00:00Z",
      },
      target_fen:
        "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
      decision_source: "ghost_path",
    });

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /toggle ghost info/i }),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /toggle ghost info/i }));
    expect(
      screen.getByText("Ghost Target Blunder Position"),
    ).toBeInTheDocument();

    fireEvent.mouseDown(document.body);

    await waitFor(() => {
      expect(
        screen.queryByText("Ghost Target Blunder Position"),
      ).not.toBeInTheDocument();
    });
  });

  it("keeps Replay Ghost target info while the reviewed move waits for its reply", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 42,
        target_fen:
          "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockReturnValueOnce(new Promise(() => undefined));

    await startGameAsWhite();
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await screen.findByRole("button", { name: /toggle ghost info/i });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    });

    expect(screen.getByText("Replay Ghost")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /toggle ghost info/i }),
    ).toBeInTheDocument();
  });

  it("opens the finished game from the post-game View Analysis action", async () => {
    const onViewAnalysis = vi.fn();
    await startGameAsWhite(onViewAnalysis);

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /view analysis/i }),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /view analysis/i }));

    expect(onViewAnalysis).toHaveBeenCalledWith("session-characterization");
  });

  // g-e01b: the post-game History button was removed as redundant with View
  // Analysis — both opened the just-finished game.
  it("does not offer a post-game History action", async () => {
    const onViewAnalysis = vi.fn();
    await startGameAsWhite(onViewAnalysis);

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /view analysis/i }),
      ).toBeInTheDocument();
    });

    expect(
      screen.queryByRole("button", { name: /^history$/i }),
    ).not.toBeInTheDocument();
  });

  // An abandoned drill is hidden server-side, so its /analysis is a 404: the
  // banner must not offer a link to it (g-mtd3h).
  it("does not offer View Analysis after resigning an active drill", async () => {
    await serveRootReachingRouteMove();

    fireEvent.click(screen.getByRole("button", { name: /^abandon$/i }));
    fireEvent.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: /^resign$/i,
      }),
    );

    expect(await screen.findByText("Drill abandoned.")).toBeInTheDocument();
    expect(useGameStore.getState().drillState).toBe("abandoned");
    expect(
      screen.queryByRole("button", { name: /view analysis/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /new drill/i })).toBeInTheDocument();
  });

  // ---- Instant "Again" + gear settings on drill end (g-osni) -------------
  const makeDrillResponse = (overrides: Record<string, unknown> = {}) => ({
    session_id: "drill-restart",
    mode: "drill",
    drill_state: "active",
    opening_key: "target-fen",
    opening_name: "Target",
    opening_family: "Target",
    eco: null,
    depth: 1,
    player_color: "white",
    engine_elo: 1500,
    strictness: "lenient",
    strictness_cp: 20,
    is_rated: false,
    rated_start_ply: null,
    normal_started_at: null,
    converted_at: null,
    ...overrides,
  });

  it("instant Again restarts the drill with exact opening/side/strictness (difficulty resampled) and no overlay", async () => {
    await driveOffRouteFail();
    useGameStore.setState({
      playerColor: "white",
      drillStrictness: "lenient",
      drillStrictnessCp: 20,
    });
    mockCoordinator.flushPendingUploads.mockClear();
    mockCoordinator.stopSessionUploads.mockClear();
    startDrillMock.mockResolvedValueOnce(makeDrillResponse());

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith({
      route_mode: "auto",
        opening_key: "target-fen",
        player_color: "white",
        // Difficulty is re-randomized (g-ncvm), so any sampled bin is valid.
        engine_elo: expect.any(Number),
        strictness: "lenient",
        // Exact cp preserved — a 20cp drill restarts at 20cp, not a rounded 25.
        strictness_cp: 20,
        schedule: { kind: "next", focus: null },
      });
    });
    expect(mockCoordinator.flushPendingUploads).not.toHaveBeenCalled();
    expect(mockCoordinator.stopSessionUploads).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByRole("button", { name: /start drill/i }),
    ).not.toBeInTheDocument();
  });

  describe("scheduled drills", () => {
    const anchor = {
      opening_key: "chosen-fen",
      opening_name: "Chosen",
      opening_family: "Chosen",
      eco: null,
      depth: 1,
      line: null,
      route_mode: "auto",
    };
    const focus = { fen: "focus-fen", line: ["e2e4", "c7c5"] };
    const assigned = (index = 0) => ({
      opening_key: `target-${index}`,
      session_id: `scheduled-${index}`,
      route_mode: "prefer_line",
      assignment: {
        anchor,
        focus,
        fallback_reason: null,
        target: {
          position_fen: `target-${index}`,
          parent_fen: "parent",
          uci: "d7d6",
          san: "d6",
          name: "Chosen",
        },
        route: ["e2e4", "c7c5", "g1f3", "d7d6"],
        guide_sans: ["e4", "c5", "Nf3", "d6"],
      },
    });
    const stop = (extra: Record<string, unknown> = {}) =>
      act(() => {
        useGameStore.setState({
          playerColor: "white",
          drillStrictness: "lenient",
          drillStrictnessCp: 20,
          drillState: "failed",
          drillTerminalReason: "off_route",
          ...extra,
        });
      });
    const stoppedScheduled = async () => {
      await driveOffRouteFail();
      const { opening_key, assignment } = assigned();
      stop({ drillOpeningKey: opening_key, drillAssignment: assignment });
    };

    it("Next variation keeps the chosen opening however often it is pressed", async () => {
      await stoppedScheduled();
      for (let index = 1; index <= 10; index += 1) {
        startDrillMock.mockResolvedValueOnce(makeDrillResponse(assigned(index)));
        const next = await screen.findByRole("button", { name: "Next variation" });
        await act(async () => {
          fireEvent.click(next);
        });
        await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(index));
        expect(startDrillMock).toHaveBeenLastCalledWith(
          expect.objectContaining({
            opening_key: "chosen-fen",
            route_mode: "auto",
            line: undefined,
            schedule: { kind: "next", focus },
          }),
        );
        await waitFor(() =>
          expect(useGameStore.getState().drillOpeningKey).toBe(`target-${index}`),
        );
        stop();
      }
    });

    it.each([
      ["no_book_replies", "Again"],
      ["anchor_off_book", "Again"],
      // The player may learn a move that leads to one.
      ["no_known_move", "Next variation"],
    ] as const)("after a %s fallback offers %s", async (fallback_reason, label) => {
      await driveOffRouteFail();
      const { assignment } = assigned();
      stop({
        drillAssignment: { ...assignment, fallback_reason, target: null, route: null },
      });
      expect(await screen.findByRole("button", { name: label })).toBeInTheDocument();
    });

    it("settings show the chosen opening, not the reply being drilled", async () => {
      await stoppedScheduled();
      fireEvent.click(screen.getByRole("button", { name: "Change drill settings" }));
      expect(await screen.findByText(/Chosen/, { selector: ".opening-picker__trigger, .opening-picker__trigger *" })).toBeInTheDocument();
    });

    it("shows the way to the target until it is reached", async () => {
      await stoppedScheduled();
      startDrillMock.mockResolvedValueOnce(makeDrillResponse(assigned(1)));
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Next variation" }));
      });
      const guide = await screen.findByRole("group", { name: "Moves to the drill" });
      expect(guide).toHaveTextContent("1.e4 c5 2.Nf3 d6");

      act(() => useGameStore.setState({ drillState: "root_reached", drillRootReachedPly: 4 }));
      expect(
        screen.queryByRole("group", { name: "Moves to the drill" }),
      ).not.toBeInTheDocument();
    });
  });

  it("instant Again re-randomizes opponent difficulty (g-ncvm)", async () => {
    await driveOffRouteFail();
    act(() => {
      useGameStore.setState({
        playerColor: "white",
        drillStrictness: "lenient",
        drillStrictnessCp: 20,
        engineElo: 1500,
        playerRating: 1500,
      });
    });
    // Math.random() === 0 makes sampleEloBin return MAIA_ELO_BINS[0] regardless
    // of rating, so the resampled bin is deterministic and ≠ the stored 1500.
    vi.spyOn(Math, "random").mockReturnValue(0);
    startDrillMock.mockResolvedValueOnce(makeDrillResponse());

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith(
        expect.objectContaining({ engine_elo: MAIA_ELO_BINS[0] }),
      );
    });
    // The resampled value drives the avatar/label refresh via the store.
    expect(useGameStore.getState().engineElo).toBe(MAIA_ELO_BINS[0]);
  });

  it("captures drill_again_clicked when Again is pressed", async () => {
    await driveOffRouteFail();
    act(() => {
      useGameStore.setState({
        playerColor: "white",
        drillStrictness: "lenient",
        drillStrictnessCp: 20,
        playerRating: 1500,
      });
    });
    // Mocked Math.random pins the resampled bin so we can assert the exact value.
    vi.spyOn(Math, "random").mockReturnValue(0);
    startDrillMock.mockResolvedValueOnce(makeDrillResponse());

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    expect(captureEventMock).toHaveBeenCalledWith("drill_again_clicked", {
      opening_key: "target-fen",
      player_color: "white",
      engine_elo: MAIA_ELO_BINS[0],
      surface: "drill_stop",
      opening_delta_state_at_click: "not_applicable",
    });
  });

  it("blocks repeated stopped-drill activations until the matching delta is fresh", async () => {
    useGameStore.setState({
      sessionId: "drill-wait",
      isGameActive: true,
      drillOpeningKey: "target-fen",
      drillOpeningName: "Target",
      drillState: "failed",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
      drillTerminalReason: "accuracy",
      playerColor: "white",
    });
    useGameStore.getState().setTerminalOpeningDelta("drill-wait", null);
    getOpeningDeltaPollSnapshotMock.mockReturnValue({
      trigger: "drill_accuracy_fail",
      elapsedMs: 1750,
      attemptCount: 2,
      requestErrorCount: 0,
    });

    render(<ChessGame />);
    const waiting = screen.getByRole("button", {
      name: "Updating score before another drill",
    });

    fireEvent.click(waiting, { detail: 1 });
    fireEvent.click(waiting, { detail: 1 });

    const blockedEvents = captureEventMock.mock.calls.filter(
      ([event]) => event === "drill_again_blocked",
    );
    expect(blockedEvents).toEqual([
      [
        "drill_again_blocked",
        {
          surface: "drill_stop",
          trigger: "drill_accuracy_fail",
          wait_elapsed_ms: 1750,
          input_method: "pointer",
          visibility: "visible",
        },
      ],
      [
        "drill_again_blocked",
        {
          surface: "drill_stop",
          trigger: "drill_accuracy_fail",
          wait_elapsed_ms: 1750,
          input_method: "pointer",
          visibility: "visible",
        },
      ],
    ]);
    expect(startDrillMock).not.toHaveBeenCalled();
    expect(abandonDrillMock).not.toHaveBeenCalled();

    act(() => {
      const state = useGameStore.getState();
      state.applyPolledOpeningDelta(
        "drill-wait",
        null,
        state.openingDeltaPollToken,
      );
    });
    startDrillMock.mockResolvedValueOnce(
      makeDrillResponse({ session_id: "drill-after-wait" }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^again$/i }), {
      detail: 1,
    });

    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(1));
    expect(captureEventMock).toHaveBeenCalledWith("drill_again_clicked", {
      opening_key: "target-fen",
      player_color: "white",
      engine_elo: expect.any(Number),
      surface: "drill_stop",
      opening_delta_state_at_click: "fresh",
    });
  });

  it("blocks the repeat-handler settings fallback while its adjacent gear remains usable", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    useGameStore.setState({
      sessionId: "drill-wait-settings",
      isGameActive: true,
      drillOpeningKey: "target-fen",
      drillState: "failed",
      drillStrictness: "standard",
      drillStrictnessCp: null,
      drillTerminalReason: "accuracy",
      playerColor: "white",
    });
    useGameStore
      .getState()
      .setTerminalOpeningDelta("drill-wait-settings", null);

    render(<ChessGame />);
    fireEvent.click(
      screen.getByRole("button", {
        name: "Updating score before another drill",
      }),
    );

    expect(startDrillMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /start drill/i })).toBeNull();
    expect(captureEventMock).toHaveBeenCalledWith("drill_again_blocked", {
      surface: "drill_stop",
      trigger: "unknown",
      wait_elapsed_ms: null,
      input_method: "programmatic",
      visibility: "visible",
    });

    fireEvent.click(
      screen.getByRole("button", { name: /change drill settings/i }),
    );
    expect(
      await screen.findByRole("button", { name: /start drill/i }),
    ).toBeInTheDocument();
  });

  it("opens the setup overlay instead of restarting when exact cp is missing", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    await driveOffRouteFail();
    useGameStore.setState({
      drillStrictness: "lenient",
      drillStrictnessCp: null,
    });

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    expect(startDrillMock).not.toHaveBeenCalled();
    expect(
      await screen.findByRole("button", { name: /start drill/i }),
    ).toBeInTheDocument();
    expect(captureEventMock).toHaveBeenCalledWith("drill_again_clicked", {
      opening_key: "target-fen",
      player_color: "white",
      engine_elo: null,
      surface: "drill_stop",
      opening_delta_state_at_click: "not_applicable",
    });
  });

  it("a drill restarted via Again still stops on a post-root bad move", async () => {
    await driveOffRouteFail();
    useGameStore.setState({
      playerColor: "white",
      boardOrientation: "white",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
    });
    startDrillMock.mockResolvedValueOnce(
      makeDrillResponse({
        session_id: "drill-restart",
        drill_state: "root_reached",
        strictness_cp: 25,
      }),
    );

    expect(drillCorrectionMoves()).toEqual(["You played e4", "Route move d4"]);

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    await waitFor(() => {
      expect(useGameStore.getState().sessionId).toBe("drill-restart");
      expect(useGameStore.getState().drillState).toBe("root_reached");
      // Exact strictness carried into the restarted drill.
      expect(useGameStore.getState().drillStrictnessCp).toBe(25);
    });

    // ...and the restarted drill starts clean: the correction is dropped on the
    // falling edge of the stop.
    await act(async () => {
      await Promise.resolve();
    });
    expect(drillCorrectionMoves()).toEqual([]);
    expect(screen.queryByText(/You played e4\./)).toBeNull();

    // A post-root move whose eval loss (delta 30) exceeds the 25cp threshold
    // must still fail the restarted drill.
    mockCoordinator.waitForAnalysis.mockReset();
    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "d2d4",
      bestEval: 40,
      playedEval: 10,
      currentPositionEval: 10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 30,
      classification: "mistake",
      blunder: false,
      recordable: false,
    });
    failDrillMock.mockResolvedValueOnce({
      session_id: "drill-restart",
      mode: "drill",
      drill_state: "failed",
      opening_key: "target-fen",
      opening_name: "Target",
      opening_family: "Target",
      eco: null,
      depth: 1,
      player_color: "white",
      engine_elo: 1500,
      strictness: "standard",
      strictness_cp: 25,
      is_rated: false,
      rated_start_ply: null,
      normal_started_at: null,
      converted_at: null,
      terminal_reason: "accuracy",
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(failDrillMock).toHaveBeenCalledWith(
        "drill-restart",
        "accuracy",
        0,
        { acceptedPly: null, missLossCp: 30 },
      );
      expect(useGameStore.getState().drillState).toBe("failed");
      expect(useGameStore.getState().drillTerminalReason).toBe("accuracy");
    });
  });

  it("disables the restart actions while a new drill is starting", async () => {
    await driveOffRouteFail();
    useGameStore.setState({
      playerColor: "white",
      drillStrictness: "lenient",
      drillStrictnessCp: 20,
    });
    let resolveStart: (value: unknown) => void = () => {};
    startDrillMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveStart = resolve;
      }),
    );

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    // Successful abandonment immediately finalizes the old drill locally, but its
    // result stays on screen until the replacement has started. Its replacement
    // actions must remain disabled until startDrill settles.
    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(1));
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /^again$/i }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: /change drill settings/i }),
      ).toBeDisabled();
    });

    await act(async () => {
      resolveStart(makeDrillResponse());
    });
  });

  it("keeps repeat disabled when freshness arrives during a settings replacement, then releases it on failure", async () => {
    pollFreshOpeningDeltaMock.mockClear();
    getOpeningRootsMock.mockResolvedValue({ families: [{
      family_name: "Target",
      roots: [{ opening_key: "target-fen", opening_name: "Target",
        opening_family: "Target", eco: null, depth: 1 }],
    }] });
    useGameStore.setState({
      sessionId: "drill-pending-replacement", isGameActive: true, isRated: false,
      drillOpeningKey: "target-fen", drillOpeningName: "Target",
      drillState: "failed", drillStrictness: "standard", drillStrictnessCp: 25,
      drillTerminalReason: "accuracy", playerColor: "white",
    });
    useGameStore.getState().setTerminalOpeningDelta("drill-pending-replacement", null);
    const owner = useGameStore.getState().openingScoreDelta!;
    let rejectStart!: (error: Error) => void;
    startDrillMock.mockReturnValueOnce(new Promise((_resolve, reject) => {
      rejectStart = reject;
    }));

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /change drill settings/i }));
    await waitFor(() => expect(screen.getByRole("combobox")).toHaveTextContent("Target"));
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    fireEvent.click(screen.getByRole("button", { name: /^start drill$/i }));
    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: "Updating score before another drill" })).toBeDisabled();

    act(() => {
      const state = useGameStore.getState();
      state.applyPolledOpeningDelta(
        owner.sessionId, [], state.openingDeltaPollToken,
        owner.source, owner.reconciliationToken,
      );
    });
    const repeat = screen.getByRole("button", { name: /^again$/i });
    expect(repeat).toBeDisabled();
    // Native disabled buttons suppress React click dispatch. This checks the
    // control, not the separate isStartingGame guard in the repeat handler.
    fireEvent.click(repeat);
    expect(startDrillMock).toHaveBeenCalledTimes(1);
    expect(startGameMock).not.toHaveBeenCalled();

    await act(async () => rejectStart(new Error("replacement unavailable")));
    expect(useGameStore.getState()).toMatchObject({
      sessionId: owner.sessionId, isGameActive: false, drillState: "abandoned",
      openingScoreDelta: { ...owner, items: [], freshness: "fresh" },
    });
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    expect(screen.getByRole("button", { name: /^again$/i })).toBeEnabled();
    expect(pollFreshOpeningDeltaMock).not.toHaveBeenCalled();

    startDrillMock.mockResolvedValueOnce(makeDrillResponse());
    fireEvent.click(screen.getByRole("button", { name: /^again$/i }));
    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(2));
    expect(captureEventMock).toHaveBeenCalledWith(
      "drill_again_clicked",
      expect.objectContaining({ opening_delta_state_at_click: "fresh" }),
    );
  });

  it("applies the opponent move when restarting an opponent-first drill", async () => {
    await driveOffRouteFail();
    act(() => {
      useGameStore.setState({
        playerColor: "black",
        boardOrientation: "black",
        drillStrictness: "lenient",
        drillStrictnessCp: 20,
      });
    });
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ player_color: "black" }));
    getNextOpponentMoveMock.mockClear();

    const again = await screen.findByRole("button", { name: /^again$/i });
    await act(async () => {
      fireEvent.click(again);
    });

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith(
        expect.objectContaining({ player_color: "black" }),
      );
    });
    // The opponent move must target the NEW session, not the abandoned one — the
    // direct call would have captured the pre-restart sessionId.
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledWith(
        "drill-restart",
        expect.any(String),
        expect.any(Array),
      );
    });
    expect(getNextOpponentMoveMock).not.toHaveBeenCalledWith(
      "session-characterization",
      expect.anything(),
      expect.anything(),
    );
  });

  it("gear opens the overlay seeded from the store, ignoring conflicting localStorage", async () => {
    getOpeningRootsMock.mockResolvedValue({
      families: [
        {
          family_name: "Target",
          roots: [
            {
              opening_key: "target-fen",
              opening_name: "Target Opening",
              opening_family: "Target",
              eco: null,
              depth: 1,
            },
            {
              opening_key: "other-fen",
              opening_name: "Other Opening",
              opening_family: "Other",
              eco: null,
              depth: 1,
            },
          ],
        },
      ],
    });
    localStorage.setItem(
      "ghostreplay_drill_prefs",
      JSON.stringify({
        openingKey: "other-fen",
        engineElo: 800,
        strictnessCp: 50,
        playerColor: "black",
      }),
    );
    await driveOffRouteFail();
    act(() => {
      useGameStore.setState({
        playerColor: "white",
        engineElo: 1500,
        playerRating: 1500,
        drillStrictness: "lenient",
        drillStrictnessCp: 20,
      });
    });
    // Opening difficulty is resampled (g-ncvm), not seeded from store/localStorage.
    vi.spyOn(Math, "random").mockReturnValue(0);

    const gear = await screen.findByRole("button", {
      name: /change drill settings/i,
    });
    await act(async () => {
      fireEvent.click(gear);
    });

    expect(
      await screen.findByRole("button", { name: /start drill/i }),
    ).toBeInTheDocument();
    // Difficulty is re-randomized to MAIA_ELO_BINS[0] (mocked) and seeds the
    // panel draft only; opening the overlay does NOT mutate the store engineElo
    // (g-fxrm) — it commits on Start.
    expect(useGameStore.getState().engineElo).toBe(1500);
    // Drill side is now local state, decoupled from the store playerColorChoice;
    // the White side choice reflects the store's player_color in the draft.
    expect(screen.getByRole("button", { name: /^white$/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    // Strictness is force-always (g-09mu): neither the store's exact 20cp nor
    // the localStorage 50 pre-selects a tier — the panel opens unset and Start
    // is gated until the user picks one.
    expect(
      screen.getByText(/pick a strictness to start/i),
    ).toBeInTheDocument();
    for (const name of [/^strict$/i, /^standard$/i, /^lenient$/i]) {
      expect(screen.getByRole("button", { name })).toHaveAttribute(
        "aria-pressed",
        "false",
      );
    }
    expect(screen.getByRole("button", { name: /start drill/i })).toBeDisabled();
    // The store's opening is selected, not the localStorage one (picker trigger
    // shows the selected opening name).
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Target");
    });

    startDrillMock.mockResolvedValueOnce(makeDrillResponse());
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /start drill/i }));
    });
    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith(
        expect.objectContaining({
          opening_key: "target-fen",
          player_color: "white",
          engine_elo: MAIA_ELO_BINS[0],
          strictness: "standard",
          strictness_cp: 25,
        }),
      );
    });
    localStorage.removeItem("ghostreplay_drill_prefs");
  });

  it("opens the drill setup with no tier selected even when a saved strictnessCp pref exists (g-09mu force-always)", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    // A legacy pref with strictnessCp must NOT pre-select a tier.
    localStorage.setItem(
      "ghostreplay_drill_prefs",
      JSON.stringify({ engineElo: 1000, strictnessCp: 50, playerColor: "white" }),
    );

    render(<ChessGame />);

    // Overlay is open on mount (play mode); switch to the Drill tab.
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^drill$/i }));
    });

    expect(
      await screen.findByRole("button", { name: /start drill/i }),
    ).toBeDisabled();
    for (const name of [/^strict$/i, /^standard$/i, /^lenient$/i]) {
      expect(screen.getByRole("button", { name })).toHaveAttribute(
        "aria-pressed",
        "false",
      );
    }
    expect(
      screen.getByText(/pick a strictness to start/i),
    ).toBeInTheDocument();

    localStorage.removeItem("ghostreplay_drill_prefs");
  });

  it("clears a failed registered selection and retries when setup reopens", async () => {
    const targetFamily = {
      families: [
        {
          family_name: "Target",
          roots: [
            {
              opening_key: "target-fen",
              opening_name: "Target Opening",
              opening_family: "Target",
              eco: null,
              depth: 1,
            },
          ],
        },
      ],
    };
    let rejectInitialRoots!: (reason: unknown) => void;
    getOpeningRootsMock
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectInitialRoots = reject;
          }),
      )
      .mockResolvedValueOnce(targetFamily);

    await driveOffRouteFail();
    useGameStore.setState({ playerColor: "white", drillStrictnessCp: 20 });

    const gear = await screen.findByRole("button", {
      name: /change drill settings/i,
    });
    await act(async () => {
      fireEvent.click(gear);
    });

    await act(async () => {
      rejectInitialRoots(new Error("boom"));
      await Promise.resolve();
    });

    // The shared request failure surfaces on the trigger and clears the seeded
    // registered opening, so Start cannot launch a stale selection.
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent(
        /failed to load openings/i,
      );
    });
    expect(screen.getByRole("button", { name: /start drill/i })).toBeDisabled();

    // Reopening retries because the rejected cache entry was evicted.
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    });
    await act(async () => {
      fireEvent.click(
        await screen.findByRole("button", { name: /change drill settings/i }),
      );
    });

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Target");
    });
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(2);
  });

  it("keeps a pending shared roots load across drill setup close and reopen", async () => {
    const targetFamily = {
      families: [
        {
          family_name: "Target",
          roots: [
            {
              opening_key: "target-fen",
              opening_name: "Target Opening",
              opening_family: "Target",
              eco: null,
              depth: 1,
            },
          ],
        },
      ],
    };
    let resolveRoots!: (value: typeof targetFamily) => void;
    getOpeningRootsMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveRoots = resolve;
        }),
    );

    await driveOffRouteFail();
    fireEvent.click(
      await screen.findByRole("button", { name: /change drill settings/i }),
    );
    await screen.findByRole("button", { name: /^close$/i });

    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    fireEvent.click(
      await screen.findByRole("button", { name: /change drill settings/i }),
    );

    await act(async () => {
      resolveRoots(targetFamily);
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Target");
    });
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(1);
  });

  it.each(["failure", "late success"])("preserves complete history selection over sticky prefs and roots %s", async (outcome) => {
    const historyLine = ["c2c4", "e7e6", "b1c3", "g8f6", "d2d4", "d7d5"];
    const selection = {
      opening: { opening_key: fenAfter(historyLine), opening_name: "History opening", opening_family: "History family", eco: "D30", depth: 2 },
      line: historyLine,
      routeMode: "prefer_line" as const,
    };
    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ openingKey: "sticky", playerColor: "white" }));
    let resolveRoots!: (value: unknown) => void;
    let rejectRoots!: (error: Error) => void;
    getOpeningRootsMock.mockImplementation(() => new Promise((resolve, reject) => { resolveRoots = resolve; rejectRoots = reject; }));
    mockLocation = { pathname: "/play", state: { drillSetup: { selection, playerColor: "black" } } };
    render(<ChessGame />);
    await screen.findByRole("combobox");
    expect(screen.getByRole("combobox")).toHaveTextContent("D30");
    expect(screen.getByRole("button", { name: /^black$/i })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("note", { name: "Route guidance" })).toHaveTextContent(/other routes are allowed/);
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    fireEvent.change(screen.getByRole("slider", { name: /fine-tune strictness/i }), { target: { value: "30" } });
    await act(async () => {
      if (outcome === "failure") rejectRoots(new Error("roots unavailable"));
      else resolveRoots({ families: [{ family_name: "Sticky", roots: [{ ...selection.opening, opening_key: "sticky", opening_name: "Sticky" }] }] });
    });
    expect(screen.getByRole("combobox")).toHaveTextContent("History opening");
    expect(screen.getByRole("slider", { name: /fine-tune strictness/i })).toHaveValue("30");
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ ...selection.opening, route_mode: "prefer_line", player_color: "black" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(startDrillMock).toHaveBeenLastCalledWith(expect.objectContaining({ opening_key: selection.opening.opening_key, line: selection.line, route_mode: "prefer_line", player_color: "black", strictness_cp: 30 }));
    expect(useGameStore.getState()).toMatchObject({ drillRouteMode: "prefer_line", drillLine: selection.line, drillOpeningMetadata: { opening_family: "History family", eco: "D30", depth: 2 } });
    localStorage.removeItem("ghostreplay_drill_prefs");
  });

  it("restores sticky color on the next setup opening after a history selection", async () => {
    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ playerColor: "white" }));
    mockLocation = { pathname: "/play", state: { drillSetup: {
      playerColor: "black",
      selection: {
        opening: { opening_key: fenAfter(["c2c4", "e7e6"]), opening_name: "History opening", opening_family: "History family", eco: "D30", depth: 2 },
        line: ["c2c4", "e7e6"], routeMode: "prefer_line",
      },
    } } };
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    const { rerender } = render(<ChessGame />);
    await screen.findByRole("combobox");
    expect(screen.getByRole("button", { name: /^black$/i })).toHaveAttribute("aria-pressed", "true");

    // Reflect the router's replace after consuming the navigation seed.
    mockLocation = { pathname: "/play", state: null };
    rerender(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    });

    expect(screen.getByRole("button", { name: /^white$/i })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("combobox")).toHaveTextContent("History opening");
  });

  it("does not request an opponent move when preferred guidance is unsupported", async () => {
    mockLocation = { pathname: "/play", state: { drillSetup: { playerColor: "black", selection: {
      opening: { opening_key: fenAfter(["c2c4", "e7e6"]), opening_name: "History opening", opening_family: "History family", eco: "D30", depth: 2 },
      line: ["c2c4", "e7e6"], routeMode: "prefer_line",
    } } } };
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ session_id: "unsupported" }));
    abandonDrillMock.mockResolvedValueOnce({});
    render(<ChessGame />);
    fireEvent.click(await screen.findByRole("button", { name: /^standard$/i }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(await screen.findByText(/cannot honor the selected route guidance/)).toBeInTheDocument();
    expect(abandonDrillMock).toHaveBeenCalledWith("unsupported", undefined);
    expect(useGameStore.getState().isGameActive).toBe(false);
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it("ad-hoc card drill survives a getOpeningRoots() failure and sends its line", async () => {
    // A /openings card navigates with the target FEN + full line. The roots
    // fetch fails, but the synthetic selection must survive and Start Drill stay
    // live — the ad-hoc drill carries everything it needs.
    getOpeningRootsMock.mockRejectedValue(new Error("boom"));
    mockLocation = {
      state: {
        drillSetup: {
          targetFen: E4_C5_FEN,
          line: ["e2e4", "c7c5"],
          displayName: "Sicilian Defense",
          eco: null,
          playerColor: "white",
        },
      },
      pathname: "/play",
    };

    render(<ChessGame />);

    // The picker shows the synthesized name despite the failed roots fetch, and
    // Start Drill gates only on the selection + a strictness tier pick — not
    // the roots list.
    const start = await screen.findByRole("button", { name: /start drill/i });
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Sicilian Defense");
    });
    expect(start).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(start).not.toBeDisabled();

    startDrillMock.mockResolvedValueOnce(
      makeDrillResponse({ opening_key: E4_C5_FEN, opening_name: "Sicilian Defense", route_mode: "prefer_line" }),
    );
    await act(async () => {
      fireEvent.click(start);
    });

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith({
      route_mode: "prefer_line",
        opening_key: E4_C5_FEN,
        player_color: "white",
        engine_elo: expect.any(Number),
        strictness: expect.any(String),
        strictness_cp: expect.any(Number),
        line: ["e2e4", "c7c5"],
        schedule: { kind: "next", focus: null },
      });
    });
  });

  it("switches an ad-hoc card to a registered opening and starts a clean drill, dropping the ad-hoc line (g-fxrm)", async () => {
    // Roots resolve so the panel offers a registered opening to switch to.
    getOpeningRootsMock.mockResolvedValue({
      families: [
        {
          family_name: "Italian",
          roots: [
            {
              opening_key: "italian-key",
              opening_name: "Italian Game",
              opening_family: "Italian",
              eco: "C50",
              depth: 1,
            },
          ],
        },
      ],
    });
    // Ad-hoc card nav: synthetic opening + the full line.
    mockLocation = {
      state: {
        drillSetup: {
          targetFen: E4_C5_FEN,
          line: ["e2e4", "c7c5"],
          displayName: "Custom Najdorf",
          eco: null,
          playerColor: "white",
        },
      },
      pathname: "/play",
    };

    render(<ChessGame />);

    // The panel seeds the ad-hoc opening.
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Custom Najdorf");
    });

    // Switch to the registered opening. In the draft model this is local to the
    // panel and drops the ad-hoc line; ChessGame's seed scratch is not touched
    // until Start, where handleStartDrill syncs it from the committed draft.
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", { name: /Italian Game/ }));

    // Pick a strictness tier — Start is gated until one is chosen (g-09mu).
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));

    // Start the registered drill — the API must get the registered key with NO
    // ad-hoc line attached (g-fxrm Finding 2): the stale line cannot ride along.
    startDrillMock.mockResolvedValueOnce(
      makeDrillResponse({ opening_key: "italian-key", opening_name: "Italian Game" }),
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /start drill/i }));
    });
    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith(
        expect.objectContaining({ opening_key: "italian-key", line: undefined }),
      );
    });
    // The committed draft line is null, so the seed scratch is cleared (the
    // durable store line is likewise null), preventing later resurrection.
    expect(useGameStore.getState().drillLine).toBeNull();
  });

  const D02_ROOT = { opening_key: NF3_D4_FEN, opening_name: "Queen's Pawn Game: Symmetrical Variation", opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 };
  const A46_ROOT = { opening_key: A46_FEN, opening_name: "Indian Defense: Knights Variation", opening_family: "Indian Defense", eco: "A46", depth: 3 };

  it.each(["white", "black"] as const)("starts a transposed /openings tree route as preferred guidance over sticky prefs and late roots (%s)", async (playerColor) => {
    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ openingKey: A46_FEN, playerColor: playerColor === "white" ? "black" : "white" }));
    let resolveRoots!: (value: unknown) => void;
    getOpeningRootsMock.mockImplementation(() => new Promise((resolve) => { resolveRoots = resolve; }));
    mockLocation = { pathname: "/play", state: { drillSetup: {
      targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], displayName: D02_ROOT.opening_name, eco: "D02", playerColor,
    } } };
    render(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).toHaveTextContent("Symmetrical Variation"));
    expect(screen.getByRole("button", { name: new RegExp(`^${playerColor}$`, "i") })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("note", { name: "Route guidance" })).toHaveTextContent("Opponent follows the selected route when possible");
    await act(async () => { resolveRoots({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }, { family_name: "Queen's Pawn Game", roots: [D02_ROOT] }] }); });
    expect(screen.getByRole("combobox")).toHaveTextContent("Symmetrical Variation");

    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ ...D02_ROOT, route_mode: "prefer_line", player_color: playerColor }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(startDrillMock).toHaveBeenLastCalledWith(expect.objectContaining({
      opening_key: NF3_D4_FEN, line: NF3_D4_LINE, route_mode: "prefer_line", player_color: playerColor,
    }));
    expect(useGameStore.getState()).toMatchObject({
      drillOpeningKey: NF3_D4_FEN, drillRouteMode: "prefer_line", drillLine: NF3_D4_LINE,
      drillOpeningMetadata: { opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 },
    });
  });

  it("fails closed when the server does not honor a tree route's preferred guidance", async () => {
    getOpeningRootsMock.mockRejectedValue(new Error("roots unavailable"));
    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], playerColor: "black" } } };
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ ...D02_ROOT, session_id: "stale-backend", route_mode: "auto" }));
    abandonDrillMock.mockResolvedValueOnce({});
    render(<ChessGame />);
    fireEvent.click(await screen.findByRole("button", { name: /^standard$/i }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(await screen.findByText(/cannot honor the selected route guidance/)).toBeInTheDocument();
    expect(abandonDrillMock).toHaveBeenCalledWith("stale-backend", undefined);
    expect(useGameStore.getState().isGameActive).toBe(false);
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it.each([
    ["without a line", undefined],
    ["with an empty line", [] as string[]],
  ])("resolves a legacy FEN-only navigation %s through the registered roots", async (_label, line) => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: `${A46_FEN} 2 2`, ...(line ? { line } : {}), playerColor: "black" } } };
    render(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).toHaveTextContent("Knights Variation"));
    expect(screen.getByRole("note", { name: "Route guidance" })).toHaveTextContent(/automatic/i);
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ ...A46_ROOT, player_color: "black" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(startDrillMock).toHaveBeenLastCalledWith(expect.objectContaining({
      opening_key: A46_FEN, line: undefined, route_mode: "auto", player_color: "black",
    }));
  });

  it("leaves an unregistered legacy FEN-only navigation unselected", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: fenAfter(["h2h3"]), playerColor: "white" } } };
    render(<ChessGame />);
    await waitFor(() => expect(getOpeningRootsMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(screen.getByRole("button", { name: /^start drill$/i })).toBeDisabled();
    expect(startDrillMock).not.toHaveBeenCalled();
  });

  it.each([false, true])("never restores sticky automatic guidance for a rejected tree route (live drill: %s)", async (liveDrill) => {
    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ openingKey: A46_FEN, playerColor: "white" }));
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    if (liveDrill) {
      useGameStore.setState({
        sessionId: "live-drill", isGameActive: true, drillState: "active", drillOpeningKey: NF3_D4_FEN,
        drillOpeningName: D02_ROOT.opening_name, drillOpeningMetadata: { opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 },
        drillLine: [...NF3_D4_LINE], drillRouteMode: "prefer_line", playerColor: "white",
      });
    }
    // 4.Nf3 is a book edge into A46 that repeats ply 3: the tree never settles on it.
    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: A46_FEN, line: [...CYCLIC_LINE], playerColor: "white" } } };
    render(<ChessGame />);
    await waitFor(() => expect(getOpeningRootsMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    expect(screen.getByRole("combobox")).not.toHaveTextContent("Knights Variation");
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(screen.getByRole("button", { name: /^start drill$/i })).toBeDisabled();
    expect(startDrillMock).not.toHaveBeenCalled();
    expect(abandonDrillMock).not.toHaveBeenCalled();
    if (liveDrill) {
      expect(useGameStore.getState()).toMatchObject({ sessionId: "live-drill", isGameActive: true, drillState: "active" });
    }
  });

  it("clears a locally picked opening when a rejected route arrives while setup is open", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    // An unregistered FEN-only navigation opens setup with no selection.
    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: fenAfter(["h2h3"]), playerColor: "white" } } };
    const { rerender } = render(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", { name: /Knights Variation/ }));
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(screen.getByRole("button", { name: /^start drill$/i })).not.toBeDisabled();

    mockLocation = { pathname: "/play", state: { drillSetup: { targetFen: A46_FEN, line: [...CYCLIC_LINE], playerColor: "white" } } };
    rerender(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).not.toHaveTextContent("Knights Variation"));
    expect(screen.getByRole("button", { name: /^start drill$/i })).toBeDisabled();
    expect(startDrillMock).not.toHaveBeenCalled();
  });

  it.each([
    ["an automatic selection without its line", { opening: A46_ROOT, routeMode: "auto" }],
    ["an automatic selection with a cyclic line", { opening: A46_ROOT, line: [...CYCLIC_LINE], routeMode: "auto" }],
    ["a selection without an opening", { line: null, routeMode: "auto" }],
  ])("rejects %s from navigation without abandoning a live drill", async (_label, selection) => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    useGameStore.setState({
      sessionId: "live-drill", isGameActive: true, drillState: "active", drillOpeningKey: NF3_D4_FEN,
      drillOpeningName: D02_ROOT.opening_name, drillOpeningMetadata: { opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 },
      drillLine: [...NF3_D4_LINE], drillRouteMode: "prefer_line", playerColor: "white",
    });
    mockLocation = { pathname: "/play", state: { drillSetup: { selection, playerColor: "white" } } };
    render(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    expect(screen.getByRole("combobox")).not.toHaveTextContent("Knights Variation");
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(screen.getByRole("button", { name: /^start drill$/i })).toBeDisabled();
    expect(startDrillMock).not.toHaveBeenCalled();
    expect(abandonDrillMock).not.toHaveBeenCalled();
    expect(useGameStore.getState()).toMatchObject({ sessionId: "live-drill", isGameActive: true, drillState: "active" });
  });

  it.each([
    ["an unregistered route-free automatic selection", { selection: { opening: { ...A46_ROOT, opening_key: fenAfter(["h2h3"]) }, line: null, routeMode: "auto" } }],
    ["a rejected route alongside a legacy opening key", { targetFen: A46_FEN, line: [...CYCLIC_LINE], openingKey: A46_FEN }],
  ])("leaves %s unselected without abandoning a live drill", async (_label, drillSetup) => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    useGameStore.setState({
      sessionId: "live-drill", isGameActive: true, drillState: "active", drillOpeningKey: NF3_D4_FEN,
      drillOpeningName: D02_ROOT.opening_name, drillOpeningMetadata: { opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 },
      drillLine: [...NF3_D4_LINE], drillRouteMode: "prefer_line", playerColor: "white",
    });
    mockLocation = { pathname: "/play", state: { drillSetup: { ...drillSetup, playerColor: "white" } } };
    render(<ChessGame />);
    await waitFor(() => expect(getOpeningRootsMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    expect(screen.getByRole("button", { name: /^start drill$/i })).toBeDisabled();
    expect(startDrillMock).not.toHaveBeenCalled();
    expect(abandonDrillMock).not.toHaveBeenCalled();
    expect(useGameStore.getState()).toMatchObject({ sessionId: "live-drill", isGameActive: true, drillState: "active" });
  });

  it("resolves a route-free automatic selection through the registered roots", async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    mockLocation = { pathname: "/play", state: { drillSetup: {
      selection: { opening: { ...A46_ROOT, opening_key: `${A46_FEN} 2 2`, opening_name: "Stale name" }, line: null, routeMode: "auto" },
      playerColor: "black",
    } } };
    render(<ChessGame />);
    await waitFor(() => expect(screen.getByRole("combobox")).toHaveTextContent("Knights Variation"));
    expect(screen.getByRole("button", { name: /^black$/i })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    startDrillMock.mockResolvedValueOnce(makeDrillResponse({ ...A46_ROOT, player_color: "black" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^start drill$/i })); });
    expect(startDrillMock).toHaveBeenLastCalledWith(expect.objectContaining({
      opening_key: A46_FEN, line: undefined, route_mode: "auto", player_color: "black",
    }));
  });

  it("ignores a malformed saved opening key instead of crashing", async () => {
    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ openingKey: 42, playerColor: "black" }));
    getOpeningRootsMock.mockResolvedValue({ families: [{ family_name: "Indian Defense", roots: [A46_ROOT] }] });
    render(<ChessGame />);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^drill$/i })); });
    await waitFor(() => expect(getOpeningRootsMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("combobox")).not.toBeDisabled());
    expect(screen.getByRole("combobox")).not.toHaveTextContent("Knights Variation");
    expect(screen.getByRole("button", { name: /^black$/i })).toHaveAttribute("aria-pressed", "true");
    localStorage.removeItem("ghostreplay_drill_prefs");
  });

  // Reaches the natural-end PostGameBanner ("Another drill") branch. Resigning is
  // scaffolding for gameResult + showPostGamePrompt; the drillState the branch keys
  // on ("failed") is set the way naturalEndDrill's contract echo sets it
  // (useChessGameLifecycle.ts:436). Resign itself finalizes to "abandoned" and can
  // no longer produce this state (g-drill-failed-overwrite).
  const reachNaturalEndDrillBanner = async () => {
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    await startGameAsWhite();
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "active",
        drillStrictness: "lenient",
        drillStrictnessCp: 20,
        playerColor: "white",
      });
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    await act(async () => {
      fireEvent.click(screen.getByText("Resign"));
    });
    act(() => {
      useGameStore.getState().setDrillState("failed");
      const state = useGameStore.getState();
      state.applyPolledOpeningDelta(
        state.sessionId!,
        null,
        state.openingDeltaPollToken,
      );
    });

    expect(
      await screen.findByRole("button", { name: /another drill/i }),
    ).toBeInTheDocument();
    expect(useGameStore.getState().gameResult).not.toBeNull();
  };

  it("blocks natural-end Another drill until freshness, then restarts from the same surface", async () => {
    await reachNaturalEndDrillBanner();
    const sessionId = useGameStore.getState().sessionId!;
    act(() => {
      useGameStore.getState().setTerminalOpeningDelta(sessionId, null);
    });
    getOpeningDeltaPollSnapshotMock.mockReturnValue({
      trigger: "drill_natural_end",
      elapsedMs: 1500,
      attemptCount: 2,
      requestErrorCount: 0,
    });

    const waiting = await screen.findByRole("button", {
      name: "Updating score before another drill",
    });
    fireEvent.click(waiting, { detail: 1 });

    expect(startDrillMock).not.toHaveBeenCalled();
    expect(captureEventMock).toHaveBeenCalledWith("drill_again_blocked", {
      surface: "post_game",
      trigger: "drill_natural_end",
      wait_elapsed_ms: 1500,
      input_method: "pointer",
      visibility: "visible",
    });

    act(() => {
      const state = useGameStore.getState();
      state.applyPolledOpeningDelta(
        sessionId,
        [],
        state.openingDeltaPollToken,
      );
    });
    startDrillMock.mockResolvedValueOnce(makeDrillResponse());
    fireEvent.click(
      screen.getByRole("button", { name: /another drill/i }),
      { detail: 1 },
    );

    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(1));
    expect(captureEventMock).toHaveBeenCalledWith(
      "drill_again_clicked",
      expect.objectContaining({
        surface: "post_game",
        opening_delta_state_at_click: "fresh",
      }),
    );
  });

  it("natural-end Another drill restarts instantly with exact opening/side/strictness (difficulty resampled)", async () => {
    await reachNaturalEndDrillBanner();
    startDrillMock.mockResolvedValueOnce(makeDrillResponse());

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /another drill/i }));
    });

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith({
      route_mode: "auto",
        opening_key: "target-fen",
        player_color: "white",
        // Difficulty is re-randomized (g-ncvm), so any sampled bin is valid.
        engine_elo: expect.any(Number),
        strictness: "lenient",
        strictness_cp: 20,
        schedule: { kind: "next", focus: null },
      });
    });
    expect(
      screen.queryByRole("button", { name: /start drill/i }),
    ).not.toBeInTheDocument();
  });

  it("failed natural-end restart keeps the banner and shows the error in place", async () => {
    await reachNaturalEndDrillBanner();
    const leaves = abandonDrillMock.mock.calls.length;
    startDrillMock.mockRejectedValueOnce(new Error("network down"));

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /another drill/i }));
    });

    expect(await screen.findByText("network down")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /another drill/i })).toBeEnabled();
    expect(useGameStore.getState().gameResult).not.toBeNull();
    expect(
      screen.queryByRole("button", { name: /start drill/i }),
    ).not.toBeInTheDocument();
    // It was over already, so the server is not told twice.
    expect(abandonDrillMock).toHaveBeenCalledTimes(leaves);
  });

  it("shakes the board and blocks the move on a board CLICK while reviewing a past move (g-1y68 A3)", async () => {
    await startGameAsWhite();

    // Play e4; the beforeEach mock auto-replies d5, giving a 2-ply live game.
    await act(async () => {
      capturedSquareClick?.({ square: "e2" });
    });
    await act(async () => {
      capturedSquareClick?.({ square: "e4" });
    });
    await waitFor(() => {
      expect(useGameStore.getState().moveHistory).toHaveLength(2);
    });

    // Park on the first ply — live game, reviewing a past move.
    act(() => {
      useGameStore.getState().setViewIndex(0);
    });

    const movesBefore = useGameStore.getState().moveHistory.length;
    const opponentCallsBefore = getNextOpponentMoveMock.mock.calls.length;

    await act(async () => {
      capturedSquareClick?.({ square: "e2" });
    });

    // No move attempted, no opponent request, and the board shakes.
    expect(useGameStore.getState().moveHistory).toHaveLength(movesBefore);
    expect(getNextOpponentMoveMock.mock.calls.length).toBe(opponentCallsBefore);
    expect(
      document.querySelector(".chessboard-square-measure--nudge"),
    ).not.toBeNull();
  });

  it("shakes the board and rejects a DRAG while reviewing a past move (g-1y68 A3)", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedSquareClick?.({ square: "e2" });
    });
    await act(async () => {
      capturedSquareClick?.({ square: "e4" });
    });
    await waitFor(() => {
      expect(useGameStore.getState().moveHistory).toHaveLength(2);
    });

    act(() => {
      useGameStore.getState().setViewIndex(0);
    });

    // The board is draggable while reviewing purely so a drag attempt reaches us.
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-allow-dragging",
      "true",
    );

    const movesBefore = useGameStore.getState().moveHistory.length;
    const opponentCallsBefore = getNextOpponentMoveMock.mock.calls.length;

    let dropResult: boolean | undefined;
    await act(async () => {
      dropResult = capturedPieceDrop?.({
        sourceSquare: "e2",
        targetSquare: "e4",
      });
    });

    // Drop rejected (piece snaps back), no move, no opponent request, shake fires.
    expect(dropResult).toBe(false);
    expect(useGameStore.getState().moveHistory).toHaveLength(movesBefore);
    expect(getNextOpponentMoveMock.mock.calls.length).toBe(opponentCallsBefore);
    expect(
      document.querySelector(".chessboard-square-measure--nudge"),
    ).not.toBeNull();
  });

  it("does not shake on a board click while merely waiting for the opponent (g-1y68 A3)", async () => {
    await startGameAsWhite();

    // Hold the opponent reply pending so the board stays live but not the
    // player's turn — a different situation that must stay a silent no-op.
    getNextOpponentMoveMock.mockReset();
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => {}));

    await act(async () => {
      capturedSquareClick?.({ square: "e2" });
    });
    await act(async () => {
      capturedSquareClick?.({ square: "e4" });
    });
    await waitFor(() => {
      expect(useGameStore.getState().moveHistory).toHaveLength(1);
    });

    await act(async () => {
      capturedSquareClick?.({ square: "d2" });
    });

    expect(useGameStore.getState().moveHistory).toHaveLength(1);
    expect(
      document.querySelector(".chessboard-square-measure--nudge"),
    ).toBeNull();
  });

});

describe("ChessGame eval bar behavior", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    startGameMock.mockResolvedValue({
      session_id: "session-eval",
      engine_elo: 1500,
      player_color: "white",
    });
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
  });

  it("keeps prior eval displayed while latest move analysis is pending", async () => {
    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    // Only the earlier move has analysis so far.
    act(() => {
      gameAnalysisStore.getState().resolveAnalysis(0, {
        id: "analysis-0",
        move: "e2e4",
        bestMove: "e2e4",
        bestEval: 80,
        playedEval: 80,
        currentPositionEval: 80,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 0,
        classification: "best" as const,
        blunder: false,
        recordable: false,
      });
    });

    await waitFor(() => {
      expect(
        screen.getByRole("img", { name: "Evaluation +0.8" }),
      ).toBeInTheDocument();
    });
  });
});

describe("ChessGame clipboard copy", () => {
  const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(
    navigator,
    "clipboard",
  );

  const setClipboard = (clipboard: Pick<Clipboard, "writeText"> | undefined) => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: clipboard,
    });
  };

  const gameplaySnapshot = () => {
    const { liveFen, moveHistory, viewIndex, isGameActive, gameResult } =
      useGameStore.getState();
    return {
      liveFen,
      moveHistory: moveHistory.map((move) => ({ ...move })),
      viewIndex,
      isGameActive,
      gameResult,
    };
  };

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    getOpeningRootsMock.mockReset();
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
    setClipboard(undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
    if (originalClipboardDescriptor) {
      Object.defineProperty(
        navigator,
        "clipboard",
        originalClipboardDescriptor,
      );
    } else {
      Reflect.deleteProperty(navigator, "clipboard");
    }
    vi.restoreAllMocks();
  });

  const startGameAsWhite = async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-clipboard",
      engine_elo: 1500,
      player_color: "white",
    });

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });
  };

  it("copies the FEN displayed for a historical position and confirms success", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^e4$/i }));
    await waitFor(() => {
      expect(screen.getByTestId("chessboard")).toHaveAttribute(
        "data-position",
        E4_FEN,
      );
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Copy position FEN" }),
    );

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(E4_FEN);
      expect(screen.getByText("FEN copied")).toBeInTheDocument();
    });
  });

  it("auto-dismisses each success notice after its own full lifetime", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    await startGameAsWhite();
    const copyButton = screen.getByRole("button", {
      name: "Copy position FEN",
    });

    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(copyButton);
    });
    expect(screen.getByText("FEN copied")).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(1_799));
    expect(screen.getByText("FEN copied")).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByText("FEN copied")).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(copyButton);
    });
    act(() => vi.advanceTimersByTime(1_000));

    await act(async () => {
      fireEvent.click(copyButton);
    });
    act(() => vi.advanceTimersByTime(800));
    expect(screen.getByText("FEN copied")).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(999));
    expect(screen.getByText("FEN copied")).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByText("FEN copied")).not.toBeInTheDocument();
    expect(writeText).toHaveBeenCalledTimes(3);
  });

  it("reports an unavailable Clipboard API without changing gameplay state", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    await startGameAsWhite();
    const beforeCopy = gameplaySnapshot();

    fireEvent.click(
      screen.getByRole("button", { name: "Copy position FEN" }),
    );

    await waitFor(() => {
      expect(screen.getByText("Couldn't copy FEN")).toBeInTheDocument();
    });
    expect(consoleError).toHaveBeenCalledWith(
      "[Clipboard] Clipboard API is unavailable",
    );
    expect(gameplaySnapshot()).toEqual(beforeCopy);
  });

  it("handles a rejected clipboard write without changing gameplay state", async () => {
    const rejection = new DOMException("Document is not focused", "NotAllowedError");
    const writeText = vi.fn().mockRejectedValue(rejection);
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    setClipboard({ writeText });
    await startGameAsWhite();
    const beforeCopy = gameplaySnapshot();

    fireEvent.click(
      screen.getByRole("button", { name: "Copy position FEN" }),
    );

    await waitFor(() => {
      expect(screen.getByText("Couldn't copy FEN")).toBeInTheDocument();
    });
    expect(writeText).toHaveBeenCalledWith(STARTING_FEN);
    expect(consoleError).toHaveBeenCalledWith(
      "[Clipboard] Failed to copy position FEN:",
      rejection,
    );
    expect(gameplaySnapshot()).toEqual(beforeCopy);
  });
});

describe("ChessGame blunder recording", () => {
  beforeEach(() => {
    // jsdom doesn't implement scrollIntoView
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    endGameMock.mockResolvedValue({});
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
    recordBlunderMock.mockResolvedValue({
      blunder_id: 1,
      position_id: 10,
      positions_created: 3,
      is_new: true,
    });
    recordManualBlunderMock.mockResolvedValue({
      blunder_id: 2,
      position_id: 11,
      positions_created: 1,
      is_new: true,
    });
    reviewSrsBlunderMock.mockResolvedValue({
      blunder_id: 42,
      pass_streak: 1,
      priority: 0,
      next_expected_review: "2026-02-08T00:00:00Z",
    });
    audioPlayMock.mockReset();
    audioPlayMock.mockResolvedValue(undefined);
    audioCtorSpy.mockReset();
    class MockAudio {
      constructor(src: string) {
        audioCtorSpy(src);
      }

      play() {
        return audioPlayMock();
      }
    }
    vi.stubGlobal("Audio", MockAudio);
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const startGameAsWhite = async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-blunder",
      engine_elo: 1500,
      player_color: "white",
    });

    const renderResult = render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    return renderResult;
  };

  it("calls recordBlunder when analysis detects a blunder after user move", async () => {
    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex !== 2) {
          return;
        }
        gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
          id: "test-blunder",
          move,
          bestMove: "c2c4",
          bestEval: 50,
          playedEval: -150,
          currentPositionEval: -150,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 200,
          classification: "blunder" as const,
          blunder: true,
          recordable: true,
        });
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "g1f3",
        "white",
        2,
        expect.any(Number),
      );
    });

    await waitFor(() => {
      expect(recordBlunderMock).toHaveBeenCalledWith(
        "session-blunder",
        expect.any(String),
        expect.any(String),
        "Nf3",
        "c4",
        50,
        -150,
        expect.any(String),
      );
    });
  });

  it("plays a random bundled blunder audio clip when player blunders", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex !== 2) {
          return;
        }
        gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
          id: "blunder-audio",
          move,
          bestMove: "c2c4",
          bestEval: 50,
          playedEval: -150,
          currentPositionEval: -150,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 200,
          classification: "blunder" as const,
          blunder: true,
          recordable: true,
        });
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "g1f3",
        "white",
        2,
        expect.any(Number),
      );
    });

    await waitFor(() => {
      expect(audioCtorSpy).toHaveBeenCalledWith("/audio/blunder1.m4a");
      expect(audioPlayMock).toHaveBeenCalled();
    });
  });

  it("does not call recordBlunder for non-blunder analysis", async () => {
    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        gameAnalysisStore.getState().setLastAnalysis({
          id: "test-ok",
          move,
          bestMove: move,
          bestEval: 50,
          playedEval: 40,
          currentPositionEval: 40,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 10,
          classification: "excellent" as const,
          blunder: false,
        recordable: false,
        });
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalled();
    });

    // Give effects time to run
    await new Promise((r) => setTimeout(r, 50));

    expect(recordBlunderMock).not.toHaveBeenCalled();
  });

  it("records only the first blunder per session (first-only rule)", async () => {
    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex !== 2) {
          return;
        }
        gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
          id: "blunder-1",
          move,
          bestMove: "c2c4",
          bestEval: 50,
          playedEval: -150,
          currentPositionEval: -150,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 200,
          classification: "blunder" as const,
          blunder: true,
          recordable: true,
        });
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "g1f3",
        "white",
        2,
        expect.any(Number),
      );
    });

    await waitFor(() => {
      expect(recordBlunderMock).toHaveBeenCalledTimes(1);
    });

    // Simulate a second blunder (different analysis object to trigger useEffect)
    act(() => {
      gameAnalysisStore.getState().setLastAnalysis({
        id: "blunder-2",
        move: "g1f3",
        bestMove: "c2c4",
        bestEval: 100,
        playedEval: -200,
        currentPositionEval: -200,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 2,
        delta: 300,
        classification: "blunder" as const,
        blunder: true,
        recordable: true,
      });
    });

    // Wait for any effects
    await new Promise((r) => setTimeout(r, 50));

    // Should still be exactly 1 call - second blunder NOT recorded
    expect(recordBlunderMock).toHaveBeenCalledTimes(1);
  });

  it("does not call recordBlunder when move UCI does not match analysis", async () => {
    // Analysis is for a different move than what was played
    mockAnalyzeMove.mockImplementation(
      (_fen: string, _move: string, _color: string, moveIndex: number) => {
        gameAnalysisStore.getState().setLastAnalysis({
          id: "test-mismatch",
          move: "g1f3", // Analysis is for Nf3, not e4
          bestMove: "d2d4",
          bestEval: 50,
          playedEval: -150,
          currentPositionEval: -150,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex,
          delta: 200,
          classification: "blunder" as const,
          blunder: true,
          recordable: true,
        });
      },
    );

    await startGameAsWhite();

    // User plays e2e4, but analysis will claim it's for g1f3
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalled();
    });

    await new Promise((r) => setTimeout(r, 50));

    expect(recordBlunderMock).not.toHaveBeenCalled();
  });

  it("does not call recordBlunder when no session is active", async () => {
    // Don't start a game - just render with no session
    render(<ChessGame />);

    // Set lastAnalysis after render so the store exists
    act(() => {
      gameAnalysisStore.getState().setLastAnalysis({
        id: "no-session",
        move: "e2e4",
        bestMove: "d2d4",
        bestEval: 50,
        playedEval: -150,
        currentPositionEval: -150,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: null,
        delta: 200,
        classification: "blunder" as const,
        blunder: true,
        recordable: false,
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });

    expect(recordBlunderMock).not.toHaveBeenCalled();
  });

  // HTTP retry/terminal classification for recordBlunder now lives on the
  // coordinator-owned DecisionOwner — see DecisionOwner.test.ts (network
  // TypeError → awaiting_http_retry, non-retryable 4xx → terminal_error). The
  // old React-ref "does not retry" contract no longer applies here.

  it("adds selected player move to ghost library from MoveList", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    fireEvent.click(screen.getByRole("button", { name: /e4/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /add selected move to ghost library/i }),
    );

    await waitFor(() => {
      expect(recordManualBlunderMock).toHaveBeenCalledWith(
        "session-blunder",
        expect.stringContaining("1. e4"),
        "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "e4",
        "e4",
        0,
        0,
      );
    });
  });

  it("handles duplicate add without rendering status line", async () => {
    recordManualBlunderMock.mockResolvedValueOnce({
      blunder_id: 2,
      position_id: 11,
      positions_created: 0,
      is_new: false,
    });
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    // Select player move (opponent d5 is now auto-selected as last move)
    fireEvent.click(screen.getByRole("button", { name: /e4/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /add selected move to ghost library/i }),
    );

    await waitFor(() => {
      expect(recordManualBlunderMock).toHaveBeenCalledTimes(1);
    });

    expect(screen.queryByText("Already in library.")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Added to ghost library."),
    ).not.toBeInTheDocument();
  });

  it("allows manual add after game has ended", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    await waitFor(() => {
      expect(screen.getByText("You resigned.")).toBeInTheDocument();
    });

    // Select player move (opponent d5 is auto-selected as last move)
    fireEvent.click(screen.getByRole("button", { name: /e4/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /add selected move to ghost library/i }),
    );

    await waitFor(() => {
      expect(recordManualBlunderMock).toHaveBeenCalledTimes(1);
    });
  });

  it("disables add button when selected move is not a player move", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    fireEvent.click(screen.getByRole("button", { name: /d5/i }));

    expect(
      screen.getByRole("button", { name: /add selected move to ghost library/i }),
    ).toBeDisabled();
  });

  it("shows the end-game fanfare at game end, clears it on start-overlay open, and does not replay on cancel (g-8079)", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    // Resign to reach a genuine end — the single choke point fires the fanfare.
    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));
    await waitFor(() => {
      expect(screen.getByText("You resigned.")).toBeInTheDocument();
    });

    // Fanfare shows centered over the board, naming the loss + termination type.
    const fanfare = document.querySelector(".end-game-fanfare");
    expect(fanfare).not.toBeNull();
    expect(fanfare).toHaveClass("end-game-fanfare--loss");
    expect(
      fanfare?.querySelector(".end-game-fanfare__headline")?.textContent,
    ).toBe("Defeat");
    expect(
      fanfare?.querySelector(".end-game-fanfare__reason")?.textContent,
    ).toBe("Resignation");

    // Opening the post-game start overlay ends the terminal display state
    // (showEndedScrim → false); the parent clear effect drops the nonce.
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    await waitFor(() => {
      expect(document.querySelector(".end-game-fanfare")).toBeNull();
    });

    // Regression: cancelling the overlay restores the ended state
    // (showEndedScrim false→true) but must NOT replay the stale fanfare.
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    await waitFor(() => {
      expect(screen.getByText("You resigned.")).toBeInTheDocument();
    });
    expect(document.querySelector(".end-game-fanfare")).toBeNull();
  });

  it("shows re-hook notification when opponent mode switches from engine to ghost", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "engine",
        move: { uci: "d7d5", san: "d5" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      })
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 42,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      });

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    expect(
      screen.queryByText("The haunting resumes"),
    ).not.toBeInTheDocument();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      const notice = document.querySelector(".board-notice--rehook");
      expect(notice?.textContent).toContain("The haunting resumes");
    });

    expect(
      screen.getByRole("button", { name: /toggle ghost info/i }),
    ).toBeInTheDocument();
  });

  it("records SRS pass for review target when eval delta is below 50cp", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 42,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-pass",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: 20,
            currentPositionEval: 20,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 20,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-pass";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "e7e5",
        "black",
        1,
        expect.any(Number),
      );
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(reviewSrsBlunderMock).toHaveBeenCalledWith(
        "session-blunder",
        42,
        true,
        "Nf3",
        20,
        expect.any(String),
      );
    });
    await waitFor(() => {
      expect(
        screen.getByText("Correct! You avoided your past mistake."),
      ).toBeInTheDocument();
    });
  });

  it("records SRS fail for review target when eval delta is 50cp or higher", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 99,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-fail",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: -10,
            currentPositionEval: -10,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 50,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-fail";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(reviewSrsBlunderMock).toHaveBeenCalledWith(
        "session-blunder",
        99,
        false,
        "Nf3",
        50,
        expect.any(String),
      );
    });
    expect(
      screen.queryByText("You avoided your past mistake."),
    ).not.toBeInTheDocument();
  });

  it("spotlights a repeat mistake, auto-reveals arrows, then closes leaving the inline fail detail", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 99,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-fail-spotlight",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: -10,
            currentPositionEval: -10,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 50,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-fail-spotlight";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    // Spotlight scrim + headline appear, board arrows are auto-revealed, and the
    // inline fail bubble + revealed detail are present.
    await waitFor(() => {
      expect(document.querySelector(".srs-fail-scrim")).toBeInTheDocument();
    });
    expect(
      document.querySelector(".srs-fail-content__headline")?.textContent,
    ).toBe("You made this blunder again!");
    const inlineBubble = document.querySelector(".move-bubble--srs-fail");
    expect(inlineBubble?.textContent).toContain("You made this blunder again!");
    expect(
      screen.getByTestId("chessboard").getAttribute("data-arrow-count"),
    ).toBe("2");

    // Clicking the dimmed scrim skips to the shrink phase; the spotlight then
    // unmounts while the inline fail detail + arrows persist.
    await act(async () => {
      fireEvent.click(document.querySelector(".srs-fail-scrim") as HTMLElement);
    });
    await waitFor(() => {
      expect(document.querySelector(".srs-fail-scrim")).not.toBeInTheDocument();
    });
    const persistedBubble = document.querySelector(".move-bubble--srs-fail");
    expect(persistedBubble?.textContent).toContain(
      "You made this blunder again!",
    );
    expect(
      screen.getByTestId("chessboard").getAttribute("data-arrow-count"),
    ).toBe("2");
  });

  it("shows SRS pass toast even if review submission fails", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 77,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-pass-api-error",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: 20,
            currentPositionEval: 20,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 20,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-pass-api-error";
        }
      },
    );

    reviewSrsBlunderMock.mockRejectedValueOnce(
      new Error("Failed to record SRS review"),
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(reviewSrsBlunderMock).toHaveBeenCalledWith(
        "session-blunder",
        77,
        true,
        "Nf3",
        20,
        expect.any(String),
      );
    });
    await waitFor(() => {
      expect(
        screen.getByText("Correct! You avoided your past mistake."),
      ).toBeInTheDocument();
    });
  });

  it("shows pass overlay on resolved review toast after analysis returns", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 42,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-pass-overlay",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: 20,
            currentPositionEval: 20,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 20,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-pass-overlay";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      const notice = document.querySelector(".board-notice--pass");
      expect(notice).toBeInTheDocument();
      expect(notice?.querySelector(".board-notice__result-icon")?.textContent).toBe("✓");
    });
  });

  it("shows fail overlay on resolved review toast after analysis returns", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 99,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-fail-overlay",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: -10,
            currentPositionEval: -10,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 50,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-fail-overlay";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      const notice = document.querySelector(".board-notice--fail");
      expect(notice).toBeInTheDocument();
      expect(notice?.querySelector(".board-notice__result-icon")?.textContent).toBe("✗");
    });
  });

  it("auto-dismisses the resolved review result after its short window", async () => {
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "ghost",
        move: { uci: "e7e5", san: "e5" },
        target_blunder_id: 42,
        target_fen: "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
        decision_source: "ghost_path",
      })
      .mockResolvedValue({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    mockAnalyzeMove.mockImplementation(
      (_fen: string, move: string, _color: string, moveIndex: number) => {
        if (moveIndex === 2) {
          gameAnalysisStore.getState().resolveAnalysis(moveIndex, {
            id: "review-pass-clear",
            move,
            bestMove: "g1f3",
            bestEval: 40,
            playedEval: 20,
            currentPositionEval: 20,
            playedEvalMate: null,
            currentPositionEvalMate: null,
            moveIndex: 2,
            delta: 20,
            classification: "good" as const,
            blunder: false,
            recordable: false,
          });
          return "review-pass-clear";
        }
      },
    );

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(document.querySelector(".board-notice--review-warning")).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });

    await waitFor(() => {
      expect(document.querySelector(".board-notice--pass")).toBeInTheDocument();
    });

    // The result box gets out of the way on its own short (2s) timer — no
    // further move is required.
    await waitFor(
      () => {
        expect(
          document.querySelector(".board-notice--pass"),
        ).not.toBeInTheDocument();
      },
      { timeout: 3000 },
    );
  });
});

describe("ChessGame move analysis", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
    reviewSrsBlunderMock.mockResolvedValue({
      blunder_id: 1,
      pass_streak: 1,
      priority: 0,
      next_expected_review: "2026-02-08T00:00:00Z",
    });
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const startGameAsWhite = async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-analysis",
      engine_elo: 1500,
      player_color: "white",
    });

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });
  };

  it("calls analyzeMove for both player and engine moves", async () => {
    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    // Player move analyzed with player color and index 0
    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.stringContaining("rnbqkbnr"),
        "e2e4",
        "white",
        0,
        expect.any(Number),
      );
    });

    // Engine responds with d7d5 — analyzed with opponent color and index 1
    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "d7d5",
        "black",
        1,
        expect.any(Number),
      );
    });
  });

  it("calls analyzeMove for ghost moves with opponent color", async () => {
    // Ghost returns a move instead of engine
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "ghost",
      move: { uci: "e7e5", san: "e5" },
      target_blunder_id: null,
      decision_source: "ghost_path",
    });

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    // Player move
    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "e2e4",
        "white",
        0,
        expect.any(Number),
      );
    });

    // Ghost move analyzed with opponent color
    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "e7e5",
        "black",
        1,
        expect.any(Number),
      );
    });
  });

  it("flushes coordinator uploads and calls endGame on resign", async () => {
    endGameMock.mockResolvedValue({
      session_id: "session-analysis",
      blunders_recorded: 0,
      blunders_reviewed: 0,
    });

    await startGameAsWhite();

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(mockAnalyzeMove).toHaveBeenCalledWith(
        expect.any(String),
        "d7d5",
        "black",
        1,
        expect.any(Number),
      );
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    // Resign now awaits a full move-history upload before endGame so the
    // opening-score delta sees the complete chain (g-xanz).
    await waitFor(() => {
      expect(uploadSessionMovesMock).toHaveBeenCalled();
    });

    await waitFor(() => {
      expect(endGameMock).toHaveBeenCalledWith(
        "session-analysis",
        "resign",
        expect.any(String),
        expect.any(Boolean),
        0,
      );
    });
  });
});

describe("ChessGame opening lineage", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    evaluatePositionMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;
    abandonDrillMock.mockReset();
    startDrillMock.mockReset();
    getOpeningRootsMock.mockReset();
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();

    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "e7e5", san: "e5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
  });

  it("renders the live opening lineage while a game is active", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-lineage",
      engine_elo: 1500,
      player_color: "white",
    });
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          score: 60,
          confidence: 0.5,
          coverage: 0.5,
          sample_size: 5,
          game_count: 2,
          path: [],
          moves: ["e4"],
        },
      ],
      start_ply: 1,
    });

    render(<ChessGame />);

    // No lineage before a game starts; the legacy "Opening:" line is gone.
    expect(
      screen.queryByRole("region", { name: "Openings played" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/^Opening:/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(
        screen.getByRole("region", { name: "Openings played" }),
      ).toBeInTheDocument();
    });
    const region = screen.getByRole("region", { name: "Openings played" });
    expect(region).toHaveTextContent("King's Pawn Game");

    // Resetting (game no longer active) hides the lineage.
    fireEvent.click(screen.getByRole("button", { name: /reset/i }));
    expect(
      screen.queryByRole("region", { name: "Openings played" }),
    ).not.toBeInTheDocument();
  });

  it("shows a bar in place of the cards on phones", async () => {
    setMatchMedia(GAME_MOBILE_QUERY, true);
    startGameMock.mockResolvedValueOnce({
      session_id: "session-phone-lineage",
      engine_elo: 1500,
      player_color: "white",
    });
    fetchSessionOpeningsMock.mockResolvedValue(lineageResponse("k1"));

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    const bar = await screen.findByRole("button", {
      name: /^Current opening: King's Pawn Game/,
    });
    expect(
      screen.queryByRole("region", { name: "Openings played" }),
    ).not.toBeInTheDocument();
    fireEvent.click(bar);
    expect(
      screen.getByRole("region", { name: "Openings played" }),
    ).toHaveTextContent("King's Pawn Game");
  });

  it("keeps the lineage visible after the game ends", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-postgame-lineage",
      engine_elo: 1500,
      player_color: "white",
    });
    endGameMock.mockResolvedValue({});
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          score: 60,
          confidence: 0.5,
          coverage: 0.5,
          sample_size: 5,
          game_count: 2,
          path: [],
          moves: ["e4"],
        },
      ],
      start_ply: 1,
    });

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(
        screen.getByRole("region", { name: "Openings played" }),
      ).toBeInTheDocument();
    });

    // Resign to end the game (gameResult set, isGameActive false) without reset.
    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /view analysis/i }),
      ).toBeInTheDocument();
    });

    // The lineage persists post-game (gated on gameResult, not just active).
    expect(
      screen.getByRole("region", { name: "Openings played" }),
    ).toBeInTheDocument();
  });

  // --- Best streak on the live cards (g-h4md8) ------------------------------

  describe("best streak", () => {
    const streak = (n: number) =>
      screen.findByRole("img", { name: `Best streak ${n}` });
    const records = (k1: number) => ({ player_color: "white", records: { k1 } });

    const expandCard = async () =>
      fireEvent.click(
        await screen.findByRole("button", { name: /^Select King's Pawn Game/ }),
      );

    const startGameWithExpandedCard = async () => {
      startGameMock.mockResolvedValueOnce({
        session_id: "session-streak",
        engine_elo: 1500,
        player_color: "white",
      });
      fetchSessionOpeningsMock.mockResolvedValue(lineageResponse("k1"));
      render(<ChessGame />);
      fireEvent.click(screen.getByRole("button", { name: /new game/i }));
      fireEvent.click(screen.getByRole("button", { name: /play white/i }));
      await expandCard();
    };

    const playE4 = async () => {
      await act(async () => {
        capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
      });
      await screen.findByRole("button", { name: /e5/i });
    };

    /** The card moved from the first record to the second, after the upload. */
    const expectRecordsReadAfterUpload = async () => {
      await waitFor(() =>
        expect(fetchOpeningStreakRecordsMock).toHaveBeenCalledTimes(2),
      );
      expect(uploadSessionMovesMock.mock.invocationCallOrder[0]).toBeLessThan(
        fetchOpeningStreakRecordsMock.mock.invocationCallOrder[1],
      );
      await expandCard();
      await streak(6);
    };

    const takeBack = async () => {
      endGameMock.mockResolvedValueOnce({
        session_id: "session-streak",
        result: "resign",
        ended_at: "2026-04-19T00:00:00Z",
      });
      fireEvent.click(screen.getByRole("button", { name: /revert last move/i }));
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /revert anyway/i }));
      });
    };

    beforeEach(() => {
      fetchOpeningStreakRecordsMock
        .mockResolvedValueOnce(records(4))
        .mockResolvedValueOnce(records(6));
    });

    it("reads the records again when the game ends, once the line is saved", async () => {
      endGameMock.mockResolvedValue({});
      await startGameWithExpandedCard();
      await streak(4);
      await playE4();
      expect(fetchOpeningStreakRecordsMock).toHaveBeenCalledTimes(1);
      uploadSessionMovesMock.mockClear();

      fireEvent.click(screen.getByRole("button", { name: /resign/i }));
      fireEvent.click(await screen.findByText("Resign"));

      await screen.findByRole("button", { name: /view analysis/i });
      await expectRecordsReadAfterUpload();
    });

    it("reads the records again after a takeback, but not when practice ends", async () => {
      await startGameWithExpandedCard();
      await streak(4);
      await playE4();
      uploadSessionMovesMock.mockClear();

      await takeBack();
      await expectRecordsReadAfterUpload();

      act(() => useGameStore.getState().setIsGameActive(false));
      expect(fetchOpeningStreakRecordsMock).toHaveBeenCalledTimes(2);
    });

    it("reads the records once when the next game is the other colour", async () => {
      endGameMock.mockResolvedValue({});
      await startGameWithExpandedCard();
      await streak(4);
      fireEvent.click(screen.getByRole("button", { name: /resign/i }));
      fireEvent.click(await screen.findByText("Resign"));
      await screen.findByRole("button", { name: /view analysis/i });
      fetchOpeningStreakRecordsMock.mockClear();

      let finishStart!: (response: unknown) => void;
      startGameMock.mockReturnValueOnce(
        new Promise((resolve) => {
          finishStart = resolve;
        }),
      );
      fireEvent.click(screen.getAllByRole("button", { name: /new game/i })[0]);
      fireEvent.click(screen.getByRole("button", { name: /play black/i }));
      await waitFor(() =>
        expect(useGameStore.getState().playerColor).toBe("black"),
      );
      expect(fetchOpeningStreakRecordsMock).not.toHaveBeenCalled();

      await act(async () =>
        finishStart({
          session_id: "session-next",
          engine_elo: 1500,
          player_color: "black",
        }),
      );
      expect(
        fetchOpeningStreakRecordsMock.mock.calls.map(([color]) => color),
      ).toEqual(["black"]);
    });

    it("shows no tile in a drill", async () => {
      fetchOpeningStreakRecordsMock.mockResolvedValue(records(4));
      await startGameWithExpandedCard();
      await streak(4);

      act(() => {
        useGameStore.setState({ drillOpeningKey: "k1", drillState: "active" });
      });

      expect(screen.queryByText("Best streak")).not.toBeInTheDocument();
    });
  });

  // --- Post-game lineage actions on /play (g-d65n, history parity) ----------

  const LINEAGE_FEN_E4 =
    "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1";
  const LINEAGE_FEN_E5 =
    "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2";

  /** A lineage card whose crossing move index is `moves.length - 1`. */
  function lineageCard(
    openingKey: string,
    openingName: string,
    moves: string[],
    depth = 0,
  ) {
    return {
      opening_key: openingKey,
      opening_name: openingName,
      opening_family: openingName,
      eco: "C20",
      depth,
      score: 60,
      confidence: 0.5,
      coverage: 0.5,
      sample_size: 5,
      game_count: 2,
      path: [],
      moves,
    };
  }

  function lineageResponse(openingKey: string) {
    return {
      player_color: "white",
      lineage: [lineageCard(openingKey, "King's Pawn Game", ["e4"])],
      start_ply: 1,
    };
  }

  it("renders a fresh live-boundary delta on the existing lineage card", async () => {
    const sessionId = "session-live-boundary-delta";
    const boundaryToken = "a".repeat(64);
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          ...lineageCard("k1", "King's Pawn Game", ["e4"]),
          score: 41,
        },
      ],
      start_ply: 1,
    });
    useGameStore.setState({
      sessionId,
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
      liveFen: LINEAGE_FEN_E4,
      viewIndex: null,
    });

    render(<ChessGame />);
    const region = await screen.findByRole("region", {
      name: "Openings played",
    });
    const callsBeforeBoundary = fetchSessionOpeningsMock.mock.calls.length;
    const item = {
      opening_key: "k1",
      opening_name: "King's Pawn Game",
      opening_family: "King's Pawn Game",
      eco: null,
      depth: 0,
      before: 41,
      after: 44,
      delta: 3,
      is_new: false,
    };

    act(() => {
      const state = useGameStore.getState();
      state.setBoundaryOpeningDeltaPending(sessionId, boundaryToken);
      state.applyPolledOpeningDelta(
        sessionId,
        [item],
        state.openingDeltaPollToken,
        "opening_boundary",
        boundaryToken,
      );
    });

    await within(region).findByRole("img", {
      name: "Score increased by 3, now 44",
    });
    await waitFor(() =>
      expect(fetchSessionOpeningsMock.mock.calls.length).toBeGreaterThan(
        callsBeforeBoundary,
      ),
    );
    const callsAfterFirstValue = fetchSessionOpeningsMock.mock.calls.length;

    act(() => {
      useGameStore.getState().setTerminalOpeningDelta(sessionId, [
        { ...item, after: 46, delta: 5 },
      ]);
    });
    await waitFor(() =>
      expect(within(region).getByText("46")).toBeInTheDocument(),
    );
    expect(fetchSessionOpeningsMock).toHaveBeenCalledTimes(callsAfterFirstValue);
  });

  it("hydrates a locally visible card after the current session upload commits", async () => {
    const openingKey = LINEAGE_FEN_E4.split(" ").slice(0, 4).join(" ");
    getOpeningRootsMock.mockResolvedValue({
      families: [
        {
          family_name: "King's Pawn",
          roots: [
            {
              opening_key: openingKey,
              opening_name: "King's Pawn Game",
              opening_family: "King's Pawn",
              eco: "C20",
              depth: 0,
            },
          ],
        },
      ],
    });
    resetOpeningRootsCacheForTests();
    fetchSessionOpeningsMock
      .mockResolvedValueOnce({
        player_color: "white",
        lineage: [],
        start_ply: 1,
        score_status: "ready",
      })
      .mockResolvedValueOnce({
        player_color: "white",
        lineage: [
          {
            ...lineageCard(openingKey, "King's Pawn Game", ["e4"]),
            score: 73,
          },
        ],
        start_ply: 1,
        score_status: "ready",
      });
    useGameStore.setState({
      sessionId: "session-upload-commit",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
      liveFen: LINEAGE_FEN_E4,
    });

    render(<ChessGame />);
    const region = await screen.findByRole("region", {
      name: "Openings played",
    });
    await waitFor(() =>
      expect(fetchSessionOpeningsMock).toHaveBeenCalledTimes(1),
    );
    expect(within(region).queryByText("73")).not.toBeInTheDocument();
    expect(within(region).getByText(/score loading/i)).toBeInTheDocument();
    expect(useGameStore.getState().moveHistory).toHaveLength(1);

    act(() => emitUploadCommit("session-upload-commit"));

    await waitFor(() =>
      expect(fetchSessionOpeningsMock).toHaveBeenCalledTimes(2),
    );
    expect(await within(region).findByText("73")).toBeInTheDocument();
    expect(within(region).queryByText(/score loading/i)).not.toBeInTheDocument();
    expect(useGameStore.getState().moveHistory).toHaveLength(1);

    // A notification that does not belong to the source's current session is
    // observable by the hook but leaves its snapshot (and fetch key) unchanged.
    act(() => emitUploadCommit("session-old"));
    expect(fetchSessionOpeningsMock).toHaveBeenCalledTimes(2);
  });

  it("during active play, selecting a card reviews the opening position but offers no Start Drill", async () => {
    fetchSessionOpeningsMock.mockResolvedValue(lineageResponse(LINEAGE_FEN_E4));
    useGameStore.setState({
      sessionId: "session-active-lineage",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [
        { san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" },
        { san: "e5", fen: LINEAGE_FEN_E5, uci: "e7e5" },
      ],
      liveFen: LINEAGE_FEN_E5,
    });
    render(<ChessGame />);

    // The board starts at the live position (after 1...e5).
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      LINEAGE_FEN_E5,
    );

    // The board sits on 1...e5, past this lineage's only crossing (1.e4), so no
    // card is expanded (g-m1xc) — the game has left the opening.
    const select = await screen.findByRole("button", {
      name: /Select King's Pawn Game/,
    });
    expect(
      screen.queryByRole("button", { name: /^Collapse .* details$/ }),
    ).not.toBeInTheDocument();
    // Start Drill is not offered during a regular rated live game.
    expect(
      screen.queryByRole("button", { name: /start drill/i }),
    ).not.toBeInTheDocument();

    // Board navigation is wired during play (history parity), so selecting the
    // card reviews the opening's past position.
    fireEvent.click(select);

    // Expanding a regular live-game card still does not expose the destructive
    // replacement action; the absence above was not merely compact-card UI.
    await screen.findByRole("button", {
      name: /Collapse King's Pawn Game details/,
    });
    expect(
      screen.queryByRole("button", { name: /start drill/i }),
    ).not.toBeInTheDocument();

    // Selecting reviews the opening's past position without disturbing the live
    // game (the store's live position is untouched — only viewIndex moves).
    await waitFor(() =>
      expect(screen.getByTestId("chessboard")).toHaveAttribute(
        "data-position",
        LINEAGE_FEN_E4,
      ),
    );
    expect(useGameStore.getState().liveFen).toBe(LINEAGE_FEN_E5);
  });

  it("replaces an active drill from a lineage card", async () => {
    const targetOpeningKey = LINEAGE_FEN_E4.split(" ").slice(0, 4).join(" ");
    getOpeningRootsMock.mockReset();
    getOpeningRootsMock.mockResolvedValue({
      families: [
        {
          family_name: "King's Pawn",
          roots: [
            {
              opening_key: targetOpeningKey,
              opening_name: "King's Pawn Game",
              opening_family: "King's Pawn",
              eco: "C20",
              depth: 0,
            },
          ],
        },
      ],
    });
    resetOpeningRootsCacheForTests();
    fetchSessionOpeningsMock.mockResolvedValue(
      lineageResponse(targetOpeningKey),
    );
    abandonDrillMock.mockReset();
    abandonDrillMock.mockResolvedValue({ drill_state: "abandoned" });
    startDrillMock.mockReset();
    startDrillMock.mockResolvedValue({
      session_id: "session-replacement-drill",
      opening_key: targetOpeningKey,
      opening_family: "King's Pawn", eco: "C20", depth: 0, route_mode: "prefer_line",
      drill_state: "active",
      opening_name: "King's Pawn Game",
      strictness_cp: 25,
    });
    useGameStore.setState({
      sessionId: "session-active-drill",
      isGameActive: true,
      isRated: false,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
      liveFen: LINEAGE_FEN_E4,
      drillOpeningKey: "old-target",
      drillOpeningName: "Old target",
      drillState: "active",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
    });

    useGameStore.getState().setTerminalOpeningDelta("session-active-drill", null);
    const oldOwner = useGameStore.getState().openingScoreDelta!;
    render(<ChessGame />);

    // The active drill sits on this card's crossing, so it is expanded and the
    // unrated-session replacement action is available.
    await screen.findByRole("button", {
      name: /Collapse King's Pawn Game details/,
    });
    fireEvent.click(
      await screen.findByRole("button", { name: /start drill/i }),
    );

    const close = await screen.findByRole("button", { name: /close/i });
    const overlay = close.closest<HTMLElement>(".chessboard-overlay");
    expect(overlay).not.toBeNull();
    await waitFor(() =>
      expect(within(overlay!).getByRole("combobox")).toHaveTextContent(
        "King's Pawn Game",
      ),
    );

    // Opening the panel is non-destructive. The old drill is abandoned only
    // after the player selects the required tier and submits the replacement.
    expect(abandonDrillMock).not.toHaveBeenCalled();
    fireEvent.click(
      within(overlay!).getByRole("button", { name: /^standard$/i }),
    );
    await act(async () => {
      fireEvent.click(
        within(overlay!).getByRole("button", { name: /^start drill$/i }),
      );
    });

    await waitFor(() =>
      expect(abandonDrillMock).toHaveBeenCalledWith(
        "session-active-drill",
        0,
        null,
      ),
    );
    expect(startDrillMock).toHaveBeenCalledWith(
      expect.objectContaining({
        opening_key: targetOpeningKey,
        player_color: "white",
        strictness: "standard",
        strictness_cp: 25,
      }),
    );
    expect(abandonDrillMock.mock.invocationCallOrder[0]).toBeLessThan(
      startDrillMock.mock.invocationCallOrder[0],
    );
    expect(useGameStore.getState()).toEqual(
      expect.objectContaining({
        sessionId: "session-replacement-drill",
        drillOpeningKey: targetOpeningKey,
        drillState: "active",
        isGameActive: true,
        isRated: false,
      }),
    );
    const currentItems = [{
      opening_key: targetOpeningKey, opening_name: "King's Pawn Game",
      opening_family: "King's Pawn", eco: "C20", depth: 0,
      before: 41, after: 44, delta: 3, is_new: false,
    }];
    await act(async () => {
      const state = useGameStore.getState();
      state.setTerminalOpeningDelta(state.sessionId!, null);
      state.applyPolledOpeningDelta(state.sessionId!, currentItems, state.openingDeltaPollToken);
    });
    const currentDelta = useGameStore.getState().openingScoreDelta;
    act(() => {
      const state = useGameStore.getState();
      state.applyPolledOpeningDelta(
        oldOwner.sessionId, [{ ...currentItems[0], after: 99, delta: 58 }],
        state.openingDeltaPollToken, oldOwner.source, oldOwner.reconciliationToken,
      );
    });
    expect(useGameStore.getState().openingScoreDelta).toBe(currentDelta);
    expect(screen.queryByRole("button", { name: "Dismiss last drill score change" })).not.toBeInTheDocument();
    expect(screen.queryByText("Last drill")).not.toBeInTheDocument();
  });

  it("replaces a retained same-mount ad-hoc selection from the cached registry", async () => {
    const targetOpeningKey = LINEAGE_FEN_E4.split(" ").slice(0, 4).join(" ");
    const rootsResponse = {
      families: [
        {
          family_name: "King's Pawn",
          roots: [
            {
              opening_key: targetOpeningKey,
              opening_name: "King's Pawn Game",
              opening_family: "King's Pawn",
              eco: "C20",
              depth: 0,
            },
          ],
        },
      ],
    };
    getOpeningRootsMock.mockReset();
    getOpeningRootsMock.mockResolvedValue(rootsResponse);
    resetOpeningRootsCacheForTests();
    fetchSessionOpeningsMock.mockResolvedValue(
      lineageResponse(targetOpeningKey),
    );
    mockLocation = {
      state: {
        drillSetup: {
          targetFen: fenAfter(["d2d4", "d7d5"]),
          line: ["d2d4", "d7d5"],
          displayName: "Stale custom line",
          eco: null,
          playerColor: "white",
        },
      },
      pathname: "/play",
    };
    startDrillMock
      .mockResolvedValueOnce({
        session_id: "session-mounted-drill",
        opening_key: fenAfter(["d2d4", "d7d5"]),
        opening_family: "Custom line", eco: null, depth: 2, route_mode: "prefer_line",
        drill_state: "active",
        opening_name: "Stale custom line",
        strictness_cp: 25,
      })
      .mockResolvedValueOnce({
        session_id: "session-lineage-replacement",
        opening_key: targetOpeningKey,
        opening_family: "King's Pawn", eco: "C20", depth: 0, route_mode: "prefer_line",
        drill_state: "active",
        opening_name: "King's Pawn Game",
        strictness_cp: 25,
      });
    abandonDrillMock.mockResolvedValue({ drill_state: "abandoned" });

    render(<ChessGame />);

    // Start an ad-hoc drill so this mounted ChessGame genuinely retains both
    // its synthetic opening selection and line after the overlay unmounts.
    await waitFor(() =>
      expect(screen.getByRole("combobox")).toHaveTextContent(
        "Stale custom line",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: /^standard$/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^start drill$/i }));
    });
    await waitFor(() =>
      expect(useGameStore.getState().sessionId).toBe("session-mounted-drill"),
    );
    expect(startDrillMock).toHaveBeenCalledTimes(1);
    expect(startDrillMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        opening_key: fenAfter(["d2d4", "d7d5"]),
        line: ["d2d4", "d7d5"],
      }),
    );

    // Give that same live drill a lineage crossing, still without remounting.
    act(() => {
      useGameStore.setState({
        moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
        liveFen: LINEAGE_FEN_E4,
      });
    });
    await screen.findByRole("button", {
      name: /Collapse King's Pawn Game details/,
    });
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(1);

    fireEvent.click(
      await screen.findByRole("button", { name: /start drill/i }),
    );

    const close = await screen.findByRole("button", { name: /close/i });
    const overlay = close.closest<HTMLElement>(".chessboard-overlay");
    expect(overlay).not.toBeNull();
    const setup = within(overlay!);
    const start = setup.getByRole("button", { name: /^start drill$/i });
    expect(start).toBeDisabled();

    await waitFor(() =>
      expect(setup.getByRole("combobox")).toHaveTextContent(
        "King's Pawn Game",
      ),
    );
    fireEvent.click(setup.getByRole("button", { name: /^standard$/i }));
    expect(start).toBeEnabled();
    await act(async () => {
      fireEvent.click(start);
    });

    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(2));
    expect(abandonDrillMock).toHaveBeenCalledWith(
      "session-mounted-drill",
      0,
      null,
    );
    expect(startDrillMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        opening_key: targetOpeningKey,
        line: ["e2e4"],
        route_mode: "prefer_line",
      }),
    );
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(1);
  });

  it.each([false, true])("preserves lineage side, then restores sticky color on reopening (overlay already open: %s)", async (overlayAlreadyOpen) => {
    const openingKey = LINEAGE_FEN_E4.split(" ").slice(0, 4).join(" ");
    getOpeningRootsMock.mockResolvedValue({
      families: [
        {
          family_name: "King's Pawn",
          roots: [
            {
              opening_key: openingKey,
              opening_name: "King's Pawn Game",
              opening_family: "King's Pawn",
              eco: "C20",
              depth: 0,
            },
          ],
        },
      ],
    });
    fetchSessionOpeningsMock.mockResolvedValue(lineageResponse(openingKey));
    render(<ChessGame />);

    // Warm the component's family view, not only the module cache. Reopening a
    // lineage drill after this point takes the synchronous cached-family path.
    fireEvent.click(screen.getByRole("button", { name: /^drill$/i }));
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent("Select opening");
    });
    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));

    act(() => {
      useGameStore.setState({
        sessionId: "session-postgame-drill",
        isGameActive: false,
        playerColor: "black",
        boardOrientation: "black",
        moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
        gameResult: { type: "resign", message: "Resigned." },
        liveFen: LINEAGE_FEN_E4,
      });
    });

    // The board sits on the crossing move, so the card is already expanded
    // (g-m1xc) and offers Start Drill (onStartDrill wired once gameResult !== null).
    await screen.findByRole("button", {
      name: /Collapse King's Pawn Game details/,
    });
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(1);

    localStorage.setItem("ghostreplay_drill_prefs", JSON.stringify({ playerColor: "white" }));
    if (overlayAlreadyOpen) {
      fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    }
    const drill = within(screen.getByRole("region", { name: /openings played/i }))
      .getByRole("button", { name: /start drill/i });
    fireEvent.click(drill);
    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveTextContent(
        "King's Pawn Game",
      );
    });
    expect(screen.getByRole("button", { name: /^black$/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: /^white$/i })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(getOpeningRootsMock).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    });
    expect(screen.getByRole("button", { name: /^white$/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("combobox")).toHaveTextContent("King's Pawn Game");
  });

  it("post-game lineage select jumps the board to the opening's position", async () => {
    // opening_key matches the first move's FEN, so selecting jumps to move 0.
    fetchSessionOpeningsMock.mockResolvedValue(lineageResponse(LINEAGE_FEN_E4));
    useGameStore.setState({
      sessionId: "session-postgame-nav",
      isGameActive: false,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [
        { san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" },
        { san: "e5", fen: LINEAGE_FEN_E5, uci: "e7e5" },
      ],
      gameResult: { type: "resign", message: "Resigned." },
      liveFen: LINEAGE_FEN_E5,
    });
    render(<ChessGame />);

    // The board starts at the live/final position (after 1...e5).
    const board = screen.getByTestId("chessboard");
    expect(board).toHaveAttribute("data-position", LINEAGE_FEN_E5);

    // The final position is past the crossing, so the card is compact (g-m1xc).
    fireEvent.click(
      await screen.findByRole("button", {
        name: /Select King's Pawn Game/,
      }),
    );

    // Selecting the card jumps the board back to the King's Pawn position (move 0).
    await waitFor(() =>
      expect(screen.getByTestId("chessboard")).toHaveAttribute(
        "data-position",
        LINEAGE_FEN_E4,
      ),
    );
  });

  it("keeps the expanded card in sync with the displayed move (g-m1xc)", async () => {
    // Two crossings: King's Pawn at move 0, Petrov at move 3.
    const FEN_NF3 =
      "rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2";
    const FEN_NF6 =
      "rnbqkb1r/pppp1ppp/5n2/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3";
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        lineageCard("k1", "King's Pawn Game", ["e4"]),
        lineageCard("k2", "Petrov's Defense", ["e4", "e5", "Nf3", "Nf6"], 1),
      ],
      start_ply: 1,
    });
    useGameStore.setState({
      sessionId: "session-lineage-sync",
      isGameActive: false,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [
        { san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" },
        { san: "e5", fen: LINEAGE_FEN_E5, uci: "e7e5" },
        { san: "Nf3", fen: FEN_NF3, uci: "g1f3" },
        { san: "Nf6", fen: FEN_NF6, uci: "g8f6" },
      ],
      gameResult: { type: "resign", message: "Resigned." },
      liveFen: FEN_NF6,
    });
    render(<ChessGame />);

    // Latest move (index 3) → the deepest crossing reached is expanded.
    await screen.findByRole("button", {
      name: /Collapse Petrov's Defense details/,
    });
    expect(
      screen.getByRole("button", { name: /Select King's Pawn Game/ }),
    ).toBeInTheDocument();

    // Rewinding to a move before the Petrov crossing falls back to the opening
    // that was most recently crossed at that point.
    act(() => {
      useGameStore.getState().setViewIndex(1);
    });
    expect(
      screen.getByRole("button", { name: /Collapse King's Pawn Game details/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Select Petrov's Defense/ }),
    ).toBeInTheDocument();

    // Before the first crossing (the starting position) nothing is expanded.
    act(() => {
      useGameStore.getState().setViewIndex(-1);
    });
    expect(
      screen.queryByRole("button", { name: /^Collapse .* details$/ }),
    ).not.toBeInTheDocument();

    // Returning to the live/latest position restores the deepest opening.
    act(() => {
      useGameStore.getState().setViewIndex(null);
    });
    expect(
      screen.getByRole("button", { name: /Collapse Petrov's Defense details/ }),
    ).toBeInTheDocument();
  });

  it("refetches the lineage at terminal and reveals its in-card score change after resign (g-ptea)", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-postgame-delta",
      engine_elo: 1500,
      player_color: "white",
    });
    // The opening-score delta lands at the terminal endGame call (g-xanz)...
    endGameMock.mockResolvedValue({
      opening_score_changes: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          before: 41,
          after: 44,
          delta: 3,
          is_new: false,
        },
      ],
    });
    // ...but the lineage is EMPTY during play (a resign adds no move and polling
    // is already off), so the card the badge attaches to only exists after the
    // forced terminal refetch — exactly the "deltas arrive before lineage" gap.
    // Global beforeEach defaults fetchSessionOpenings to an empty lineage.

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(fetchSessionOpeningsMock).toHaveBeenCalled();
    });
    // Empty lineage during play -> no region, no badge yet.
    expect(
      screen.queryByRole("region", { name: "Openings played" }),
    ).not.toBeInTheDocument();

    const callsBeforeResign = fetchSessionOpeningsMock.mock.calls.length;
    // The terminal refetch returns the played opening so the badge has a card.
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          score: 44,
          confidence: 0.5,
          coverage: 0.5,
          sample_size: 5,
          game_count: 2,
          path: [],
          moves: ["e4"],
        },
      ],
      start_ply: 1,
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    // The terminal openingScoreChanges bumps refetchKey -> one more fetch, which
    // loads the card; the in-card score outcome then renders with the lineage.
    const region = await screen.findByRole("region", {
      name: "Openings played",
    });
    expect(fetchSessionOpeningsMock.mock.calls.length).toBeGreaterThan(
      callsBeforeResign,
    );
    await within(region).findByRole("img", {
      name: "Score increased by 3, now 44",
    });
  });

  // g-frlfp: the post-game banner gathers the end-of-game numbers in one place.
  it("shows the ended session's accuracy in the banner, requested once", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-accuracy",
      engine_elo: 1500,
      player_color: "white",
    });
    endGameMock.mockResolvedValue({});
    fetchAnalysisMock.mockResolvedValue(makeAnalysisPayload(87, true));

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(fetchSessionOpeningsMock).toHaveBeenCalled();
    });
    // Nothing is requested while the game is live.
    expect(fetchAnalysisMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    const banner = await screen.findByRole("region", {
      name: "Post-game options",
    });
    await within(banner).findByText("87%");
    // A complete payload ends the poll, so the count must not climb; a second
    // call here would mean the effect re-armed for the same ended session.
    expect(fetchAnalysisMock).toHaveBeenCalledTimes(1);
    expect(fetchAnalysisMock).toHaveBeenCalledWith("session-accuracy");
  });

  it("does not carry one game's accuracy into the next session", async () => {
    startGameMock
      .mockResolvedValueOnce({
        session_id: "session-accuracy-1",
        engine_elo: 1500,
        player_color: "white",
      })
      .mockResolvedValueOnce({
        session_id: "session-accuracy-2",
        engine_elo: 1500,
        player_color: "white",
      });
    endGameMock.mockResolvedValue({});
    fetchAnalysisMock.mockResolvedValue(makeAnalysisPayload(87, true));

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));
    await waitFor(() => {
      expect(fetchSessionOpeningsMock).toHaveBeenCalled();
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    const banner = await screen.findByRole("region", {
      name: "Post-game options",
    });
    await within(banner).findByText("87%");

    // The next game's analysis never answers, so a leaked value would be the
    // only way 87% could still be on screen.
    fetchAnalysisMock.mockReturnValue(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(screen.queryByText("87%")).not.toBeInTheDocument();
    });
  });

  it("lists only the changed openings in the banner, without touching the lineage badges", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-banner-openings",
      engine_elo: 1500,
      player_color: "white",
    });
    endGameMock.mockResolvedValue({
      opening_score_changes: [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          before: 41,
          after: 44,
          delta: 3,
          is_new: false,
        },
        // Played but unmoved: a lineage badge still describes it, the banner
        // deliberately does not.
        {
          opening_key: "k2",
          opening_name: "Flat Defence",
          opening_family: "King's Pawn",
          eco: "C21",
          depth: 1,
          before: 30,
          after: 30,
          delta: 0,
          is_new: false,
        },
      ],
    });

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));
    await waitFor(() => {
      expect(fetchSessionOpeningsMock).toHaveBeenCalled();
    });

    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    const banner = await screen.findByRole("region", {
      name: "Post-game options",
    });
    await within(banner).findByText("King's Pawn Game:");
    expect(within(banner).getByText("+3")).toBeInTheDocument();
    expect(within(banner).getByText("-> 44")).toBeInTheDocument();
    expect(
      within(banner).queryByText("Flat Defence:"),
    ).not.toBeInTheDocument();
  });

  it("updates a same-session card to the reconciled after-score when no baseline exists", async () => {
    const sessionId = "session-reconciled-no-baseline";
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    resetOpeningRootsCacheForTests();
    // Keep every lineage response deliberately stale. The final score must come
    // from the reconciled store envelope, not a navigation or lineage refetch.
    fetchSessionOpeningsMock.mockResolvedValue({
      player_color: "white",
      lineage: [
        {
          ...lineageCard("k1", "King's Pawn Game", ["e4"]),
          score: 60,
        },
      ],
      start_ply: 1,
    });
    useGameStore.setState({
      sessionId,
      isGameActive: false,
      playerColor: "white",
      boardOrientation: "white",
      moveHistory: [{ san: "e4", fen: LINEAGE_FEN_E4, uci: "e2e4" }],
      gameResult: { type: "resign", message: "Resigned." },
      liveFen: LINEAGE_FEN_E4,
      viewIndex: null,
    });

    render(<ChessGame />);
    const region = await screen.findByRole("region", {
      name: "Openings played",
    });
    expect(within(region).getByText("60")).toBeInTheDocument();
    const callsBeforeTerminal = fetchSessionOpeningsMock.mock.calls.length;

    act(() => {
      useGameStore.getState().setTerminalOpeningDelta(sessionId, [
        {
          opening_key: "k1",
          opening_name: "King's Pawn Game",
          opening_family: "King's Pawn",
          eco: "C20",
          depth: 0,
          before: null,
          after: 61,
          delta: null,
          is_new: false,
        },
      ]);
    });

    // The first non-null terminal envelope changes the Boolean refetch key once.
    await waitFor(() =>
      expect(fetchSessionOpeningsMock.mock.calls.length).toBeGreaterThan(
        callsBeforeTerminal,
      ),
    );
    expect(within(region).getByText("61")).toBeInTheDocument();
    expect(
      within(region).queryByRole("img", { name: /^Score (increased|decreased)/ }),
    ).not.toBeInTheDocument();

    const callsAfterTerminalRefetch = fetchSessionOpeningsMock.mock.calls.length;
    const stateBeforeReconcile = useGameStore.getState();
    const moveHistoryBeforeReconcile = stateBeforeReconcile.moveHistory;

    act(() => {
      useGameStore.getState().applyPolledOpeningDelta(
        sessionId,
        [
          {
            opening_key: "k1",
            opening_name: "King's Pawn Game",
            opening_family: "King's Pawn",
            eco: "C20",
            depth: 0,
            before: null,
            after: 72,
            delta: null,
            is_new: false,
          },
        ],
        stateBeforeReconcile.openingDeltaPollToken,
      );
    });

    await waitFor(() =>
      expect(within(region).getByText("72")).toBeInTheDocument(),
    );
    expect(within(region).queryByText("60")).not.toBeInTheDocument();
    expect(within(region).queryByText("61")).not.toBeInTheDocument();
    expect(
      within(region).queryByRole("img", { name: /^Score (increased|decreased)/ }),
    ).not.toBeInTheDocument();
    expect(fetchSessionOpeningsMock).toHaveBeenCalledTimes(
      callsAfterTerminalRefetch,
    );

    const stateAfterReconcile = useGameStore.getState();
    expect(stateAfterReconcile.sessionId).toBe(sessionId);
    expect(stateAfterReconcile.viewIndex).toBe(stateBeforeReconcile.viewIndex);
    expect(stateAfterReconcile.liveFen).toBe(stateBeforeReconcile.liveFen);
    expect(stateAfterReconcile.moveHistory).toBe(moveHistoryBeforeReconcile);
  });

  it("renders no lineage when the session has no openings yet", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-empty-lineage",
      engine_elo: 1500,
      player_color: "white",
    });
    // Global beforeEach already defaults fetchSessionOpenings to an empty lineage.

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(fetchSessionOpeningsMock).toHaveBeenCalled();
    });
    expect(
      screen.queryByRole("region", { name: "Openings played" }),
    ).not.toBeInTheDocument();
  });
});

describe("ChessGame remount persistence", () => {
  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    endGameMock.mockResolvedValue({});
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("preserves analysis data across unmount/remount, flushes coordinator on resign, and never shows the start popup at game end or on an ended-session remount (g-yuvr)", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-remount",
      engine_elo: 1500,
      player_color: "white",
    });
    endGameMock.mockResolvedValue({});

    const { unmount } = render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    // Populate analysis for both moves
    act(() => {
      gameAnalysisStore.getState().resolveAnalysis(0, {
        id: "analysis-0",
        move: "e2e4",
        bestMove: "e2e4",
        bestEval: 30,
        playedEval: 30,
        currentPositionEval: 30,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 0,
        classification: "best" as const,
        blunder: false,
        recordable: false,
      });
      gameAnalysisStore.getState().resolveAnalysis(1, {
        id: "analysis-1",
        move: "d7d5",
        bestMove: "d7d5",
        bestEval: 20,
        playedEval: 20,
        currentPositionEval: 20,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 1,
        delta: 0,
        classification: "best" as const,
        blunder: false,
        recordable: false,
      });
    });

    // Verify analysis data is present before unmount
    expect(gameAnalysisStore.getState().analysisMap.size).toBe(2);

    // Unmount (simulates navigating away from /game)
    unmount();

    // Analysis data survives in the singleton store
    expect(gameAnalysisStore.getState().analysisMap.size).toBe(2);

    // Remount (simulates navigating back to /game)
    const { unmount: unmountEnded } = render(<ChessGame />);

    // Move list should still show both moves (game store persists moveHistory)
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /e4/i })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    // Resign — coordinator should durably upload the full move history first
    fireEvent.click(screen.getByRole("button", { name: /resign/i }));
    await waitFor(() => {
      expect(screen.getByText("Are you sure?")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resign"));

    await waitFor(() => {
      expect(uploadSessionMovesMock).toHaveBeenCalled();
    });

    await waitFor(() => {
      expect(endGameMock).toHaveBeenCalledWith(
        "session-remount",
        "resign",
        expect.any(String),
        expect.any(Boolean),
        0,
      );
    });

    // (a) No new-game popup at game end. endGameMock is awaited before
    // finishLocalGame flips isGameActive→false and renders the terminal UI, so
    // waiting on endGameMock alone can pass before the overlay would ever render.
    // Gate on the post-game banner (finishLocalGame renders role="region"
    // "Post-game options") so the assertion runs after the terminal UI is live;
    // on the bug the banner and the erroneous StartPanel coexist and this fails.
    await screen.findByRole("region", { name: "Post-game options" });
    // StartPanel is identified by its "Play White" control.
    expect(
      screen.queryByRole("button", { name: /play white/i }),
    ).not.toBeInTheDocument();

    // (b) No popup on an ended-session remount — covers the initializer's
    // "already-ended session" branch (sessionId non-null, isGameActive=false,
    // gameResult set). Without the fix, showStartOverlay re-seeds true and the
    // StartPanel renders; with the fix it seeds false (sessionId non-null).
    unmountEnded();
    render(<ChessGame />);
    // moveHistory persists across remount, so the move list settles the render.
    await screen.findByRole("button", { name: /e4/i });
    expect(
      screen.queryByRole("button", { name: /play white/i }),
    ).not.toBeInTheDocument();
  });

  it("does not overwrite engine ELO on remount when a game is active", async () => {
    startGameMock.mockResolvedValueOnce({
      session_id: "session-elo",
      engine_elo: 1500,
      player_color: "white",
    });

    const { unmount } = render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    const eloAfterStart = useGameStore.getState().engineElo;

    // Unmount + remount while game is active
    unmount();

    // fetchCurrentRating returns a different rating on remount
    fetchCurrentRatingMock.mockResolvedValue({
      current_rating: 1800,
      is_provisional: false,
      games_played: 50,
    });

    render(<ChessGame />);

    // Wait for the fetchCurrentRating effect to complete
    await waitFor(() => {
      expect(fetchCurrentRatingMock).toHaveBeenCalledTimes(2);
    });

    // Engine ELO should NOT have been resampled
    expect(useGameStore.getState().engineElo).toBe(eloAfterStart);
    // But player rating should still be updated
    expect(useGameStore.getState().playerRating).toBe(1800);
  });

  it("shows the stakes of the next game when the last provisional game is over", async () => {
    // After exactly 20 rated games the latest one was provisional, the next is not.
    vi.spyOn(Math, "random").mockReturnValue(0);
    const elo = { rating: MAIA_ELO_BINS[0], is_provisional: true };
    fetchCurrentRatingMock.mockResolvedValue({
      current_rating: elo.rating,
      is_provisional: true,
      games_played: 20,
      scores: {
        elo: { ...elo, next_is_provisional: false },
        chesscom: null,
        lichess: null,
      },
    });

    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));

    expect(await screen.findByText("Win +10")).toBeInTheDocument();
    expect(screen.getByText("Loss -10")).toBeInTheDocument();
  });
});

describe("ChessGame blunder board rewind", () => {
  const reachDelayedPlayerBlunder = async () => {
    const line = new Chess();
    line.move("e4");
    line.move("d5");
    const sourceFenBeforeBlunder = line.fen();
    line.move("Nf3");
    const fenAfterBlunder = line.fen();
    line.move("Nc6");
    const liveFenAfterReply = line.fen();

    startGameMock.mockResolvedValueOnce({
      session_id: "session-rewind",
      engine_elo: 1500,
      player_color: "white",
    });
    getNextOpponentMoveMock.mockReset();
    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "engine",
        move: { uci: "d7d5", san: "d5" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      })
      .mockResolvedValueOnce({
        mode: "engine",
        move: { uci: "b8c6", san: "Nc6" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /nc6/i })).toBeInTheDocument();
    });

    return {
      sourceFenBeforeBlunder,
      fenAfterBlunder,
      liveFenAfterReply,
    };
  };

  const resolveMoveAsBlunder = async ({
    move = "g1f3",
    bestMove = "d2d4",
    moveIndex = 2,
  }: {
    move?: string;
    bestMove?: string;
    moveIndex?: number;
  } = {}) => {
    const result = {
      id: `analysis-${moveIndex}-${move}`,
      move,
      bestMove,
      bestEval: 50,
      playedEval: -150,
      currentPositionEval: -150,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex,
      delta: 200,
      classification: "blunder" as const,
      blunder: true,
      recordable: true,
    };
    // Drive the blunder alert through the outcome channel and flush the
    // consumer's coalescing microtask so the board-wash fires before assertions.
    // Dedup so the deferred bridge does not re-fire index 2.
    await act(async () => {
      gameAnalysisStore.getState().resolveAnalysis(moveIndex, result);
      bridgeEmittedIndices.add(moveIndex);
      capturedOutcomeListener?.({
        seq: 0, generation: 0, sessionId: null,
        moveIndex, requestId: result.id, status: "resolved", result,
      });
      await Promise.resolve();
    });
  };

  const foolsMateFens = () => {
    const line = new Chess();
    line.move("f3");
    line.move("e5");
    const sourceFenBeforeBlunder = line.fen();
    line.move("g4");
    const fenAfterBlunder = line.fen();
    line.move("Qh4#");
    const checkmateFen = line.fen();

    return {
      sourceFenBeforeBlunder,
      fenAfterBlunder,
      checkmateFen,
    };
  };

  const startFoolsMate = async ({
    deferMate,
    targetReview = false,
  }: {
    deferMate: boolean;
    targetReview?: boolean;
  }) => {
    const fens = foolsMateFens();

    startGameMock.mockResolvedValueOnce({
      session_id: "session-checkmate-rewind",
      engine_elo: 1500,
      player_color: "white",
    });
    getNextOpponentMoveMock.mockReset();

    let resolveMateReply: (() => void) | null = null;
    getNextOpponentMoveMock.mockResolvedValueOnce(
      targetReview
        ? {
            mode: "ghost",
            move: { uci: "e7e5", san: "e5" },
            target_blunder_id: 99,
            target_fen: fens.sourceFenBeforeBlunder,
            decision_source: "ghost_path",
          }
        : {
            mode: "engine",
            move: { uci: "e7e5", san: "e5" },
            target_blunder_id: null,
            decision_source: "backend_engine",
          },
    );
    if (deferMate) {
      getNextOpponentMoveMock.mockReturnValueOnce(
        new Promise((resolve) => {
          resolveMateReply = () =>
            resolve({
              mode: "engine",
              move: { uci: "d8h4", san: "Qh4#" },
              target_blunder_id: null,
              decision_source: "backend_engine",
            });
        }),
      );
    } else {
      getNextOpponentMoveMock.mockResolvedValueOnce({
        mode: "engine",
        move: { uci: "d8h4", san: "Qh4#" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      });
    }

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "f2", targetSquare: "f3" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /e5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g2", targetSquare: "g4" });
    });
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    });

    return {
      ...fens,
      resolveMateReply: () => {
        if (!resolveMateReply) {
          throw new Error("Mate reply was not deferred");
        }
        resolveMateReply();
      },
    };
  };

  const resolveMoveTwoAsSrsFail = async () => {
    const result = {
      id: "analysis-2-g2g4",
      move: "g2g4",
      bestMove: "e2e4",
      bestEval: 40,
      playedEval: -10,
      currentPositionEval: -10,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 2,
      delta: 50,
      classification: "good" as const,
      blunder: false,
      recordable: false,
    };
    await act(async () => {
      gameAnalysisStore.getState().resolveAnalysis(2, result);
      bridgeEmittedIndices.add(2);
      capturedOutcomeListener?.({
        seq: 0,
        generation: 0,
        sessionId: null,
        moveIndex: 2,
        requestId: result.id,
        status: "resolved",
        result,
      });
      await Promise.resolve();
    });
  };

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    startGameMock.mockReset();
    endGameMock.mockReset();
    uploadSessionMovesMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    recordBlunderMock.mockReset();
    recordManualBlunderMock.mockReset();
    reviewSrsBlunderMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;
    capturedSquareClick = null;

    endGameMock.mockResolvedValue({});
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
    reviewSrsBlunderMock.mockResolvedValue({
      blunder_id: 99,
      pass_streak: 0,
      priority: 1,
      next_expected_review: "2026-08-22T00:00:00Z",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("rewinds one ply at a time and stays on the pre-blunder position", async () => {
    const { sourceFenBeforeBlunder, fenAfterBlunder, liveFenAfterReply } =
      await reachDelayedPlayerBlunder();

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    expect(useGameStore.getState().viewIndex).toBe(3);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      liveFenAfterReply,
    );

    act(() => {
      vi.advanceTimersByTime(124);
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      liveFenAfterReply,
    );

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(useGameStore.getState().viewIndex).toBe(2);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      fenAfterBlunder,
    );

    act(() => {
      vi.advanceTimersByTime(239);
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      fenAfterBlunder,
    );

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );

    act(() => {
      vi.advanceTimersByTime(10000);
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
  });

  it("uses stored source fen when analysis resolves after later moves are already on the live board", async () => {
    const { sourceFenBeforeBlunder, liveFenAfterReply } =
      await reachDelayedPlayerBlunder();

    expect(liveFenAfterReply).not.toBe(sourceFenBeforeBlunder);

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    act(() => {
      vi.advanceTimersByTime(365);
    });

    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
  });

  it("shakes but blocks the move on a board click during the blunder rewind override (g-1y68 A3)", async () => {
    const { sourceFenBeforeBlunder } = await reachDelayedPlayerBlunder();

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    act(() => {
      vi.advanceTimersByTime(365);
    });

    const moveCountBeforeClick = useGameStore.getState().moveHistory.length;
    act(() => {
      capturedSquareClick?.({ square: "e2" });
      capturedSquareClick?.({ square: "e4" });
    });

    // No move applied and no opponent request, but the blunder rewind IS the core
    // "why can't I move?" moment — so the board now shakes toward the pill.
    expect(useGameStore.getState().moveHistory).toHaveLength(moveCountBeforeClick);
    expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
    expect(
      document.querySelector(".chessboard-square-measure--nudge"),
    ).not.toBeNull();
    // Dragging is enabled during review only so a drag attempt can be caught and
    // rejected (handleDropPiece), not so a move can land.
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-allow-dragging",
      "true",
    );
  });

  it("clears pending rewind timers during reset so stale fen does not reapply afterward", async () => {
    await reachDelayedPlayerBlunder();

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    fireEvent.click(screen.getByRole("button", { name: /reset game/i }));
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      STARTING_FEN,
    );

    act(() => {
      vi.advanceTimersByTime(5000);
    });

    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      STARTING_FEN,
    );
  });

  it("shows blunder arrows on historical navigation without rewinding the selected move", async () => {
    const { sourceFenBeforeBlunder, fenAfterBlunder, liveFenAfterReply } =
      await reachDelayedPlayerBlunder();

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    act(() => {
      vi.advanceTimersByTime(365);
    });
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );

    fireEvent.click(screen.getByRole("button", { name: /nc6/i }));
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      liveFenAfterReply,
    );

    const blunderMoveButton = screen.getByRole("button", { name: /nf3/i });
    fireEvent.click(blunderMoveButton);

    expect(useGameStore.getState().viewIndex).toBe(2);
    expect(blunderMoveButton.className).toContain("selected");
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      fenAfterBlunder,
    );

    act(() => {
      vi.advanceTimersByTime(500);
    });

    expect(useGameStore.getState().viewIndex).toBe(2);
    expect(blunderMoveButton.className).toContain("selected");
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      fenAfterBlunder,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute("data-arrow-count", "2");
  });

  it("keeps a completed checkmate visible when the preceding blunder analysis lands late", async () => {
    let resolveEndGame!: () => void;
    endGameMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveEndGame = () => resolve({});
      }),
    );
    const { fenAfterBlunder, checkmateFen } = await startFoolsMate({
      deferMate: false,
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /qh4/i })).toBeInTheDocument();
    });
    expect(new Chess(useGameStore.getState().liveFen).isCheckmate()).toBe(true);
    expect(useGameStore.getState().isGameActive).toBe(true);
    const mountCountAtMate = chessboardMountCount;

    vi.useFakeTimers();
    await resolveMoveAsBlunder({ move: "g2g4", bestMove: "e2e4" });

    act(() => {
      vi.advanceTimersByTime(10000);
    });

    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(useGameStore.getState().moveHistory.map((move) => move.san)).toEqual([
      "f3",
      "e5",
      "g4",
      "Qh4#",
    ]);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
    expect(chessboardMountCount).toBe(mountCountAtMate);

    await act(async () => {
      resolveEndGame();
    });
    expect(useGameStore.getState().isGameActive).toBe(false);
    expect(useGameStore.getState().gameResult?.type).toBe("checkmate_loss");
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );

    const blunderMoveButton = screen.getByRole("button", { name: /g4/i });
    fireEvent.click(blunderMoveButton);

    expect(useGameStore.getState().viewIndex).toBe(2);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      fenAfterBlunder,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "2",
    );

    act(() => {
      vi.advanceTimersByTime(10000);
    });
    expect(useGameStore.getState().viewIndex).toBe(2);
  });

  it("returns to a late checkmate and cancels an in-progress blunder rewind", async () => {
    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    const {
      sourceFenBeforeBlunder,
      checkmateFen,
      resolveMateReply,
    } = await startFoolsMate({ deferMate: true });

    expect(screen.queryByRole("button", { name: /qh4/i })).not.toBeInTheDocument();

    vi.useFakeTimers();
    await resolveMoveAsBlunder({ move: "g2g4", bestMove: "e2e4" });
    act(() => {
      vi.advanceTimersByTime(365);
    });

    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );

    await act(async () => {
      resolveMateReply();
    });

    expect(new Chess(useGameStore.getState().liveFen).isCheckmate()).toBe(true);
    expect(useGameStore.getState().isGameActive).toBe(true);
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(useGameStore.getState().moveHistory.map((move) => move.san)).toEqual([
      "f3",
      "e5",
      "g4",
      "Qh4#",
    ]);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );

    act(() => {
      vi.advanceTimersByTime(10000);
    });
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
  });

  it("keeps checkmate visible when late analysis reviews an older player move", async () => {
    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    const { checkmateFen } = await startFoolsMate({ deferMate: false });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /qh4/i })).toBeInTheDocument();
    });

    vi.useFakeTimers();
    await resolveMoveAsBlunder({
      move: "f2f3",
      bestMove: "e2e4",
      moveIndex: 0,
    });
    act(() => {
      vi.advanceTimersByTime(10000);
    });

    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
  });

  it("suppresses a late automatic SRS reveal on checkmate but preserves manual reveal", async () => {
    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    const { sourceFenBeforeBlunder, checkmateFen } = await startFoolsMate({
      deferMate: false,
      targetReview: true,
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /qh4/i })).toBeInTheDocument();
    });

    await resolveMoveTwoAsSrsFail();
    await waitFor(() => {
      expect(reviewSrsBlunderMock).toHaveBeenCalled();
    });

    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );
    expect(document.querySelector(".srs-fail-scrim")).toBeNull();
    expect(document.querySelector(".move-bubble--srs-fail")).not.toBeNull();

    fireEvent.click(
      screen.getByTitle("Click to see what you should have played"),
    );
    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "2",
    );
  });

  it("restores checkmate for automatic SRS ownership after the spotlight expires", async () => {
    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    const { sourceFenBeforeBlunder, checkmateFen, resolveMateReply } =
      await startFoolsMate({ deferMate: true, targetReview: true });

    vi.useFakeTimers();
    await resolveMoveTwoAsSrsFail();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
    expect(document.querySelector(".srs-fail-scrim")).not.toBeNull();

    act(() => {
      vi.advanceTimersByTime(4510);
    });
    act(() => {
      vi.advanceTimersByTime(600);
    });
    expect(document.querySelector(".srs-fail-scrim")).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "2",
    );

    await act(async () => {
      resolveMateReply();
    });
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      checkmateFen,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );

    act(() => {
      vi.advanceTimersByTime(10000);
    });
    expect(useGameStore.getState().viewIndex).toBeNull();
  });

  it("preserves explicit history navigation made during an SRS spotlight", async () => {
    endGameMock.mockReturnValueOnce(new Promise(() => undefined));
    const { sourceFenBeforeBlunder, resolveMateReply } = await startFoolsMate({
      deferMate: true,
      targetReview: true,
    });

    await resolveMoveTwoAsSrsFail();
    expect(document.querySelector(".srs-fail-scrim")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /e5/i }));
    expect(document.querySelector(".srs-fail-scrim")).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );

    await act(async () => {
      resolveMateReply();
    });
    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
  });

  // g-i9v8: the failing ordering the other tests never exercise — analysis
  // resolves the blunder BEFORE the opponent reply lands. Same line as
  // reachDelayedPlayerBlunder, but the second opponent reply (Nc6) is held
  // unresolved so the rewind runs first and the reply commits late.
  const reachDelayedPlayerBlunderDeferredReply = async () => {
    const line = new Chess();
    line.move("e4");
    line.move("d5");
    const sourceFenBeforeBlunder = line.fen();
    line.move("Nf3");
    const fenAfterBlunder = line.fen();
    line.move("Nc6");
    const liveFenAfterReply = line.fen();

    startGameMock.mockResolvedValueOnce({
      session_id: "session-rewind",
      engine_elo: 1500,
      player_color: "white",
    });
    getNextOpponentMoveMock.mockReset();

    let resolveSecondReply!: (value: {
      mode: "engine";
      move: { uci: string; san: string };
      target_blunder_id: null;
      decision_source: "backend_engine";
    }) => void;

    getNextOpponentMoveMock
      .mockResolvedValueOnce({
        mode: "engine",
        move: { uci: "d7d5", san: "d5" },
        target_blunder_id: null,
        decision_source: "backend_engine",
      })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveSecondReply = resolve;
        }),
      );

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));

    await waitFor(() => {
      expect(startGameMock).toHaveBeenCalled();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument();
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "g1", targetSquare: "f3" });
    });
    // The second opponent reply stays in flight; assert it was requested but do
    // not resolve it yet so analysis can win the race.
    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalledTimes(2);
    });
    expect(screen.queryByRole("button", { name: /nc6/i })).not.toBeInTheDocument();

    return {
      sourceFenBeforeBlunder,
      fenAfterBlunder,
      liveFenAfterReply,
      resolveSecondReply: () =>
        resolveSecondReply({
          mode: "engine",
          move: { uci: "b8c6", san: "Nc6" },
          target_blunder_id: null,
          decision_source: "backend_engine",
        }),
    };
  };

  it("keeps the blunder rewind when the opponent reply lands late, returning to live only on navigation (g-i9v8)", async () => {
    const { sourceFenBeforeBlunder, liveFenAfterReply, resolveSecondReply } =
      await reachDelayedPlayerBlunderDeferredReply();

    vi.useFakeTimers();
    await resolveMoveAsBlunder();

    // Rewind settles on the pre-blunder position (one ply before Nf3).
    act(() => {
      vi.advanceTimersByTime(365);
    });
    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );

    // The late opponent reply commits. It must be absorbed into
    // liveFen/moveHistory WITHOUT snapping the board off the rewound position —
    // the regression: previously commitAppliedMove forced viewIndex null,
    // washing the board to live while leaving the alert (and its arrows) active
    // with move entry blocked.
    await act(async () => {
      resolveSecondReply();
    });

    expect(useGameStore.getState().viewIndex).toBe(1);
    expect(useGameStore.getState().liveFen).toBe(liveFenAfterReply);
    expect(useGameStore.getState().moveHistory.map((m) => m.san)).toEqual([
      "e4",
      "d5",
      "Nf3",
      "Nc6",
    ]);
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      sourceFenBeforeBlunder,
    );
    // Arrows stay up during review, and the reply is now navigable in the list.
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "2",
    );
    expect(
      screen.getByRole("button", { name: /nc6/i }),
    ).toBeInTheDocument();

    // Navigating to the latest ply returns to live and clears the alert.
    fireEvent.click(screen.getByRole("button", { name: /nc6/i }));
    expect(useGameStore.getState().viewIndex).toBeNull();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-position",
      liveFenAfterReply,
    );
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-arrow-count",
      "0",
    );

    // The board is playable again: a legal player move now lands.
    vi.useRealTimers();
    getNextOpponentMoveMock.mockReturnValueOnce(new Promise(() => undefined));
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "d2", targetSquare: "d4" });
    });
    expect(useGameStore.getState().moveHistory.map((m) => m.san)).toEqual([
      "e4",
      "d5",
      "Nf3",
      "Nc6",
      "d4",
    ]);
  });
});

describe("ChessGame mobile auto-scroll on graph appearance", () => {
  let scrollSpy: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    scrollSpy = vi.fn();
    window.HTMLElement.prototype.scrollIntoView =
      scrollSpy as unknown as typeof window.HTMLElement.prototype.scrollIntoView;
    startGameMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    mockAnalyzeMove.mockReset();
    evaluatePositionMock.mockReset();
    lookupOpeningByFenMock.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;

    startGameMock.mockResolvedValue({
      session_id: "session-scroll",
      engine_elo: 1500,
      player_color: "white",
    });
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
    lookupOpeningByFenMock.mockResolvedValue(null);
  });

  async function startAndPlayFirstMove() {
    render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /new game/i }));
    fireEvent.click(screen.getByRole("button", { name: /play white/i }));
    await waitFor(() => expect(startGameMock).toHaveBeenCalled());
    // Clear scrolls from the start flow so we measure only the graph transition.
    scrollSpy.mockClear();
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /d5/i })).toBeInTheDocument(),
    );
  }

  const graphScrolls = (): ScrollIntoViewOptions[] =>
    scrollSpy.mock.calls
      .map(([opts]) => opts as ScrollIntoViewOptions)
      .filter((opts) => opts && opts.block === "start");

  it("scrolls the section into view once (smooth) when the graph first appears (narrow)", async () => {
    setMatchMedia(GAME_MOBILE_QUERY, true);
    await startAndPlayFirstMove();
    const scrolls = graphScrolls();
    expect(scrolls).toHaveLength(1);
    expect(scrolls[0].behavior).toBe("smooth");
  });

  it("does not auto-scroll when not narrow", async () => {
    setMatchMedia(GAME_MOBILE_QUERY, false);
    await startAndPlayFirstMove();
    expect(graphScrolls()).toHaveLength(0);
  });

  it("does not auto-scroll on an initial mount that already has below-board content", async () => {
    // The game starts inactive, so hasBelowBoardContent is already true at
    // mount — the effect must seed without a false→true transition (no jump).
    setMatchMedia(GAME_MOBILE_QUERY, true);
    render(<ChessGame />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /new game/i })).toBeInTheDocument(),
    );
    expect(graphScrolls()).toHaveLength(0);
  });

  it("uses behavior:auto when prefers-reduced-motion is set", async () => {
    setMatchMedia(GAME_MOBILE_QUERY, true);
    setMatchMedia("(prefers-reduced-motion: reduce)", true);
    await startAndPlayFirstMove();
    const scrolls = graphScrolls();
    expect(scrolls).toHaveLength(1);
    expect(scrolls[0].behavior).toBe("auto");
  });
});

// ---------------------------------------------------------------------------
// AC4 — post-root drill pass/fail is stable across the strictness threshold
// matrix. This drives the REAL ChessGame post-root drill flow (gradeDrillMove
// inside the controller) across every threshold/boundary, not a test-local
// comparator.
//
// Order-invariance is COMPOSITIONAL, not re-tested here: (1) the coordinator
// yields one settled AnalysisResult whose delta is identical regardless of cache/
// worker completion order — proven by GameAnalysisCoordinator.test.ts, including
// the "resolved delta is identical whether the worker or the cache wins (AC4
// anchor)" case that pins the exact delta the drill reads; (2) gradeDrillMove is
// a pure function of that delta (analysisUtils.test.ts). This suite covers the
// remaining link: the controller grades the settled result and acts on it.
// Matrix: delta at threshold-1 / threshold / threshold+1 for strict 15,
// standard 35, lenient 50, plus custom {0,25,40}. failsDrill uses strict `>` so
// the boundary value PASSES.
// ---------------------------------------------------------------------------
describe("ChessGame post-root drill outcome stability (AC4)", () => {
  const STRICT_CP = 15;
  const STANDARD_CP = 35;
  const LENIENT_CP = 50;
  const CUSTOM_CPS = [0, 25, 40];
  const ALL_THRESHOLDS = [STRICT_CP, STANDARD_CP, LENIENT_CP, ...CUSTOM_CPS];
  const SCENARIOS: Array<[number, number]> = ALL_THRESHOLDS.flatMap((t) =>
    [t - 1, t, t + 1].filter((d) => d >= 0).map((d) => [t, d] as [number, number]),
  );

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    failDrillMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    mockAnalyzeMove.mockReset();
    mockCoordinator.waitForAnalysis.mockReset();
    gameAnalysisStore.getState().clearAll();
    capturedPieceDrop = null;
    failDrillMock.mockResolvedValue({
      session_id: "drill-matrix",
      mode: "drill",
      drill_state: "failed",
      opening_key: "target-fen",
      opening_name: "Target",
      opening_family: "Target",
      eco: null,
      depth: 1,
      player_color: "white",
      engine_elo: 1500,
      strictness: "standard",
      strictness_cp: 25,
      is_rated: false,
      rated_start_ply: null,
      normal_started_at: null,
      converted_at: null,
      terminal_reason: "accuracy",
    });
    getNextOpponentMoveMock.mockResolvedValue({
      mode: "engine",
      move: { uci: "d7d5", san: "d5" },
      target_blunder_id: null,
      decision_source: "backend_engine",
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each(SCENARIOS)(
    "strictness=%i, delta=%i grades deterministically",
    async (threshold, delta) => {
      // `: string` widens the literals so `bestMove !== playedMove` isn't a
      // compile-time-constant comparison TS rejects as having no type overlap.
      const playedMove: string = "e2e4";
      const bestMove: string = "d2d4";
      const shouldFail =
        (threshold <= 0 && bestMove !== playedMove) ||
        delta > threshold; // nonzero thresholds use failsDrill: strict `>`

      useGameStore.setState({
        sessionId: "drill-matrix",
        isGameActive: true,
        playerColor: "white",
        boardOrientation: "white",
        drillStrictnessCp: threshold,
        liveFen: STARTING_FEN,
      });

      render(<ChessGame />);
      act(() => {
        useGameStore.setState({
          drillOpeningKey: "target-fen",
          drillState: "root_reached",
          drillStrictnessCp: threshold,
        });
      });

      mockCoordinator.waitForAnalysis.mockResolvedValue({
        id: "analysis-e4",
        move: playedMove,
        bestMove,
        bestEval: delta,
        playedEval: 0,
        currentPositionEval: 0,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta,
        classification: shouldFail ? "mistake" : "good",
        blunder: false,
        recordable: false,
      });

      await act(async () => {
        capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
      });

      if (shouldFail) {
        await waitFor(() => {
          expect(failDrillMock).toHaveBeenCalledWith(
            "drill-matrix",
            "accuracy",
            0,
            { acceptedPly: null, missLossCp: delta },
          );
        });
        expect(useGameStore.getState().drillState).toBe("failed");
      } else {
        await waitFor(() => {
          expect(getNextOpponentMoveMock).toHaveBeenCalled();
        });
        expect(failDrillMock).not.toHaveBeenCalled();
        expect(useGameStore.getState().drillState).not.toBe("failed");
      }
    },
  );

  it("allows the exact best move at 0cp strictness", async () => {
    useGameStore.setState({
      sessionId: "drill-matrix",
      isGameActive: true,
      playerColor: "white",
      boardOrientation: "white",
      drillStrictnessCp: 0,
      liveFen: STARTING_FEN,
    });

    render(<ChessGame />);
    act(() => {
      useGameStore.setState({
        drillOpeningKey: "target-fen",
        drillState: "root_reached",
        drillStrictnessCp: 0,
      });
    });

    mockCoordinator.waitForAnalysis.mockResolvedValue({
      id: "analysis-e4",
      move: "e2e4",
      bestMove: "e2e4",
      bestEval: 0,
      playedEval: 0,
      currentPositionEval: 0,
      playedEvalMate: null,
      currentPositionEvalMate: null,
      moveIndex: 0,
      delta: 0,
      classification: "best",
      blunder: false,
      recordable: false,
    });

    await act(async () => {
      capturedPieceDrop?.({ sourceSquare: "e2", targetSquare: "e4" });
    });

    await waitFor(() => {
      expect(getNextOpponentMoveMock).toHaveBeenCalled();
    });
    expect(failDrillMock).not.toHaveBeenCalled();
    expect(useGameStore.getState().drillState).not.toBe("failed");
  });
});

describe("ChessGame return to drill after analyze (g-65ve)", () => {
  const FEN_AFTER_E4 =
    "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1";

  const seedAbandonedDrillStore = (sessionId = "drill-1") => {
    useGameStore.setState({
      sessionId,
      isGameActive: false,
      drillOpeningKey: "ruy-lopez",
      drillOpeningName: "Ruy Lopez",
      drillState: "abandoned",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
      playerColor: "white",
      boardOrientation: "white",
      engineElo: 1500,
      isRated: false,
      moveHistory: [{ san: "e4", fen: FEN_AFTER_E4, uci: "e2e4" }],
      gameResult: { type: "resign", message: "Drill abandoned." },
    });
  };

  const snapshotFor = (sessionId: string) => ({
    moves: [
      {
        move_number: 1,
        color: "white" as const,
        move_san: "e4",
        fen_after: FEN_AFTER_E4,
        eval_cp: 20,
        eval_mate: null,
        best_move_san: "d4",
        best_move_eval_cp: 30,
        eval_delta: 10,
        classification: "good" as const,
      },
    ],
    positionAnalysis: {},
    playerColor: "white" as const,
    initialMoveIndex: 0,
    sourceSessionId: sessionId,
  });

  const setReturnMarker = (sessionId: string) => {
    mockLocation = {
      state: { returnFromDrillAnalysis: { sourceSessionId: sessionId } },
      pathname: "/play",
    };
  };

  beforeEach(() => {
    startDrillMock.mockReset();
    getNextOpponentMoveMock.mockReset();
    startDrillMock.mockResolvedValue({
      session_id: "drill-2",
      mode: "drill",
      drill_state: "active",
      opening_key: "ruy-lopez",
      opening_name: "Ruy Lopez",
      opening_family: "Ruy Lopez",
      eco: null,
      depth: 1,
      player_color: "white",
      engine_elo: 1500,
      strictness: "standard",
      strictness_cp: 25,
      is_rated: false,
      rated_start_ply: null,
      normal_started_at: null,
      converted_at: null,
      terminal_reason: null,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("restores the drill with Again ready, no popup, board disabled, moves retained", async () => {
    seedAbandonedDrillStore();
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");

    render(<ChessGame />);

    // No setup popup and no generic "New game" action — only "Again" + gear.
    expect(screen.getByRole("button", { name: /^again$/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /play white/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /new game/i })).toBeNull();
    // Analyze keeps its original label but is re-wired to safely re-open the
    // saved snapshot rather than rebuild it.
    expect(
      screen.getByRole("button", { name: /^analyze$/i }),
    ).toBeInTheDocument();

    // Retained position/moves and a disabled (ended) board.
    expect(screen.getByRole("button", { name: /e4/i })).toBeInTheDocument();
    expect(screen.getByTestId("chessboard")).toHaveAttribute(
      "data-allow-dragging",
      "false",
    );

    // One-shot marker consumed via replace navigation, but presentation stays.
    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith("/play", {
        replace: true,
        state: null,
      });
    });
    expect(screen.getByRole("button", { name: /^again$/i })).toBeInTheDocument();
  });

  it("restores the reviewed drill in the pending wait state and keeps the gear available", async () => {
    seedAbandonedDrillStore();
    useGameStore.getState().setTerminalOpeningDelta("drill-1", null);
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");
    getOpeningDeltaPollSnapshotMock.mockReturnValue({
      trigger: "drill_accuracy_fail",
      elapsedMs: 3000,
      attemptCount: 3,
      requestErrorCount: 0,
    });
    getOpeningRootsMock.mockResolvedValue({ families: [] });

    render(<ChessGame />);

    const waiting = screen.getByRole("button", {
      name: "Updating score before another drill",
    });
    fireEvent.click(waiting, { detail: 1 });
    expect(startDrillMock).not.toHaveBeenCalled();
    expect(captureEventMock).toHaveBeenCalledWith("drill_again_blocked", {
      surface: "drill_stop",
      trigger: "drill_accuracy_fail",
      wait_elapsed_ms: 3000,
      input_method: "pointer",
      visibility: "visible",
    });

    fireEvent.click(
      screen.getByRole("button", { name: /change drill settings/i }),
    );
    expect(
      await screen.findByRole("button", { name: /start drill/i }),
    ).toBeInTheDocument();
  });

  it("Again restarts with the preserved opening/side/strictness (difficulty resampled) and no stale-session traffic", async () => {
    seedAbandonedDrillStore();
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");
    // Difficulty is re-randomized (g-ncvm); mock pins it to MAIA_ELO_BINS[0].
    vi.spyOn(Math, "random").mockReturnValue(0);

    render(<ChessGame />);

    fireEvent.click(screen.getByRole("button", { name: /^again$/i }));

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith({
      route_mode: "auto",
        opening_key: "ruy-lopez",
        player_color: "white",
        engine_elo: MAIA_ELO_BINS[0],
        strictness: "standard",
        strictness_cp: 25,
        schedule: { kind: "next", focus: null },
      });
    });
    // White-to-move restart: no opponent move fired against the abandoned drill.
    expect(getNextOpponentMoveMock).not.toHaveBeenCalled();
  });

  it("reviewed-return settings and Again preserve preferred route and registry metadata", async () => {
    // The /drill-analysis round trip remounts ChessGame, wiping the component
    // ref. The line lives in the durable store, so Again can still resend it —
    // without it the backend 404s a non-root target FEN.
    useGameStore.setState({
      sessionId: "drill-1",
      isGameActive: false,
      drillOpeningKey: E4_C5_FEN,
      drillLine: ["e2e4", "c7c5"],
      drillRouteMode: "prefer_line",
      drillOpeningMetadata: { opening_family: "Sicilian", eco: "B20", depth: 1 },
      drillOpeningName: "Sicilian Defense",
      drillState: "abandoned",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
      playerColor: "white",
      boardOrientation: "white",
      engineElo: 1500,
      isRated: false,
      moveHistory: [{ san: "e4", fen: FEN_AFTER_E4, uci: "e2e4" }],
      gameResult: { type: "resign", message: "Drill abandoned." },
    });
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");
    // Difficulty is re-randomized (g-ncvm); mock pins it to MAIA_ELO_BINS[0].
    vi.spyOn(Math, "random").mockReturnValue(0);

    const { unmount } = render(<ChessGame />);
    fireEvent.click(screen.getByRole("button", { name: /change drill settings/i }));
    expect(screen.getByRole("combobox")).toHaveTextContent("B20");
    expect(screen.getByRole("note", { name: "Route guidance" })).toHaveTextContent(/other routes are allowed/);
    fireEvent.click(screen.getByRole("button", { name: /^close$/i }));
    unmount();
    setReturnMarker("drill-1");
    render(<ChessGame />);
    startDrillMock.mockResolvedValueOnce({ session_id: "preferred-restart", move_line_revision: 0, opening_key: E4_C5_FEN, opening_name: "Sicilian Defense", opening_family: "Sicilian", eco: "B20", depth: 1, route_mode: "prefer_line", drill_state: "active", strictness_cp: 25 });
    fireEvent.click(screen.getByRole("button", { name: /^again$/i }));

    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith({
      route_mode: "prefer_line",
        opening_key: E4_C5_FEN,
        player_color: "white",
        engine_elo: MAIA_ELO_BINS[0],
        strictness: "standard",
        strictness_cp: 25,
        line: ["e2e4", "c7c5"],
        schedule: { kind: "next", focus: null },
      });
    });
    expect(useGameStore.getState().drillOpeningMetadata).toEqual({ opening_family: "Sicilian", eco: "B20", depth: 1 });
  });

  it("Analyze re-opens the saved snapshot without rebuilding it", async () => {
    seedAbandonedDrillStore();
    const snapshot = snapshotFor("drill-1");
    useDrillAnalysisStore.getState().setSnapshot(snapshot);
    setReturnMarker("drill-1");

    render(<ChessGame />);
    mockNavigate.mockClear();

    fireEvent.click(screen.getByRole("button", { name: /^analyze$/i }));

    expect(mockNavigate).toHaveBeenCalledWith("/drill-analysis");
    // Snapshot is re-used as-is, never rebuilt/overwritten on return.
    expect(useDrillAnalysisStore.getState().snapshot).toBe(snapshot);

    // Flush the mount-time getStatsAchievements() resolution inside act() so its
    // state update doesn't leak past this test.
    await act(async () => {
      await Promise.resolve();
    });
  });

  it("retains the engine Elo on the mount resample but resamples it on Again", async () => {
    // Two behaviors in one test: the on-mount rating resample is SKIPPED for a
    // drill-in-store (so the post-drill UI keeps showing 1500), while clicking
    // Again deliberately re-randomizes the difficulty (g-ncvm).
    seedAbandonedDrillStore();
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");
    // A rating that maps to a different Maia bin — if the mount resample fired it
    // would clobber the retained 1500 before "Again" reads it.
    fetchCurrentRatingMock.mockResolvedValue({
      current_rating: 900,
      is_provisional: false,
      games_played: 50,
    });

    render(<ChessGame />);

    // Let the on-mount fetchCurrentRating().then(...) settle.
    await waitFor(() => expect(fetchCurrentRatingMock).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });

    // Mount resample skipped: the just-played Elo is retained.
    expect(useGameStore.getState().engineElo).toBe(1500);

    // Again resamples; mock pins the fresh bin to MAIA_ELO_BINS[0].
    vi.spyOn(Math, "random").mockReturnValue(0);
    fireEvent.click(screen.getByRole("button", { name: /^again$/i }));
    await waitFor(() => {
      expect(startDrillMock).toHaveBeenCalledWith(
        expect.objectContaining({ engine_elo: MAIA_ELO_BINS[0] }),
      );
    });
  });

  it("gear clears the reviewed presentation and opens the drill setup overlay", async () => {
    seedAbandonedDrillStore();
    useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
    setReturnMarker("drill-1");
    getOpeningRootsMock.mockResolvedValue({ families: [] });

    render(<ChessGame />);

    fireEvent.click(
      screen.getByRole("button", { name: /change drill settings/i }),
    );

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /^again$/i })).toBeNull();
    });
    // Setup overlay opened (drill mode start controls present).
    expect(
      screen.getByRole("button", { name: /start drill/i }),
    ).toBeInTheDocument();
  });

  describe.each([
    {
      name: "snapshot present but no marker",
      endedRecovery: true,
      setup: () => {
        seedAbandonedDrillStore();
        useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
      },
    },
    {
      name: "marker/snapshot/store session mismatch",
      endedRecovery: true,
      setup: () => {
        seedAbandonedDrillStore("drill-1");
        useDrillAnalysisStore.getState().setSnapshot(snapshotFor("other"));
        setReturnMarker("other");
      },
    },
    {
      name: "marker present but game still active",
      endedRecovery: false,
      setup: () => {
        seedAbandonedDrillStore();
        useGameStore.setState({ isGameActive: true });
        useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
        setReturnMarker("drill-1");
      },
    },
    {
      name: "drill not abandoned",
      endedRecovery: true,
      setup: () => {
        seedAbandonedDrillStore();
        useGameStore.setState({ drillState: "failed" });
        useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
        setReturnMarker("drill-1");
      },
    },
    {
      name: "incomplete restart settings",
      endedRecovery: true,
      setup: () => {
        seedAbandonedDrillStore();
        useGameStore.setState({ drillStrictnessCp: null });
        useDrillAnalysisStore.getState().setSnapshot(snapshotFor("drill-1"));
        setReturnMarker("drill-1");
      },
    },
  ])(
    "falls back to ordinary /play: $name",
    ({ setup, endedRecovery }) => {
      it("surfaces the ended-session recovery banner (not the auto-opened start popup) and no reviewed Again action", async () => {
        setup();
        render(<ChessGame />);
        // Flush the mount-time getStatsAchievements() resolution inside act() so
        // its state update doesn't leak past this synchronous assertion block.
        await act(async () => {});

        // No reviewed "Again" action exposed.
        expect(screen.queryByRole("button", { name: /^again$/i })).toBeNull();
        // The stale start popup must not auto-open (g-yuvr): with sessionId
        // non-null the overlay seeds hidden, so StartPanel's "Play White" is absent.
        expect(
          screen.queryByRole("button", { name: /play white/i }),
        ).not.toBeInTheDocument();

        if (endedRecovery) {
          // For an ended, non-null session the PostGameBanner inactive branch
          // renders a "New game" recovery action, so the user is never stranded.
          expect(
            screen.getByRole("button", { name: /new game/i }),
          ).toBeInTheDocument();
        }
      });
    },
  );
});

describe("ChessGame drill finish", () => {
  // Black to move at 1.e4, which the opponent played into: the target is ply 1, so
  // the third good move is ply 6.
  const REPLIES = [
    { uci: "g1f3", san: "Nf3" },
    { uci: "f1c4", san: "Bc4" },
    { uci: "e1g1", san: "O-O" },
    { uci: "f1e1", san: "Re1" },
    { uci: "d2d3", san: "d3" },
  ];
  const MOVES: Array<[string, string]> = [
    ["e7", "e5"],
    ["b8", "c6"],
    ["g8", "f6"],
    ["f8", "e7"],
    ["d7", "d6"],
  ];
  const pass = { grade: "pass", bestMove: null, source: "position", lossCp: 0 };
  // The game leaves the book after 3.Bc4.
  const BOOK_REPLIES = ["after g1f3", "after f1c4", null, null, null];
  type Finish = { kind: string; elapsed_seconds?: number; is_new?: boolean };
  let finishKind: Finish = { kind: "first" };
  // What each reply below the target earns, and the ply that finishes the line.
  let deeperKind: Finish | null = { kind: "first" };
  let finishPly = 6;
  let nextReply = 0;
  const cleared = (position_fen: string, finish: Finish) => ({
    position_fen,
    is_new: true,
    elapsed_seconds: null,
    progress: { best_run: 3, clear_count: 1, missed_last_time: false },
    ...finish,
  });

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    for (const mock of [
      failDrillMock,
      clearDrillMock,
      abandonDrillMock,
      startDrillMock,
      uploadSessionMovesMock,
      getNextOpponentMoveMock,
      evaluatePositionMock,
      mockAnalyzeMove,
      lookupOpeningByFenMock,
    ]) {
      mock.mockReset();
    }
    getOpeningRootsMock.mockResolvedValue({ families: [] });
    lookupOpeningByFenMock.mockResolvedValue(null);
    uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 0 });
    abandonDrillMock.mockResolvedValue({ drill_state: "abandoned" });
    failDrillMock.mockResolvedValue({
      drill_state: "failed",
      terminal_reason: "accuracy",
      opening_score_changes: null,
    });
    useDrillTallyStore.setState({ cleared: 0, firsts: 0, counted: new Set() });
    // What the server would say: ply 6 finishes the line, and each later one clears the
    // next reply. 1.e4 is both the target and a reply.
    clearDrillMock.mockImplementation(async (_id, { cleared_ply, reply }) => {
      const variationKind = reply.uci === "e2e4" ? finishKind : deeperKind;
      return {
        session_id: "drill-finish",
        drill_cleared_at: "2026-12-27T00:00:00Z",
        finish:
          cleared_ply === finishPly
            ? cleared(useGameStore.getState().drillOpeningKey!, finishKind)
            : null,
        variation:
          variationKind &&
          cleared(
            reply.uci === "e2e4" ? E4_FEN : `after ${reply.uci}`,
            variationKind,
          ),
      };
    });
    finishKind = { kind: "first" };
    deeperKind = { kind: "first" };
    finishPly = 6;
    gameAnalysisStore.getState().clearAll();
    mockCoordinator.waitForDrillGrade.mockReset();
    mockCoordinator.waitForDrillGrade.mockResolvedValue(pass);
    nextReply = 0;
    getNextOpponentMoveMock.mockImplementation(async () => {
      const index = nextReply++;
      return {
        mode: "engine",
        move: REPLIES[index],
        target_blunder_id: null,
        decision_source: "backend_engine",
        book_reply_fen: BOOK_REPLIES[index],
      };
    });
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(() => {
    mockCoordinator.waitForDrillGrade.mockReset();
    mockCoordinator.waitForDrillGrade.mockImplementation(defaultWaitForDrillGrade);
    vi.restoreAllMocks();
  });

  const startAtTarget = (overrides: Record<string, unknown> = {}) => {
    useGameStore.setState({
      sessionId: "drill-finish",
      isGameActive: true,
      isRated: false,
      playerColor: "black",
      boardOrientation: "black",
      engineElo: 1500,
      liveFen: E4_FEN,
      moveHistory: [
        { san: "e4", uci: "e2e4", fen: E4_FEN, bookReplyFen: E4_FEN },
      ],
      drillOpeningKey: E4_FEN,
      drillOpeningName: "King's Pawn Game",
      drillState: "root_reached",
      drillStrictness: "standard",
      drillStrictnessCp: 25,
      drillRootReachedPly: 1,
      drillRecord: { bestRun: 2 },
      ...overrides,
    });
    render(<ChessGame />);
  };

  const drop = async ([sourceSquare, targetSquare]: [string, string]) => {
    await act(async () => {
      capturedPieceDrop?.({ sourceSquare, targetSquare });
    });
  };
  const play = async (from: number, to: number) => {
    for (let index = from; index < to; index += 1) {
      await drop(MOVES[index]);
      await waitFor(() =>
        expect(useGameStore.getState().moveHistory).toHaveLength(2 * index + 3),
      );
    }
  };
  const missNext = async () => {
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail",
      bestMove: "d7d6",
      source: "position",
      lossCp: 61,
      evals: { playedCp: 81, bestCp: 20 },
    });
    await drop(MOVES[3]);
    await waitFor(() =>
      expect(useGameStore.getState().drillState).toBe("failed"),
    );
  };
  const clearCard = () => document.querySelector(".end-game-fanfare--drill-clear");

  it("clears on the third accepted move without interrupting play", async () => {
    startAtTarget();
    expect(screen.getByText("0 of 3 good moves")).toBeInTheDocument();
    await play(0, 2);
    expect(screen.getByText("2 of 3 good moves")).toBeInTheDocument();
    expect(clearDrillMock).not.toHaveBeenCalled();

    await play(2, 3);
    expect(clearDrillMock).toHaveBeenCalledExactlyOnceWith("drill-finish", {
      cleared_ply: 6,
      reply: { parent_fen: STARTING_FEN, uci: "e2e4" },
    });
    expect(useGameStore.getState().drillState).toBe("root_reached");
    expect(
      await screen.findByText("Cleared · 3 good moves · best 2"),
    ).toBeInTheDocument();

    // The first clear gets a card, and the board stays playable underneath it.
    await waitFor(() => expect(clearCard()).not.toBeNull());
    expect(clearCard()!.querySelector("button")).toBeNull();
    await play(3, 4);
    expect(
      screen.getByText("Cleared · 4 good moves · best 2"),
    ).toBeInTheDocument();
    // The fourth good move clears the next reply, and earns no second card.
    expect(clearDrillMock).toHaveBeenCalledTimes(2);
    expect(clearDrillMock).toHaveBeenLastCalledWith("drill-finish", {
      cleared_ply: 8,
      reply: { parent_fen: expect.any(String), uci: "g1f3" },
    });
    expect(clearCard()).toHaveTextContent("Line cleared");
  });

  it.each([
    [{ kind: "recovery" }, ["Got it this time!"]],
    [
      { kind: "return", elapsed_seconds: 8 * 86_400 + 60 },
      ["Cleared again", "1.e4 · Previous drill clear 8 days ago"],
    ],
    [{ kind: "repeat", elapsed_seconds: 86_399 }, null],
    [{ kind: "first", is_new: false }, null],
  ])("rewards a clear by what came before it: %j", async (kind, card) => {
    finishKind = kind;
    startAtTarget({ drillRecord: { bestRun: 3 } });
    await play(0, 3);
    await screen.findByText("Cleared · 3 good moves · best 3");
    if (card === null) {
      expect(clearCard()).toBeNull();
    } else {
      for (const text of card) expect(clearCard()).toHaveTextContent(text);
    }
  });

  const bestToast = () => screen.queryByText("New best run");

  it("announces a new best once, and not alongside the reward card", async () => {
    // Passing a best of 2 happens on the finish.
    startAtTarget();
    await play(0, 3);
    await waitFor(() => expect(clearCard()).not.toBeNull());
    await play(3, 4);
    expect(bestToast()).toBeNull();
  });

  it("replaces a notification that is still up when the card appears", async () => {
    startAtTarget({ drillRecord: { bestRun: 1 } });
    await play(0, 2);
    await waitFor(() => expect(bestToast()).not.toBeNull());
    await play(2, 3);
    await waitFor(() => expect(clearCard()).not.toBeNull());
    expect(bestToast()).toBeNull();
  });

  it("stays quiet when a carded finish is replayed after a takeback", async () => {
    startAtTarget();
    await play(0, 3);
    await waitFor(() => expect(clearCard()).not.toBeNull());
    // Once it has gone, only the card having covered this best keeps the replay quiet.
    await waitFor(() => expect(clearCard()).toBeNull(), { timeout: 4000 });
    // The server has the clear already, so the replay is a repeat.
    finishKind = { kind: "first", is_new: false };
    mockCoordinator.transitionMoveLine.mockReturnValueOnce(true);
    fireEvent.click(screen.getByRole("button", { name: "Revert last move" }));
    await waitFor(() =>
      expect(useGameStore.getState().moveHistory).toHaveLength(5),
    );
    getNextOpponentMoveMock.mockResolvedValueOnce({
      mode: "engine",
      move: REPLIES[2],
      target_blunder_id: null,
      decision_source: "backend_engine",
      book_reply_fen: null,
    });
    await play(2, 3);
    await waitFor(() => expect(clearDrillMock).toHaveBeenCalledTimes(2));
    await screen.findByText("Cleared · 3 good moves · best 2");
    expect(bestToast()).toBeNull();
  });

  it("shows the run and the tally beside Again while a cleared drill is live", async () => {
    startAtTarget();
    await play(0, 4);
    const strip = screen.getByRole("region", { name: "Drill progress" });
    expect(within(strip).getByRole("button", { name: /again/i })).toBeInTheDocument();
    expect(within(strip).getByText("4 good moves · previous best 2")).toBeInTheDocument();
    expect(
      await within(strip).findByText("This session: 2 cleared, 2 new"),
    ).toBeInTheDocument();
  });

  it.each([
    [1, 2, true],
    [2, 3, true], // a quiet clear leaves room for it
    [null, 3, false],
    [5, 3, false],
  ])("with a best of %s, %s good moves announce it: %s", async (bestRun, moves, shown) => {
    finishKind = { kind: "repeat" };
    startAtTarget({ drillRecord: { bestRun } });
    await play(0, moves);
    if (shown) await waitFor(() => expect(bestToast()).not.toBeNull());
    else expect(bestToast()).toBeNull();
  });

  describe("first clears below the target", () => {
    const NOTICE_MS = 2400;

    beforeEach(() => {
      vi.useFakeTimers();
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    const later = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    const playOn = async (from: number, to: number) => {
      for (let index = from; index < to; index += 1) {
        await drop(MOVES[index]);
        await later(0);
        expect(useGameStore.getState().moveHistory).toHaveLength(2 * index + 3);
      }
    };
    /** In two steps, because the card schedules the second when the first renders. */
    const passCard = async () => {
      await later(DRILL_CLEAR_FANFARE_HOLD_MS);
      await later(END_GAME_FANFARE_SHRINK_MS);
    };
    /** Finish the line and let its card go. */
    const finishLine = async () => {
      await playOn(0, 3);
      expect(clearCard()).not.toBeNull();
      await passCard();
      expect(clearCard()).toBeNull();
    };
    /** Hold the next save's answer back until the returned function is called. */
    const holdNextSave = () => {
      const answer = clearDrillMock.getMockImplementation()!;
      let release!: () => void;
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      clearDrillMock.mockImplementationOnce(async (...args) => {
        await held;
        return answer(...args);
      });
      return async () => {
        release();
        await later(0);
      };
    };
    /** The reply to this move opens a Ghost review of the position after it. */
    const replyOpensReview = (index: number) => {
      const line = new Chess(useGameStore.getState().liveFen);
      line.move({ from: MOVES[index][0], to: MOVES[index][1] });
      line.move(REPLIES[index].san);
      getNextOpponentMoveMock.mockResolvedValueOnce({
        mode: "ghost",
        move: REPLIES[index],
        target_blunder_id: 42,
        target_fen: line.fen(),
        decision_source: "ghost_path",
        book_reply_fen: BOOK_REPLIES[index],
      });
      nextReply = index + 1;
    };
    /** The engine's verdict on the fourth move, which answered that review. */
    const gradeReview = async (outcome: string) => {
      const playedEval = outcome === "passes" ? 10 : 60;
      await act(async () => {
        gameAnalysisStore.getState().resolveAnalysis(7, {
          id: "answer",
          move: "f8e7",
          bestMove: "d7d6",
          bestEval: 0,
          playedEval,
          currentPositionEval: 0,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex: 7,
          delta: playedEval,
          classification: "good",
          blunder: false,
          recordable: false,
        });
      });
      await later(0);
    };
    const spotlight = () => document.querySelector(".srs-fail-content");
    const notice = () => screen.queryByText("First clear")?.parentElement ?? null;
    /** On screen for its full time from now, and then gone. */
    const expectFullTime = async (text: string) => {
      expect(notice()).toHaveTextContent(text);
      await later(NOTICE_MS - 1);
      expect(notice()).toHaveTextContent(text);
      await later(1);
      expect(notice()).toBeNull();
    };

    it("names each reply as it clears, even once the opponent has moved on", async () => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await finishLine();
      // The target has its own card.
      expect(notice()).toBeNull();

      const release = holdNextSave();
      await playOn(3, 4);
      expect(notice()).toBeNull();
      await release();
      expect(notice()).toHaveTextContent(/^First clear 2\.Nf3$/);
      expect(screen.getByRole("button", { name: "Again" })).toBeEnabled();

      await playOn(4, 5);
      await expectFullTime("First clear 3.Bc4");
    });

    it.each([
      [{ kind: "repeat" }],
      [{ kind: "recovery" }],
      [{ kind: "return", elapsed_seconds: 8 * 86_400 }],
      [{ kind: "first", is_new: false }],
      [null],
    ])("says nothing about %j", async (kind) => {
      deeperKind = kind;
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await finishLine();
      await playOn(3, 4);
      expect(clearDrillMock).toHaveBeenCalledTimes(2);
      expect(notice()).toBeNull();
    });

    it("follows the card with the first reply when the player moved into the target", async () => {
      // 1...e5 is the target, so the fourth move below is the third good one.
      const line = new Chess();
      const history = ["e4", "e5", "Nf3"].map((san) => {
        const move = line.move(san);
        return { san, uci: move.lan, fen: line.fen() };
      });
      finishPly = 8;
      nextReply = 1;
      startAtTarget({
        moveHistory: history,
        liveFen: line.fen(),
        drillOpeningKey: history[1].fen,
        drillRootReachedPly: 2,
      });
      await playOn(1, 4);
      expect(clearCard()).toHaveTextContent("Line cleared");
      expect(notice()).toBeNull();
      await passCard();
      expect(clearCard()).toBeNull();
      // The card already covered the new best.
      expect(notice()).not.toHaveTextContent("New best");
      await expectFullTime("First clear 2.Nf3");
      expect(bestToast()).toBeNull();
    });

    it("holds a clear earned under the card, and shows only the newest", async () => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await playOn(0, 5);
      expect(clearCard()).not.toBeNull();
      expect(notice()).toBeNull();
      await passCard();
      await expectFullTime("First clear 3.Bc4");
      await later(NOTICE_MS);
      expect(notice()).toBeNull();
    });

    it.each([true, false])(
      "gives a first clear and a new best one notice (under the card: %s)",
      async (underCard) => {
        startAtTarget({ drillRecord: { bestRun: 3 } });
        if (underCard) await playOn(0, 3);
        else await finishLine();
        const release = holdNextSave();
        await playOn(3, 4);
        // Not announced ahead of the answer.
        expect(bestToast()).toBeNull();
        await release();
        if (underCard) {
          expect(notice()).toBeNull();
          await passCard();
        }
        expect(bestToast()).toBeNull();
        await expectFullTime("First clear 2.Nf3 New best: 4");
        expect(bestToast()).toBeNull();
      },
    );

    it.each(["quiet", "failed"])(
      "announces a new best by itself after a %s save",
      async (save) => {
        startAtTarget({ drillRecord: { bestRun: 3 } });
        await finishLine();
        deeperKind = { kind: "repeat" };
        if (save === "failed") {
          clearDrillMock.mockRejectedValueOnce(new TypeError("network down"));
        }
        await playOn(3, 4);
        expect(bestToast()).not.toBeNull();
        expect(notice()).toBeNull();

        // A first clear while it is still up takes it into the notice.
        deeperKind = { kind: "first" };
        await playOn(4, 5);
        expect(bestToast()).toBeNull();
        await expectFullTime("First clear 3.Bc4 New best: 5");
        expect(bestToast()).toBeNull();
      },
    );

    it.each(["quiet", "first"])(
      "keeps a new best through a Ghost review, then a %s clear",
      async (kind) => {
        finishKind = { kind: "repeat" };
        deeperKind = { kind };
        startAtTarget({ drillRecord: { bestRun: 2 } });
        await playOn(0, 2);
        const release = holdNextSave();
        replyOpensReview(2);
        await playOn(2, 3);
        await release();
        // Longer than the toast lasts, and than the ghost's own message does.
        await later(3000);
        expect(bestToast()).toBeNull();

        // The answer keeps the review's own message on the board until the next move.
        await playOn(3, 4);
        if (kind === "first") {
          await expectFullTime("First clear 2.Nf3 New best: 4");
          deeperKind = { kind: "repeat" };
          await playOn(4, 5);
        } else {
          expect(bestToast()).toBeNull();
          await playOn(4, 5);
          expect(bestToast()?.parentElement).toHaveTextContent("5 good moves in a row");
          await later(NOTICE_MS - 1);
          expect(bestToast()).not.toBeNull();
          await later(1);
        }
        expect(bestToast()).toBeNull();
      },
    );

    it.each(["shown", "waiting"])(
      "passes a new best on when a newer clear replaces a %s notice",
      async (state) => {
        startAtTarget({ drillRecord: { bestRun: 3 } });
        if (state === "shown") await finishLine();
        else await playOn(0, 3);
        await playOn(3, 4);
        if (state === "shown") {
          expect(notice()).toHaveTextContent("First clear 2.Nf3 New best: 4");
        }
        await playOn(4, 5);
        if (state === "waiting") await passCard();
        await expectFullTime("First clear 3.Bc4 New best: 5");
        expect(bestToast()).toBeNull();
      },
    );

    it.each([
      [9, /^First clear 3\.Bc4$/],
      [3, /^First clear 3\.Bc4 New best: 5$/],
    ])(
      "keeps the newer clear when an older save answers late (best %s)",
      async (bestRun, text) => {
        startAtTarget({ drillRecord: { bestRun } });
        await finishLine();
        const release = holdNextSave();
        await playOn(3, 5);
        expect(notice()).toHaveTextContent(/^First clear 3\.Bc4$/);
        await later(NOTICE_MS - 1);
        await release();
        expect(notice()).toHaveTextContent(text);
        // A best that joins late gets its full time too.
        await later(1);
        if (bestRun === 3) await later(NOTICE_MS - 2);
        expect(notice() !== null).toBe(bestRun === 3);
        await later(1);
        expect(notice()).toBeNull();
      },
    );

    it("still names an older clear once the newer notice has gone", async () => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await finishLine();
      const release = holdNextSave();
      await playOn(3, 5);
      await expectFullTime("First clear 3.Bc4");
      await release();
      await expectFullTime("First clear 2.Nf3");
    });

    it.each(["first", "repeat"])(
      "keeps a later best when the finish is saved late (a %s clear)",
      async (kind) => {
        deeperKind = { kind };
        startAtTarget({ drillRecord: { bestRun: 3 } });
        await playOn(0, 2);
        const release = holdNextSave();
        await playOn(2, 4);
        const announced = () => (kind === "first" ? notice() : bestToast());
        expect(announced()).not.toBeNull();
        await release();
        expect(clearCard()).not.toBeNull();
        expect(announced()).toBeNull();
        await passCard();
        if (kind === "first") await expectFullTime("First clear 2.Nf3 New best: 4");
        else expect(bestToast()).not.toBeNull();
      },
    );

    it("does not bring an earlier best back after the card", async () => {
      startAtTarget({ drillRecord: { bestRun: 1 } });
      await playOn(0, 2);
      expect(bestToast()).not.toBeNull();
      await playOn(2, 3);
      expect(clearCard()).not.toBeNull();
      await passCard();
      expect(clearCard()).toBeNull();
      expect(bestToast()).toBeNull();
    });

    it("takes a new best down when the drill ends", async () => {
      startAtTarget({ drillRecord: { bestRun: 1 } });
      await playOn(0, 2);
      expect(bestToast()).not.toBeNull();
      act(() => useGameStore.setState({ isGameActive: false }));
      expect(bestToast()).toBeNull();
    });

    it("announces one best even when a takeback leads to another first clear", async () => {
      startAtTarget({ drillRecord: { bestRun: 3 } });
      await finishLine();
      await playOn(3, 4);
      mockCoordinator.transitionMoveLine.mockReturnValueOnce(true);
      fireEvent.click(screen.getByRole("button", { name: "Revert last move" }));
      await later(0);
      expect(useGameStore.getState().moveHistory).toHaveLength(7);
      // The run is three again, but the clear and the best stand.
      await expectFullTime("First clear 2.Nf3 New best: 4");
      nextReply = 3;
      await playOn(3, 4);
      expect(notice()).toHaveTextContent(/^First clear 2\.Nf3$/);
      expect(bestToast()).toBeNull();
    });

    it("adds no new best while a notice is up", async () => {
      startAtTarget({ drillRecord: { bestRun: 4 } });
      await finishLine();
      await playOn(3, 4);
      expect(notice()).toHaveTextContent(/^First clear 2\.Nf3$/);
      deeperKind = { kind: "repeat" };
      await playOn(4, 5);
      expect(notice()).toHaveTextContent(/^First clear 2\.Nf3$/);
      expect(bestToast()).toBeNull();
    });

    it.each(["passes", "fails"])(
      "shows a clear earned by an answer that %s its Ghost review",
      async (outcome) => {
        reviewSrsBlunderMock.mockResolvedValue({
          blunder_id: 42,
          pass_streak: 0,
          priority: 0,
          next_expected_review: "2026-12-30T00:00:00Z",
        });
        startAtTarget({ drillRecord: { bestRun: 9 } });
        await playOn(0, 2);
        // The reply to the third move asks for the review; the fourth move answers it.
        replyOpensReview(2);
        await playOn(2, 3);
        await passCard();
        const release = holdNextSave();
        await playOn(3, 4);
        await gradeReview(outcome);
        await release();
        if (outcome === "fails") {
          expect(spotlight()).not.toBeNull();
          expect(notice()).toBeNull();
          fireEvent.click(spotlight()!);
          await later(SRS_FAIL_SHRINK_MS);
        } else {
          // Its own message is still on the board.
          expect(
            screen.getByText("Correct! You avoided your past mistake."),
          ).toBeInTheDocument();
        }
        expect(spotlight()).toBeNull();
        await expectFullTime("First clear 2.Nf3");
      },
    );

    it("keeps a new best that arrives during the repeated-mistake spotlight", async () => {
      reviewSrsBlunderMock.mockResolvedValue({
        blunder_id: 42,
        pass_streak: 0,
        priority: 0,
        next_expected_review: "2026-12-30T00:00:00Z",
      });
      deeperKind = { kind: "repeat" };
      startAtTarget({ drillRecord: { bestRun: 3 } });
      await playOn(0, 2);
      replyOpensReview(2);
      await playOn(2, 3);
      await passCard();
      const release = holdNextSave();
      await playOn(3, 4);
      await gradeReview("fails");
      await release();
      expect(spotlight()).not.toBeNull();
      expect(bestToast()).toBeNull();
      fireEvent.click(spotlight()!);
      await later(SRS_FAIL_SHRINK_MS);
      expect(spotlight()).toBeNull();

      act(() => useGameStore.setState({ viewIndex: null }));
      await playOn(4, 5);
      // The ghost's own message lasts three seconds.
      await later(3000);
      expect(bestToast()).not.toBeNull();
    });

    const resign = () => fireEvent.click(screen.getByTitle("Resign"));
    const cancel = () =>
      fireEvent.click(
        within(screen.getByRole("alertdialog")).getByRole("button", {
          name: "Cancel",
        }),
      );

    it("starts a new best over after a dialog interrupts it", async () => {
      startAtTarget({ drillRecord: { bestRun: 1 } });
      await playOn(0, 2);
      await later(NOTICE_MS - 1);
      expect(bestToast()).not.toBeNull();
      resign();
      expect(bestToast()).toBeNull();
      await later(NOTICE_MS);
      cancel();
      await later(NOTICE_MS - 1);
      expect(bestToast()).not.toBeNull();
      await later(1);
      expect(bestToast()).toBeNull();
    });

    it("waits for a dialog, and starts over after one interrupts it", async () => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await finishLine();
      const release = holdNextSave();
      await playOn(3, 4);
      resign();
      await release();
      await later(NOTICE_MS);
      expect(notice()).toBeNull();
      cancel();
      expect(notice()).toHaveTextContent("First clear 2.Nf3");

      await later(NOTICE_MS - 1);
      resign();
      expect(notice()).toBeNull();
      await later(NOTICE_MS);
      cancel();
      await expectFullTime("First clear 2.Nf3");
    });

    it("leaves nothing over the correction after a miss", async () => {
      // The best toast is still up when the third move misses.
      startAtTarget({ drillRecord: { bestRun: 1 } });
      await playOn(0, 2);
      expect(bestToast()).not.toBeNull();
      mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
        grade: "fail", bestMove: "f8c5", source: "position", lossCp: 61, evals: null,
      });
      await drop(MOVES[2]);
      await later(0);
      expect(useGameStore.getState().drillState).toBe("failed");
      expect(bestToast()).toBeNull();
    });

    it.each(["shown", "waiting"])("drops a %s notice after a miss", async (state) => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      if (state === "shown") await finishLine();
      else await playOn(0, 3);
      await playOn(3, 4);
      expect(notice() !== null).toBe(state === "shown");
      mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
        grade: "fail", bestMove: "e8g8", source: "position", lossCp: 61, evals: null,
      });
      await drop(MOVES[4]);
      await later(0);
      expect(useGameStore.getState().drillState).toBe("failed");
      expect(clearCard()).toBeNull();
      expect(notice()).toBeNull();
      // Nor does it come back if the strip does.
      act(() => useGameStore.setState({ drillState: "root_reached" }));
      expect(notice()).toBeNull();
    });

    it("ignores an answer that arrives while the player is leaving", async () => {
      startAtTarget({ drillRecord: { bestRun: 3 } });
      await finishLine();
      const release = holdNextSave();
      await playOn(3, 4);
      act(() => useGameStore.setState({ isLeavingDrill: true }));
      await release();
      act(() => useGameStore.setState({ isLeavingDrill: false }));
      expect(notice()).toBeNull();
      expect(bestToast()).toBeNull();
    });

    it("carries nothing over to the next drill", async () => {
      startAtTarget({ drillRecord: { bestRun: 9 } });
      await finishLine();
      await playOn(3, 4);
      expect(notice()).not.toBeNull();
      const release = holdNextSave();
      await playOn(4, 5);
      // Still showing the strip, so only the change of drill can remove the notice.
      act(() => useGameStore.setState({ sessionId: "next-drill" }));
      expect(screen.getByRole("region", { name: "Drill progress" })).toBeInTheDocument();
      expect(notice()).toBeNull();
      await release();
      expect(notice()).toBeNull();
    });
  });

  const pill = () => screen.queryByRole("group", { name: "Current variation" });

  it("follows the reply being answered and never names the player's next move", async () => {
    startAtTarget({
      drillVariations: {
        "after g1f3": { best_run: 2, clear_count: 0, missed_last_time: true },
      },
    });
    expect(pill()).toHaveTextContent(/^1\.e4.*New$/);
    await play(0, 1);
    expect(pill()).toHaveTextContent("2.Nf3");
    expect(pill()).toHaveTextContent("0 of 3 good moves");
    expect(pill()).toHaveTextContent(/Best 2\/3\s*Missed last time/);
    expect(pill()).not.toHaveTextContent("Nc6");
    await play(1, 2);
    expect(pill()).toHaveTextContent("3.Bc4");
    // 4.O-O is not a book reply, so the deepest open one stays.
    await play(2, 3);
    expect(pill()).toHaveTextContent("3.Bc4");
    expect(pill()).toHaveTextContent("1 of 3 good moves");
  });

  it("recaps the run, the deeper changes and this page's clears after a miss", async () => {
    startAtTarget({
      drillVariations: {
        // Two good moves follow 3.Bc4 below, one more than before.
        "after f1c4": { best_run: 1, clear_count: 0, missed_last_time: false },
      },
    });
    await play(0, 3);
    // 3...Be7 is the fourth good move; the fifth misses.
    await play(3, 4);
    mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
      grade: "fail", bestMove: "d7d6", source: "position", lossCp: 61, evals: null,
    });
    await drop(["a7", "a6"]);
    await waitFor(() => expect(useGameStore.getState().drillState).toBe("failed"));
    const panel = screen.getByRole("region", { name: /drill stopped/i });
    for (const text of [
      "King's Pawn Game, 1.e4",
      "4 good moves · previous best 2",
      "1 new variation cleared · 1 personal best improved",
      "This session: 2 cleared, 2 new",
    ]) {
      expect(within(panel).getByText(text)).toBeInTheDocument();
    }
    // The pill belongs to play.
    expect(pill()).toBeNull();
  });

  it("offers no clear when the target's ply is unknown", async () => {
    startAtTarget({ drillRootReachedPly: null });
    await play(0, 3);
    expect(clearDrillMock).not.toHaveBeenCalled();
    expect(screen.queryByText(/good moves/)).not.toBeInTheDocument();
  });

  it("keeps the clear after a miss and makes Again the main action", async () => {
    startAtTarget();
    await play(0, 3);
    await missNext();
    expect(failDrillMock).toHaveBeenCalledWith("drill-finish", "accuracy", 0, {
      acceptedPly: 6,
      missLossCp: 61,
    });
    const panel = screen.getByRole("region", { name: /drill stopped/i });
    expect(within(panel).getByText("Line cleared")).toBeInTheDocument();
    expect(drillCorrectionMoves()).toEqual(["You: Be7 (+0.81)", "Best: d6 (+0.20)"]);
    expect(
      within(panel).getByText("Loss: 61 cp · limit 25 cp"),
    ).toBeInTheDocument();
    expect(useGameStore.getState().drillClearStatus).toBe("saved");
  });

  it("never presents an unsaved clear as saved, and retries it before the drill ends", async () => {
    startAtTarget();
    clearDrillMock.mockReset();
    clearDrillMock.mockRejectedValue(new TypeError("network down"));
    await play(0, 3);
    expect(await screen.findByText(/could not be saved/)).toBeInTheDocument();
    expect(screen.queryByText(/cleared/i)).not.toBeInTheDocument();
    expect(clearCard()).toBeNull();

    await missNext();
    // One retry, and the drill still ended.
    expect(clearDrillMock).toHaveBeenCalledTimes(2);
    expect(clearDrillMock.mock.invocationCallOrder[1]).toBeLessThan(
      failDrillMock.mock.invocationCallOrder[0],
    );
    const panel = screen.getByRole("region", { name: /drill stopped/i });
    expect(within(panel).queryByText("Line cleared")).not.toBeInTheDocument();
  });

  it("retries the line while the score is still updating", async () => {
    startAtTarget();
    await play(0, 3);
    await missNext();
    // The stop leaves reconciliation pending, so Again waits.
    fireEvent.click(
      screen.getByRole("button", { name: /updating score before/i }),
    );
    expect(startDrillMock).not.toHaveBeenCalled();

    startDrillMock.mockReturnValueOnce(new Promise(() => undefined));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Retry this line" }));
    });
    await waitFor(() => expect(startDrillMock).toHaveBeenCalledTimes(1));
    expect(startDrillMock).toHaveBeenCalledWith(
      expect.objectContaining({
        retry_of_session_id: "drill-finish",
        opening_key: E4_FEN,
        player_color: "black",
        engine_elo: 1500,
        strictness_cp: 25,
      }),
    );
  });

  it("offers no Retry against a server that cannot replay a line", async () => {
    startAtTarget({ drillRecord: null });
    await play(0, 3);
    expect(
      await screen.findByText("Cleared · 3 good moves"),
    ).toBeInTheDocument();
    await missNext();
    expect(
      screen.queryByRole("button", { name: "Retry this line" }),
    ).not.toBeInTheDocument();
  });

  it("accepts no move once the player is leaving a cleared drill", async () => {
    startAtTarget();
    await play(0, 3);
    let finishUpload!: () => void;
    uploadSessionMovesMock.mockReturnValueOnce(
      new Promise((resolve) => {
        finishUpload = () => resolve({ moves_inserted: 0 });
      }),
    );
    startDrillMock.mockReturnValueOnce(new Promise(() => undefined));
    const strip = await screen.findByRole("region", { name: "Drill progress" });
    await act(async () => {
      fireEvent.click(within(strip).getByRole("button", { name: "Again" }));
    });
    await waitFor(() => expect(uploadSessionMovesMock).toHaveBeenCalled());
    await drop(MOVES[3]);
    expect(useGameStore.getState().moveHistory).toHaveLength(7);

    await act(async () => finishUpload());
    await waitFor(() =>
      expect(abandonDrillMock).toHaveBeenCalledWith("drill-finish", 0, 6),
    );
  });

  it("does not open the setup screen for Again while a resign is finishing", async () => {
    startAtTarget();
    await play(0, 3);
    const strip = await screen.findByRole("region", { name: "Drill progress" });
    act(() => useGameStore.setState({ isLeavingDrill: true }));
    const again = within(strip).getByRole("button", { name: "Again" });
    expect(again).toBeDisabled();
    fireEvent.click(again);
    expect(startDrillMock).not.toHaveBeenCalled();
    act(() => useGameStore.setState({ isLeavingDrill: false }));
    expect(again).toBeEnabled();
  });

  it.each([true, false])("counts perfect moves in games only (drill: %s)", async (isDrill) => {
    startAtTarget(
      isDrill ? {} : { drillOpeningKey: null, drillState: null, isRated: true },
    );
    act(() => {
      useGameStore.setState({
        moveHistory: [
          { san: "e4", uci: "e2e4", fen: E4_FEN },
          { san: "e5", uci: "e7e5", fen: E4_FEN },
        ],
      });
      gameAnalysisStore.getState().resolveAnalysis(1, {
        id: "best",
        move: "e7e5",
        bestMove: "e7e5",
        bestEval: 0,
        playedEval: 0,
        currentPositionEval: 0,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 1,
        delta: 0,
        classification: "best",
        blunder: false,
        recordable: false,
      });
    });
    const badge = () => screen.queryByLabelText(/^perfect streak/i);
    if (isDrill) {
      await act(async () => {});
      expect(badge()).not.toBeInTheDocument();
    } else {
      await waitFor(() => expect(badge()).toBeInTheDocument());
    }
  });

  describe("replies below the opening", () => {
    const FOCUS = { fen: "after 2.Nf3", line: ["e2e4", "e7e5", "g1f3"] };
    const ASSIGNMENT = {
      anchor: makeReplyTree().anchor,
      focus: FOCUS,
      fallback_reason: null,
      target: {
        position_fen: E4_FEN,
        parent_fen: STARTING_FEN,
        uci: "e2e4",
        san: "e4",
        name: "King's Pawn Game",
      },
      route: ["e2e4"],
      guide_sans: ["e4"],
    };
    const STARTED = {
      session_id: "next-drill",
      move_line_revision: 0,
      mode: "drill",
      drill_state: "active",
      opening_key: E4_FEN,
      opening_name: "King's Pawn Game",
      opening_family: "King's Pawn Game",
      eco: "B00",
      depth: 1,
      player_color: "black",
      strictness_cp: 25,
      reply_tree_version: 1,
    };

    beforeEach(() => {
      getDrillReplyTreeMock.mockReset();
      getDrillReplyTreeMock.mockImplementation(async () => makeReplyTree());
      useDrillReviewStore.getState().clear();
      useDrillAnalysisStore.setState({ snapshot: null });
      mockLocation = { state: null, pathname: "/play" };
    });

    const startWithTree = (overrides: Record<string, unknown> = {}) =>
      startAtTarget({ drillReplyTreeVersion: 1, ...overrides });
    // Next waits for this drill's score.
    const settleScore = () =>
      act(() => {
        const state = useGameStore.getState();
        state.applyPolledOpeningDelta(state.sessionId!, [], state.openingDeltaPollToken);
      });
    const missFirst = async () => {
      mockCoordinator.waitForDrillGrade.mockResolvedValueOnce({
        grade: "fail",
        bestMove: "c7c5",
        source: "position",
        lossCp: 61,
        evals: { playedCp: 81, bestCp: 20 },
      });
      await drop(MOVES[0]);
      await waitFor(() =>
        expect(useGameStore.getState().drillState).toBe("failed"),
      );
      settleScore();
    };
    const exhausted = () =>
      new ApiError("Request failed", {
        status: 422,
        details: { error_code: "DRILL_FOCUS_EXHAUSTED" },
      });
    const tab = (name: "Moves" | "Replies") => screen.getByRole("tab", { name });
    const clickButton = async (name: string | RegExp) => {
      const target = await screen.findByRole("button", { name });
      await act(async () => {
        fireEvent.click(target);
      });
    };
    const openReplies = async () => {
      fireEvent.click(tab("Replies"));
      await screen.findByRole("button", { name: /^2\.Bc4/ });
    };
    const pick = async (reply: RegExp) => {
      await clickButton(reply);
      await clickButton("Drill this reply");
      await clickButton("Start");
    };
    const schedule = () => startDrillMock.mock.lastCall![0].schedule;
    const isBoardLive = () =>
      screen.getByTestId("chessboard").getAttribute("data-allow-dragging") === "true";
    const expectNoSettings = () =>
      expect(screen.queryByRole("button", { name: /start drill/i })).toBeNull();
    const expectNoResignBanner = () => {
      expect(screen.queryByText(/drill abandoned/i)).toBeNull();
      expect(screen.queryByText(/resigned/i)).toBeNull();
      expect(document.querySelector(".has-banner")).toBeNull();
    };

    it("ends a cleared drill for its replies and keeps the clear on Moves", async () => {
      startWithTree();
      await play(0, 3);
      expect(screen.queryByRole("tab")).toBeNull();
      await clickButton(/see replies/i);

      await waitFor(() => expect(tab("Replies")).toHaveFocus());
      expect(tab("Replies")).toHaveAttribute("aria-selected", "true");
      expect(await screen.findByRole("button", { name: /^2\.Bc4/ })).toBeInTheDocument();
      expect(abandonDrillMock).toHaveBeenCalledTimes(1);
      expect(startDrillMock).not.toHaveBeenCalled();
      expectNoResignBanner();

      fireEvent.click(tab("Moves"));
      const result = screen.getByRole("region", { name: /^drill finished/i });
      expect(result).toHaveTextContent(/3 good moves/);
      expect(result).toHaveTextContent(/This session: 1 cleared/);
      expect(isBoardLive()).toBe(false);
      fireEvent.click(tab("Replies"));
      expect(getDrillReplyTreeMock).toHaveBeenCalledExactlyOnceWith("drill-finish");
    });

    it("does not end a drill whose latest move is still being graded", async () => {
      startWithTree();
      await play(0, 3);
      const seeReplies = await screen.findByRole("button", { name: /see replies/i });
      expect(seeReplies).toBeEnabled();
      mockCoordinator.waitForDrillGrade.mockReturnValueOnce(new Promise(() => {}));
      await drop(MOVES[3]);
      expect(seeReplies).toBeDisabled();
    });

    it("goes straight from a clear to the next drill without reading the replies", async () => {
      startWithTree();
      await play(0, 3);
      startDrillMock.mockResolvedValueOnce(STARTED);
      await clickButton("Again");
      await waitFor(() =>
        expect(useGameStore.getState().sessionId).toBe("next-drill"),
      );
      expect(getDrillReplyTreeMock).not.toHaveBeenCalled();
      expect(screen.queryByRole("tab")).toBeNull();
    });

    it("keeps the clear when the next drill cannot start", async () => {
      startWithTree();
      await play(0, 3);
      startDrillMock.mockRejectedValueOnce(new Error("offline"));
      await clickButton("Again");

      expect(tab("Moves")).toHaveAttribute("aria-selected", "true");
      const result = screen.getByRole("region", { name: /^drill finished/i });
      expect(result).toHaveTextContent("offline");
      expect(result).toHaveTextContent(/3 good moves/);
      expectNoResignBanner();
      expectNoSettings();
      expect(isBoardLive()).toBe(false);
      await openReplies();
      expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(1);
      expect(abandonDrillMock).toHaveBeenCalledTimes(1);
    });

    it("lets a stopped drill's replies be read without leaving it", async () => {
      startWithTree();
      await missFirst();
      expect(tab("Moves")).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("region", { name: /^drill stopped/i })).toBeInTheDocument();
      await openReplies();
      await clickButton(/^2\.Bc4/);
      await clickButton("Drill this reply");
      await clickButton("Cancel");
      expect(abandonDrillMock).not.toHaveBeenCalled();
      expect(startDrillMock).not.toHaveBeenCalled();
      expect(useGameStore.getState().drillState).toBe("failed");
      // Nothing in the view that is not shown can be reached.
      expect(screen.queryByRole("region", { name: /^drill stopped/i })).toBeNull();
    });

    it("recovers the miss, the tab and the pick when that drill cannot start", async () => {
      startWithTree();
      await missFirst();
      const correction = screen.getByRole("region", { name: /^drill stopped/i }).textContent;
      await openReplies();
      startDrillMock.mockRejectedValueOnce(new Error("offline"));
      await pick(/^2\.Bc4/);

      expect(tab("Replies")).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("alert")).toHaveTextContent("offline");
      expect(screen.getByRole("group", { name: "Drill 2.Bc4" })).toBeInTheDocument();
      expectNoResignBanner();
      expectNoSettings();
      expect(isBoardLive()).toBe(false);
      fireEvent.click(tab("Moves"));
      expect(
        screen.getByRole("region", { name: /^drill stopped/i }).textContent,
      ).toBe(correction);
      expect(useDrillAnalysisStore.getState().snapshot).toMatchObject({
        sourceSessionId: "drill-finish",
        warning: expect.any(String),
      });

      // Its review is the saved one, and opening it does not end the drill again.
      mockNavigate.mockClear();
      await clickButton("Analyze");
      expect(mockNavigate).toHaveBeenCalledWith("/drill-analysis");

      fireEvent.click(tab("Replies"));
      startDrillMock.mockResolvedValueOnce(STARTED);
      await clickButton("Start");
      await waitFor(() =>
        expect(useGameStore.getState().sessionId).toBe("next-drill"),
      );
      expect(abandonDrillMock).toHaveBeenCalledTimes(1);
      expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(1);
      expect(useDrillReviewStore.getState().review).toBeNull();
      expect(screen.queryByRole("tab")).toBeNull();
    });

    it("sends the picked reply or the explored position, without waiting for the score", async () => {
      startWithTree();
      await missFirst();
      act(() =>
        useGameStore.getState().setTerminalOpeningDelta("drill-finish", null),
      );
      await clickButton("Updating score before another drill");
      expect(startDrillMock).not.toHaveBeenCalled();

      await openReplies();
      const [{ replies }] = makeReplyTree().groups;
      startDrillMock.mockRejectedValue(new Error("offline"));
      await pick(/^2\.Bc4/);
      expect(startDrillMock.mock.lastCall![0]).toMatchObject({
        opening_key: E4_FEN,
        player_color: "black",
        strictness: "standard",
        strictness_cp: 25,
      });
      expect(schedule()).toEqual({
        kind: "explicit",
        reply: replies[1].pick,
        focus: null,
      });

      await clickButton(/^2\.Nf3/);
      await clickButton("Explore deeper from 2.Nf3");
      expect(schedule()).toEqual({ kind: "next", focus: replies[0].focus_option });
    });

    it("does not start twice on a double click", async () => {
      startWithTree();
      await missFirst();
      await openReplies();
      await clickButton(/^2\.Bc4/);
      await clickButton("Drill this reply");
      startDrillMock.mockResolvedValue(STARTED);
      const start = screen.getByRole("button", { name: "Start" });
      await act(async () => {
        start.click();
        start.click();
      });
      await waitFor(() =>
        expect(useGameStore.getState().sessionId).toBe("next-drill"),
      );
      expect(startDrillMock).toHaveBeenCalledTimes(1);
      expect(abandonDrillMock).toHaveBeenCalledTimes(1);
    });

    it("stops offering an exhausted position instead of practicing something else", async () => {
      startWithTree();
      await missFirst();
      await openReplies();
      startDrillMock.mockRejectedValueOnce(
        exhausted(),
      );
      await clickButton(/^2\.Nf3/);
      await clickButton("Explore deeper from 2.Nf3");
      expect(screen.getByRole("alert")).toHaveTextContent("2.Nf3");
      expect(screen.getByRole("button", { name: /^explore deeper/i })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Drill this reply" })).toBeEnabled();
      expect(startDrillMock).toHaveBeenCalledTimes(1);
    });

    it("keeps the focus for the next drill until the player goes back to the opening", async () => {
      startWithTree({ drillAssignment: ASSIGNMENT });
      expect(screen.getByRole("group", { name: "Practice focus" })).toHaveTextContent(
        "2.Nf3",
      );
      await missFirst();
      startDrillMock.mockRejectedValue(new Error("offline"));
      await clickButton("Next variation");
      expect(schedule()).toEqual({ kind: "next", focus: FOCUS });

      const requests = startDrillMock.mock.calls.length;
      await clickButton("Back to King's Pawn Game");
      expect(screen.queryByRole("group", { name: "Practice focus" })).toBeNull();
      expect(startDrillMock).toHaveBeenCalledTimes(requests);
      expect(useGameStore.getState().drillAssignment?.focus).toEqual(FOCUS);
      await clickButton("Next variation");
      expect(schedule()).toEqual({ kind: "next", focus: null });
    });

    it("offers the way back when the focus itself has nothing left", async () => {
      startWithTree({ drillAssignment: ASSIGNMENT });
      await missFirst();
      startDrillMock.mockRejectedValueOnce(
        exhausted(),
      );
      await clickButton("Next variation");
      const result = screen.getByRole("region", { name: /^drill stopped/i });
      const next = within(result).getByRole("button", { name: "Next variation" });
      expect(next).toBeDisabled();
      expect(startDrillMock).toHaveBeenCalledTimes(1);
      fireEvent.click(
        within(result).getByRole("button", { name: "Back to King's Pawn Game" }),
      );
      expect(next).toBeEnabled();
    });

    it("keeps the focus only for a pick inside it", async () => {
      const tree = makeReplyTree();
      tree.groups[0].replies[1].within_focus = false;
      getDrillReplyTreeMock.mockResolvedValue(tree);
      startWithTree({ drillAssignment: ASSIGNMENT });
      await missFirst();
      await openReplies();
      startDrillMock.mockRejectedValue(new Error("offline"));
      await pick(/^3\.Bb5/);
      expect(schedule()).toMatchObject({ kind: "explicit", focus: FOCUS });
      await pick(/^2\.Bc4/);
      expect(schedule()).toMatchObject({ kind: "explicit", focus: null });
      // Nothing started, so the player is still in the focus.
      expect(screen.getByRole("group", { name: "Practice focus" })).toBeInTheDocument();
    });

    const resign = async () => {
      startWithTree({ drillAssignment: ASSIGNMENT });
      fireEvent.click(screen.getByRole("button", { name: /resign/i }));
      fireEvent.click(await screen.findByText("Resign"));
    };
    const mate = async () => {
      naturalEndDrillMock.mockResolvedValue({
        session_id: "drill-finish",
        drill_state: "failed",
        terminal_reason: "natural_end",
        opening_score_changes: null,
      });
      startWithTree({
        drillAssignment: ASSIGNMENT,
        // After 1.f3 e5 2.g4 there is 2...Qh4#.
        liveFen: "rnbqkbnr/pppp1ppp/8/4p3/6P1/5P2/PPPPP2P/RNBQKBNR b KQkq g3 0 2",
        moveHistory: [],
        drillRootReachedPly: 0,
      });
      await drop(["d8", "h4"]);
    };
    const endings = [
      { ending: "a resignation", end: resign, leaves: 1 },
      { ending: "a natural end", end: mate, leaves: 0 },
    ];
    const reachBanner = async (end: () => Promise<void>) => {
      await end();
      await waitFor(() => expect(useGameStore.getState().isGameActive).toBe(false));
      settleScore();
      expect(await screen.findByRole("tab", { name: "Moves" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      return document.querySelector(".game-end-banner")!;
    };

    it.each(endings)(
      "keeps the result banner of $ending when a pick from the replies fails",
      async ({ end, leaves }) => {
        const banner = await reachBanner(end);
        const text = banner.textContent;

        await clickButton(/see replies/i);
        await waitFor(() => expect(tab("Replies")).toHaveFocus());
        startDrillMock.mockRejectedValue(new Error("offline"));
        await pick(/^2\.Bc4/);
        expect(schedule()).toMatchObject({ kind: "explicit" });
        expect(screen.getByRole("alert")).toHaveTextContent("offline");
        expect(screen.getByRole("group", { name: "Drill 2.Bc4" })).toBeInTheDocument();

        await clickButton(/^2\.Nf3/);
        await clickButton("Explore deeper from 2.Nf3");
        expect(schedule()).toMatchObject({ kind: "next" });
        expect(screen.getByRole("alert")).toHaveTextContent("offline");
        expect(screen.getByRole("button", { name: /^2\.Nf3/ })).toHaveAttribute(
          "aria-expanded",
          "true",
        );

        expect(startDrillMock).toHaveBeenCalledTimes(2);
        expect(document.querySelector(".game-end-banner")!.textContent).toBe(text);
        expect(useDrillReviewStore.getState().review?.finished).toBeNull();
        expectNoSettings();
        expect(isBoardLive()).toBe(false);
        expect(abandonDrillMock).toHaveBeenCalledTimes(leaves);
        expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(1);
      },
    );

    // The banner stays on screen beside either tab.
    it.each(
      endings.flatMap((ending) =>
        (["Moves", "Replies"] as const).map((open) => ({ ...ending, open })),
      ),
    )(
      "shows on $open why the banner's next drill could not start after $ending",
      async ({ end, open }) => {
        const banner = await reachBanner(end);
        if (open === "Replies") await openReplies();
        const next = () =>
          within(banner as HTMLElement).getByRole("button", { name: "Next variation" });
        const clickNext = () =>
          act(async () => {
            fireEvent.click(next());
          });

        startDrillMock.mockRejectedValueOnce(new Error("offline"));
        await clickNext();
        expect(tab(open)).toHaveAttribute("aria-selected", "true");
        expect(screen.getByRole("alert")).toHaveTextContent("offline");
        expect(next()).toBeEnabled();
        expectNoSettings();

        startDrillMock.mockRejectedValueOnce(exhausted());
        await clickNext();
        expect(next()).toBeDisabled();
        // It is out of use on both tabs, so both say why.
        for (const name of ["Moves", "Replies", open] as const) {
          fireEvent.click(tab(name));
          expect(await screen.findByRole("alert")).toHaveTextContent("2.Nf3");
        }
      },
    );

    it("shows the banner's error on the tab the player has moved to meanwhile", async () => {
      const banner = await reachBanner(resign);
      let fail!: (error: Error) => void;
      startDrillMock.mockReturnValueOnce(
        new Promise((_, reject) => {
          fail = reject;
        }),
      );
      await act(async () => {
        fireEvent.click(
          within(banner as HTMLElement).getByRole("button", { name: "Next variation" }),
        );
      });
      fireEvent.click(tab("Replies"));
      await act(async () => fail(new Error("offline")));
      expect(screen.getByRole("alert")).toHaveTextContent("offline");
    });

    it("starts the next drill without waiting for the missed move's evaluation", async () => {
      startWithTree();
      await missFirst();
      mockCoordinator.waitForAnalysis.mockClear();
      mockCoordinator.waitForAnalysis.mockReturnValue(new Promise(() => {}));
      startDrillMock.mockResolvedValueOnce(STARTED);
      await clickButton("Again");
      await waitFor(() =>
        expect(useGameStore.getState().sessionId).toBe("next-drill"),
      );
    });

    it("comes back from the analysis to the same tab, selection and replies", async () => {
      startWithTree();
      await missFirst();
      await openReplies();
      await clickButton(/^2\.Bc4/);
      fireEvent.click(tab("Moves"));
      fireEvent.click(tab("Replies"));
      // The way through "Analyze" is covered elsewhere; this is the state it leaves.
      cleanup();
      act(() =>
        useGameStore.setState({
          isGameActive: false,
          drillState: "abandoned",
          gameResult: { type: "resign", message: "Drill abandoned." },
        }),
      );
      useDrillAnalysisStore.getState().setSnapshot({
        moves: [],
        positionAnalysis: {},
        playerColor: "black",
        initialMoveIndex: 0,
        sourceSessionId: "drill-finish",
      });
      mockLocation = {
        state: { returnFromDrillAnalysis: { sourceSessionId: "drill-finish" } },
        pathname: "/play",
      };
      render(<ChessGame />);
      expect(tab("Replies")).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("button", { name: /^2\.Bc4/ })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      await act(async () => {});
      expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(1);
    });

    it.each([null, 2])("offers no replies with tree version %s", async (version) => {
      startWithTree({ drillReplyTreeVersion: version });
      await play(0, 3);
      expect(screen.queryByRole("button", { name: /see replies/i })).toBeNull();
      await missNext();
      settleScore();
      expect(screen.queryByRole("tab")).toBeNull();
      expect(screen.getByRole("button", { name: "Again" })).toBeEnabled();
      expect(getDrillReplyTreeMock).not.toHaveBeenCalled();
    });

    it("keeps everything else usable when the replies cannot be read", async () => {
      getDrillReplyTreeMock.mockRejectedValueOnce(new Error("gone"));
      startWithTree();
      await missFirst();
      expect(screen.getByRole("button", { name: "Again" })).toBeEnabled();
      fireEvent.click(tab("Replies"));
      await clickButton("Try again");
      expect(await screen.findByRole("button", { name: /^2\.Bc4/ })).toBeInTheDocument();
      expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(2);
    });
  });
});
