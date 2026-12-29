import { describe, it, expect, vi, beforeEach } from "vitest";
import { Chess } from "chess.js";
import { renderHook, act } from "@testing-library/react";
import type { TargetBlunderSrs } from "../utils/api";
import type { MoveRecord } from "../components/chess-game/domain/movePresentation";
import { FALLBACK_SEARCH } from "../components/chess-game/domain/fallbackStrength";
import type { ResolvedReview } from "../components/chess-game/types";
import type { DecisionOwner } from "../services/DecisionOwner";
import { useGameStore } from "../stores/useGameStore";
import { playMoveSound } from "../utils/moveSound";
import {
  useChessGameController,
  type PlayerMoveApplyResult,
} from "./useChessGameController";
import type { EvaluationResult } from "./useStockfishEngine";

vi.mock("../utils/moveSound", () => ({
  playMoveSound: vi.fn(),
}));

const initialStoreState = useGameStore.getInitialState();

/** A finished local-engine search: its best move and each move's centipawns. */
const completedSearch = (
  move: string,
  scores: Record<string, number> = { [move]: 0 },
): EvaluationResult => ({
  move,
  raw: `bestmove ${move}`,
  snapshot: {
    requestId: "search",
    fen: "",
    bestMove: move,
    lines: Object.entries(scores).map(([uci, value], index) => ({
      multipv: index + 1,
      pv: [uci],
      score: { type: "cp", value },
    })),
    limit: { type: "depth", value: FALLBACK_SEARCH.depth },
    multipv: FALLBACK_SEARCH.multipv,
    searchmoves: null,
  },
});

/** Spy standing in for the coordinator-owned DecisionOwner — the controller only
 *  calls registerBlunderContext / registerSrsReview on it (g-2m0p). */
const createDecisionOwnerSpy = () => ({
  registerBlunderContext: vi.fn(),
  registerSrsReview: vi.fn(),
});
type DecisionOwnerSpy = ReturnType<typeof createDecisionOwnerSpy>;

type SetupOptions = {
  chess?: Chess;
  playerColor?: "white" | "black";
  blunderReviewId?: number | null;
  blunderReviewSrs?: TargetBlunderSrs | null;
  blunderTargetFen?: string | null;
  resolvedReview?: ResolvedReview | null;
  moveHistory?: MoveRecord[];
  sessionId?: string | null;
  isGameActive?: boolean;
  drillOpeningKey?: string | null;
  drillState?: "active" | "root_reached" | null;
  decisionOwner?: DecisionOwnerSpy;
  /** What the injected root confirmation resolves to. */
  confirmDrillRootResult?: boolean;
  /** Whether the barrier reads as engaged (blocks player moves). */
  isDrillRootConfirmPending?: boolean;
};

const createSetup = ({
  chess = new Chess(),
  playerColor = "white",
  blunderReviewId = null,
  blunderReviewSrs = null,
  blunderTargetFen = null,
  resolvedReview = null,
  moveHistory = [],
  sessionId = "session-1",
  isGameActive = true,
  drillOpeningKey = null,
  drillState = null,
  decisionOwner = createDecisionOwnerSpy(),
  confirmDrillRootResult = true,
  isDrillRootConfirmPending: rootConfirmPending = false,
}: SetupOptions = {}) => {
  // Set up store state
  useGameStore.setState({
    ...initialStoreState,
    playerColor,
    sessionId,
    isGameActive,
    drillOpeningKey,
    drillState,
    liveFen: chess.fen(),
    moveHistory: [...moveHistory],
  });

  const markSkipped = vi.fn();
  const setEngineMessage = vi.fn();
  const setBlunderAlert = vi.fn();
  const setBlunderReviewId = vi.fn();
  const setBlunderReviewSrs = vi.fn();
  const setBlunderTargetFen = vi.fn();
  const setShowGhostInfo = vi.fn();
  const setResolvedReview = vi.fn();
  const analyzeMove = vi.fn();
  const evaluatePosition = vi.fn().mockResolvedValue({ move: "(none)", raw: "" });
  const handleGameEnd = vi.fn().mockResolvedValue(undefined);
  const clearMoveHighlights = vi.fn();
  const confirmDrillRoot = vi.fn().mockResolvedValue(confirmDrillRootResult);
  const isDrillRootConfirmPending = vi.fn(() => rootConfirmPending);

  const { result } = renderHook(() =>
    useChessGameController({
      chess,
      blunderReviewId,
      blunderReviewSrs,
      blunderTargetFen,
      decisionOwner: decisionOwner as unknown as DecisionOwner,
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
      handleGameEnd,
      clearMoveHighlights,
      confirmDrillRoot,
      isDrillRootConfirmPending,
    })
  );

  return {
    result,
    chess,
    confirmDrillRoot,
    isDrillRootConfirmPending,
    decisionOwner,
    markSkipped,
    setEngineMessage,
    setBlunderAlert,
    setBlunderReviewId,
    setBlunderReviewSrs,
    setBlunderTargetFen,
    setShowGhostInfo,
    setResolvedReview,
    analyzeMove,
    evaluatePosition,
    handleGameEnd,
    clearMoveHighlights,
  };
};

beforeEach(() => {
  useGameStore.setState(initialStoreState, true);
  vi.mocked(playMoveSound).mockReset();
});

describe("useChessGameController", () => {
  it("applies a player move and records analysis context", () => {
    const {
      result,
      chess,
      decisionOwner,
      analyzeMove,
      markSkipped,
      clearMoveHighlights,
      setBlunderAlert,
    } = createSetup();
    const startingFen = chess.fen();

    let moveResult: PlayerMoveApplyResult = {
      applied: false,
    };
    act(() => {
      moveResult = result.current.applyPlayerMove("e2", "e4");
    });

    expect(moveResult.applied).toBe(true);

    expect(clearMoveHighlights).toHaveBeenCalledTimes(1);
    expect(setBlunderAlert).toHaveBeenCalledWith(null);

    const store = useGameStore.getState();
    expect(store.moveHistory.length).toBe(1);
    expect(store.moveHistory[0]?.uci).toBe("e2e4");
    expect(store.viewIndex).toBeNull();

    expect(analyzeMove).toHaveBeenCalledWith(
      startingFen,
      "e2e4",
      "white",
      0,
      20,
    );
    expect(decisionOwner.registerBlunderContext).toHaveBeenCalledTimes(1);
    expect(decisionOwner.registerBlunderContext).toHaveBeenCalledWith(
      "analysis-0-e2e4",
      expect.objectContaining({ moveUci: "e2e4", moveIndex: 0 }),
    );
    // analyzeMove returned undefined (mock) → synthetic id → markSkipped emitted
    // after the context was registered (K3).
    expect(markSkipped).toHaveBeenCalledWith(0, "analysis-0-e2e4");
  });

  it("captures pending SRS review metadata for targeted player moves", () => {
    const chess = new Chess();
    const {
      result,
      decisionOwner,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
    } = createSetup({
      chess,
      blunderReviewId: 42,
      blunderTargetFen: chess.fen(),
    });

    let moveResult: PlayerMoveApplyResult = {
      applied: false,
    };
    act(() => {
      moveResult = result.current.applyPlayerMove("e2", "e4");
    });

    expect(moveResult.applied).toBe(true);
    expect(decisionOwner.registerSrsReview).toHaveBeenCalledWith(
      expect.any(String),
      {
        sessionId: "session-1",
        blunderId: 42,
        moveIndex: 0,
        userMoveSan: "e4",
        srs: null,
        srsDecisionId: expect.any(String),
      },
    );
    expect(setBlunderReviewId).toHaveBeenCalledWith(null);
    expect(setBlunderReviewSrs).toHaveBeenCalledWith(null);
    expect(setBlunderTargetFen).toHaveBeenCalledWith(null);
  });

  it("sets resolvedReview to pending synchronously when clearing blunder review", () => {
    const chess = new Chess();
    const {
      result,
      setResolvedReview,
    } = createSetup({
      chess,
      blunderReviewId: 42,
      blunderTargetFen: chess.fen(),
    });

    act(() => {
      result.current.applyPlayerMove("e2", "e4");
    });

    expect(setResolvedReview).toHaveBeenCalledWith({
      analysisId: expect.any(String),
      moveIndex: 0,
      result: "pending",
    });
  });

  it("registers each targeted SRS review on the owner without overwriting", () => {
    const decisionOwner = createDecisionOwnerSpy();

    const firstChess = new Chess();
    const first = createSetup({
      chess: firstChess,
      blunderReviewId: 42,
      blunderTargetFen: firstChess.fen(),
      sessionId: "session-1",
      decisionOwner,
    });
    first.analyzeMove.mockReturnValueOnce("analysis-one");

    act(() => {
      first.result.current.applyPlayerMove("e2", "e4");
    });

    const secondChess = new Chess();
    secondChess.move("d4");
    const second = createSetup({
      chess: secondChess,
      blunderReviewId: 99,
      blunderTargetFen: secondChess.fen(),
      sessionId: "session-2",
      moveHistory: [{ san: "d4", fen: secondChess.fen(), uci: "d2d4" }],
      decisionOwner,
    });
    second.analyzeMove.mockReturnValueOnce("analysis-two");

    act(() => {
      second.result.current.applyPlayerMove("g8", "f6");
    });

    expect(decisionOwner.registerSrsReview.mock.calls).toEqual([
      [
        "analysis-one",
        expect.objectContaining({
          sessionId: "session-1",
          blunderId: 42,
          moveIndex: 0,
          userMoveSan: "e4",
        }),
      ],
      [
        "analysis-two",
        expect.objectContaining({
          sessionId: "session-2",
          blunderId: 99,
          moveIndex: 1,
          userMoveSan: "Nf6",
        }),
      ],
    ]);
  });

  it("clears a targeted review without pending UI when session id is missing", () => {
    const chess = new Chess();
    const {
      result,
      decisionOwner,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
    } = createSetup({
      chess,
      blunderReviewId: 42,
      blunderTargetFen: chess.fen(),
      sessionId: null,
    });

    act(() => {
      result.current.applyPlayerMove("e2", "e4");
    });

    expect(decisionOwner.registerSrsReview).not.toHaveBeenCalled();
    expect(setBlunderReviewId).toHaveBeenCalledWith(null);
    expect(setBlunderReviewSrs).toHaveBeenCalledWith(null);
    expect(setBlunderTargetFen).toHaveBeenCalledWith(null);
    expect(setResolvedReview).not.toHaveBeenCalledWith(
      expect.objectContaining({ result: "pending" }),
    );
  });

  it("clears stale review targeting instead of grading a hidden review", () => {
    const {
      result,
      decisionOwner,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
    } = createSetup({ blunderReviewId: 42 });

    act(() => {
      result.current.applyPlayerMove("e2", "e4");
    });

    expect(decisionOwner.registerSrsReview).not.toHaveBeenCalled();
    expect(setBlunderReviewId).toHaveBeenCalledWith(null);
    expect(setBlunderReviewSrs).toHaveBeenCalledWith(null);
    expect(setBlunderTargetFen).toHaveBeenCalledWith(null);
    expect(setResolvedReview).not.toHaveBeenCalledWith(
      expect.objectContaining({ result: "pending" }),
    );
  });

  it("clears previous resolvedReview on next move", () => {
    const {
      result,
      setResolvedReview,
    } = createSetup({
      resolvedReview: {
        analysisId: "analysis-0-e2e4",
        moveIndex: 0,
        result: "pass",
      },
    });

    act(() => {
      result.current.applyPlayerMove("e2", "e4");
    });

    expect(setResolvedReview).toHaveBeenCalledWith(null);
  });

  it("rejects drop moves when interaction preconditions fail", () => {
    // Set viewIndex to non-null so isViewingLive is false
    const { result, analyzeMove } = createSetup();
    useGameStore.setState({ viewIndex: 0 });

    let dropResult: PlayerMoveApplyResult = {
      applied: false,
    };
    act(() => {
      dropResult = result.current.handleDrop("e2", "e4");
    });

    expect(dropResult.applied).toBe(false);
    expect(analyzeMove).not.toHaveBeenCalled();
  });

  it("applies an engine move and analyzes from opponent perspective", async () => {
    const chess = new Chess();
    const whiteMove = chess.move("e4");
    if (!whiteMove) {
      throw new Error("Unable to initialize engine test position");
    }
    const previousMove: MoveRecord = {
      san: whiteMove.san,
      fen: chess.fen(),
      uci: `${whiteMove.from}${whiteMove.to}${whiteMove.promotion ?? ""}`,
    };
    const fenBeforeEngineMove = chess.fen();

    const {
      result,
      evaluatePosition,
      analyzeMove,
      setEngineMessage,
      handleGameEnd,
    } = createSetup({
      chess,
      moveHistory: [previousMove],
    });

    evaluatePosition.mockResolvedValueOnce(completedSearch("d7d5"));
    const onCommitted = vi.fn();
    let outcome;

    await act(async () => {
      outcome = await result.current.applyEngineMove(onCommitted);
    });

    expect(evaluatePosition).toHaveBeenCalledWith(
      fenBeforeEngineMove,
      FALLBACK_SEARCH,
    );

    const store = useGameStore.getState();
    expect(store.moveHistory.length).toBe(2);
    expect(store.moveHistory[1]?.uci).toBe("d7d5");

    expect(analyzeMove).toHaveBeenCalledWith(
      fenBeforeEngineMove,
      "d7d5",
      "black",
      1,
      20,
    );
    expect(setEngineMessage).toHaveBeenCalledWith(null);
    expect(handleGameEnd).not.toHaveBeenCalled();
    expect(onCommitted).toHaveBeenCalledWith({ drill: null });
    expect(outcome).toEqual({ committed: true });
  });

  it("limits the local engine's move to the session's engineElo", async () => {
    // A draw this deep into the range leaves the best move only when the level
    // is weak enough to spread its picks.
    vi.spyOn(Math, "random").mockReturnValue(0.99);
    const playedAt = async (engineElo: number) => {
      const chess = new Chess();
      chess.move("e4");
      const { result, evaluatePosition } = createSetup({ chess });
      useGameStore.getState().setEngineElo(engineElo);
      evaluatePosition.mockResolvedValueOnce(
        completedSearch("d7d5", { d7d5: 40, a7a6: -160 }),
      );
      await act(async () => {
        await result.current.applyEngineMove(vi.fn());
      });
      return useGameStore.getState().moveHistory.at(-1)?.uci;
    };

    try {
      expect(await playedAt(600)).toBe("a7a6");
      expect(await playedAt(2600)).toBe("d7d5");
    } finally {
      vi.mocked(Math.random).mockRestore();
    }
  });

  it("drops an engine result if the session changes during search", async () => {
    const chess = new Chess();
    const whiteMove = chess.move("e4");
    if (!whiteMove) {
      throw new Error("Unable to initialize engine test position");
    }
    const previousMove: MoveRecord = {
      san: whiteMove.san,
      fen: chess.fen(),
      uci: `${whiteMove.from}${whiteMove.to}${whiteMove.promotion ?? ""}`,
    };

    let resolveSearch!: (value: EvaluationResult) => void;
    const { result, evaluatePosition, analyzeMove } = createSetup({
      chess,
      moveHistory: [previousMove],
    });
    evaluatePosition.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveSearch = resolve;
      }),
    );
    const onCommitted = vi.fn();
    let outcome;

    const pending = act(async () => {
      outcome = await result.current.applyEngineMove(onCommitted);
    });

    useGameStore.getState().setSessionId("session-2");
    resolveSearch(completedSearch("d7d5"));
    await pending;

    const store = useGameStore.getState();
    expect(store.moveHistory.length).toBe(1);
    expect(analyzeMove).not.toHaveBeenCalled();
    expect(onCommitted).not.toHaveBeenCalled();
    expect(outcome).toEqual({ committed: false, reason: "stale" });
  });

  it("does not signal a commit when the local engine has no move or fails", async () => {
    const noMove = createSetup();
    const noMoveCommitted = vi.fn();
    let noMoveOutcome;
    await act(async () => {
      noMoveOutcome = await noMove.result.current.applyEngineMove(
        noMoveCommitted,
      );
    });

    expect(noMoveCommitted).not.toHaveBeenCalled();
    expect(noMoveOutcome).toEqual({ committed: false, reason: "no_move" });

    const failed = createSetup();
    failed.evaluatePosition.mockRejectedValueOnce(new Error("worker failed"));
    const failedCommitted = vi.fn();
    let failedOutcome;
    await act(async () => {
      failedOutcome = await failed.result.current.applyEngineMove(
        failedCommitted,
      );
    });

    expect(failedCommitted).not.toHaveBeenCalled();
    expect(failedOutcome).toEqual({
      committed: false,
      reason: "application_error",
    });
  });

  it("applies a ghost move and toggles review targeting state", async () => {
    const chess = new Chess();
    const whiteMove = chess.move("e4");
    if (!whiteMove) {
      throw new Error("Unable to initialize ghost test position");
    }
    const previousMove: MoveRecord = {
      san: whiteMove.san,
      fen: chess.fen(),
      uci: `${whiteMove.from}${whiteMove.to}${whiteMove.promotion ?? ""}`,
    };
    const targetSrs: TargetBlunderSrs = {
      last_reviewed_at: "2026-02-01T00:00:00Z",
      created_at: "2026-01-15T00:00:00Z",
      pass_count: 2,
      fail_count: 1,
      pass_streak: 1,
    };

    const {
      result,
      analyzeMove,
      setBlunderReviewId,
      setBlunderReviewSrs,
      setBlunderTargetFen,
      setResolvedReview,
      setShowGhostInfo,
    } = createSetup({
      chess,
      moveHistory: [previousMove],
    });

    const onCommitted = vi.fn();
    let outcome;
    await act(async () => {
      outcome = await result.current.applyGhostMove(
        "e5",
        "ghost_path",
        77,
        targetSrs,
        "target-fen",
        null,
        null,
        onCommitted,
      );
    });

    expect(analyzeMove).toHaveBeenCalledWith(
      expect.any(String),
      "e7e5",
      "black",
      1,
      20,
    );
    expect(setBlunderReviewId).toHaveBeenCalledWith(77);
    expect(setBlunderReviewSrs).toHaveBeenCalledWith(targetSrs);
    expect(setBlunderTargetFen).toHaveBeenCalledWith("target-fen");
    expect(setResolvedReview).toHaveBeenCalledWith(null);
    expect(setShowGhostInfo).not.toHaveBeenCalled();
    expect(onCommitted).toHaveBeenCalledWith({ drill: null });
    expect(outcome).toEqual({ committed: true });
  });

  it("does not signal a commit for an illegal Ghost move", async () => {
    const { result } = createSetup();
    const onCommitted = vi.fn();
    let outcome;

    await act(async () => {
      outcome = await result.current.applyGhostMove(
        "e5",
        "ghost_path",
        42,
        null,
        null,
        null,
        null,
        onCommitted,
      );
    });

    expect(outcome).toEqual({ committed: false, reason: "illegal_move" });
    expect(onCommitted).not.toHaveBeenCalled();
    expect(useGameStore.getState().moveHistory).toHaveLength(0);
  });

  it("normal pawn move (e2→e4) returns applied: true without requiresPromotion", () => {
    const { result } = createSetup();
    let moveResult: PlayerMoveApplyResult = { applied: false };
    act(() => {
      moveResult = result.current.applyPlayerMove("e2", "e4");
    });
    expect(moveResult.applied).toBe(true);
    expect((moveResult as { applied: false; requiresPromotion?: true }).requiresPromotion).toBeUndefined();
  });

  it("white pawn e7→e8 without promotion arg returns requiresPromotion: true", () => {
    // Set up a position where white pawn is on e7
    const chess = new Chess("8/4P3/8/8/8/8/8/4K2k w - - 0 1");
    useGameStore.setState({ ...initialStoreState, playerColor: "white", liveFen: chess.fen(), isGameActive: true });
    const { result } = createSetup({ chess });
    let moveResult: PlayerMoveApplyResult = { applied: false };
    act(() => {
      moveResult = result.current.applyPlayerMove("e7", "e8");
    });
    expect(moveResult.applied).toBe(false);
    expect((moveResult as { applied: false; requiresPromotion?: true }).requiresPromotion).toBe(true);
    // Chess state must be unchanged
    expect(chess.fen()).toBe("8/4P3/8/8/8/8/8/4K2k w - - 0 1");
  });

  it("white pawn e7→e8 with promotion 'r' returns applied: true with rook in SAN", () => {
    const chess = new Chess("8/4P3/8/8/8/8/8/4K2k w - - 0 1");
    useGameStore.setState({ ...initialStoreState, playerColor: "white", liveFen: chess.fen(), isGameActive: true });
    const { result } = createSetup({ chess });
    let moveResult!: PlayerMoveApplyResult;
    act(() => {
      moveResult = result.current.applyPlayerMove("e7", "e8", "r");
    });
    expect(moveResult.applied).toBe(true);
    if (moveResult.applied) {
      expect(moveResult.moveSan).toMatch(/R/);
    }
  });

  it("plays a non-capture move sound for a player move", () => {
    const { result } = createSetup();

    act(() => {
      result.current.applyPlayerMove("e2", "e4");
    });

    expect(playMoveSound).toHaveBeenCalledTimes(1);
    expect(playMoveSound).toHaveBeenCalledWith(false);
  });

  it("plays a capture move sound for a capturing player move", () => {
    // 1. e4 d5 2. exd5 — the third move is a capture.
    const chess = new Chess();
    chess.move("e4");
    chess.move("d5");
    useGameStore.setState({
      ...initialStoreState,
      playerColor: "white",
      liveFen: chess.fen(),
      moveHistory: [
        { san: "e4", fen: chess.fen(), uci: "e2e4" },
        { san: "d5", fen: chess.fen(), uci: "d7d5" },
      ],
    });
    const { result } = createSetup({ chess });
    vi.mocked(playMoveSound).mockReset();

    act(() => {
      result.current.applyPlayerMove("e4", "d5");
    });

    expect(playMoveSound).toHaveBeenCalledTimes(1);
    expect(playMoveSound).toHaveBeenCalledWith(true);
  });

  it("plays a move sound for an engine move", async () => {
    const chess = new Chess();
    const whiteMove = chess.move("e4");
    if (!whiteMove) {
      throw new Error("Unable to initialize engine test position");
    }
    const previousMove: MoveRecord = {
      san: whiteMove.san,
      fen: chess.fen(),
      uci: `${whiteMove.from}${whiteMove.to}${whiteMove.promotion ?? ""}`,
    };

    const { result, evaluatePosition } = createSetup({
      chess,
      moveHistory: [previousMove],
    });
    evaluatePosition.mockResolvedValueOnce(completedSearch("d7d5"));
    vi.mocked(playMoveSound).mockReset();

    await act(async () => {
      await result.current.applyEngineMove(vi.fn());
    });

    expect(playMoveSound).toHaveBeenCalledTimes(1);
    expect(playMoveSound).toHaveBeenCalledWith(false);
  });

  it("plays a move sound for a ghost move", async () => {
    const chess = new Chess();
    const whiteMove = chess.move("e4");
    if (!whiteMove) {
      throw new Error("Unable to initialize ghost test position");
    }
    const previousMove: MoveRecord = {
      san: whiteMove.san,
      fen: chess.fen(),
      uci: `${whiteMove.from}${whiteMove.to}${whiteMove.promotion ?? ""}`,
    };

    const { result } = createSetup({
      chess,
      moveHistory: [previousMove],
    });
    vi.mocked(playMoveSound).mockReset();

    await act(async () => {
      await result.current.applyGhostMove("e5", "ghost_path", 77, null, "target-fen");
    });

    expect(playMoveSound).toHaveBeenCalledTimes(1);
    expect(playMoveSound).toHaveBeenCalledWith(false);
  });

  describe("drill root confirmation barrier", () => {
    /** A served route move that reaches the root, as applyGhostMove receives it. */
    const rootReachingRoute = {
      status: "root_pending" as const,
      target_fen: "target-fen",
      resulting_fen: "target-fen",
      plies_to_target: 0,
      reaches_root: true,
    };

    it("signals the board commit before root confirmation settles", async () => {
      const { result, confirmDrillRoot } = createSetup({
        playerColor: "black",
        drillOpeningKey: "root-fen",
        drillState: "active",
      });
      let resolveConfirmation!: (confirmed: boolean) => void;
      confirmDrillRoot.mockReturnValueOnce(
        new Promise((resolve) => {
          resolveConfirmation = resolve;
        }),
      );
      const onCommitted = vi.fn();
      let pending!: Promise<unknown>;

      await act(async () => {
        pending = result.current.applyGhostMove(
          "e4",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
          onCommitted,
        );
        await Promise.resolve();
      });

      expect(onCommitted).toHaveBeenCalledWith({
        drill: { openingKey: "root-fen", state: "active" },
      });
      expect(confirmDrillRoot).toHaveBeenCalledTimes(1);

      await act(async () => {
        resolveConfirmation(false);
        await pending;
      });
      expect(onCommitted).toHaveBeenCalledTimes(1);
    });

    it("confirms the applied position instead of transitioning on the serve", async () => {
      const { result, confirmDrillRoot } = createSetup({ playerColor: "black" });

      await act(async () => {
        await result.current.applyGhostMove(
          "e4",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
        );
      });

      // sessionId and uci are what the staleness guard is built on, so both must
      // be carried explicitly rather than re-derived later.
      expect(confirmDrillRoot).toHaveBeenCalledWith({
        decisionId: "decision-1",
        sessionId: "session-1",
        fen: expect.stringContaining("rnbqkbnr/pppppppp"),
        ply: 1,
        uci: "e2e4",
      });
      // The serve transitions nothing — only the confirmation may.
      expect(useGameStore.getState().drillState).toBe(
        initialStoreState.drillState,
      );
    });

    it("leaves the drill untransitioned when confirmation fails", async () => {
      useGameStore.setState({ drillState: "active" });
      const { result } = createSetup({
        playerColor: "black",
        confirmDrillRootResult: false,
      });
      useGameStore.setState({ drillState: "active" });

      await act(async () => {
        await result.current.applyGhostMove(
          "e4",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
        );
      });

      expect(useGameStore.getState().drillState).toBe("active");
    });

    it("ends a game-ending root move only after a successful confirmation", async () => {
      // Fool's mate: the root-reaching move is also checkmate.
      const mateSetup = () => {
        const chess = new Chess();
        chess.move("f3");
        chess.move("e5");
        chess.move("g4");
        return chess;
      };

      const confirmed = createSetup({
        chess: mateSetup(),
        playerColor: "white",
        moveHistory: [],
      });
      await act(async () => {
        await confirmed.result.current.applyGhostMove(
          "Qh4#",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
        );
      });
      expect(confirmed.handleGameEnd).toHaveBeenCalledTimes(1);

      const refused = createSetup({
        chess: mateSetup(),
        playerColor: "white",
        moveHistory: [],
        confirmDrillRootResult: false,
      });
      await act(async () => {
        await refused.result.current.applyGhostMove(
          "Qh4#",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
        );
      });
      expect(refused.handleGameEnd).not.toHaveBeenCalled();
    });

    it("fails closed when the session was torn down mid-flight", async () => {
      // sessionId null means a new game or reset happened while the move was in
      // flight: there is nothing to confirm, nothing to transition, and no game
      // to end — even for a move that ends the game.
      const chess = new Chess();
      chess.move("f3");
      chess.move("e5");
      chess.move("g4");
      const { result, confirmDrillRoot, handleGameEnd } = createSetup({
        chess,
        playerColor: "white",
        sessionId: null,
      });

      await act(async () => {
        await result.current.applyGhostMove(
          "Qh4#",
          "ghost_path",
          null,
          null,
          "target-fen",
          rootReachingRoute,
          "decision-1",
        );
      });

      expect(confirmDrillRoot).not.toHaveBeenCalled();
      expect(handleGameEnd).not.toHaveBeenCalled();
      expect(useGameStore.getState().drillState).toBe(
        initialStoreState.drillState,
      );
    });

    it("rejects player moves while a confirmation is pending", async () => {
      const { result } = createSetup({ isDrillRootConfirmPending: true });

      const applied = result.current.applyPlayerMove("e2", "e4");

      expect(applied.applied).toBe(false);
      expect(useGameStore.getState().moveHistory).toHaveLength(0);
    });

    it("does not confirm an on-route move that stops short of the root", async () => {
      const { result, confirmDrillRoot } = createSetup({ playerColor: "black" });

      await act(async () => {
        await result.current.applyGhostMove(
          "e4",
          "ghost_path",
          null,
          null,
          "target-fen",
          { ...rootReachingRoute, status: "on_route", reaches_root: false },
          "decision-1",
        );
      });

      expect(confirmDrillRoot).not.toHaveBeenCalled();
    });
  });
});
