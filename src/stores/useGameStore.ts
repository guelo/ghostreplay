import type { SetStateAction } from "react";
import { create } from "zustand";
import type { DrillSelection } from "../openings/drillSelection";
import type { DrillAssignment, DrillClearOutcome, DrillFocus, DrillRouteMode, DrillVariationProgress, OpeningRootItem, DrillSessionState, DrillStrictness, OpeningScoreDeltaItem, RatingChange, RatingScoreKey, RatingScores } from "../utils/api";
import type { MoveRecord } from "../components/chess-game/domain/movePresentation";
import type { DrillClearStatus, DrillMiss, GameResult } from "../components/chess-game/domain/status";
import type { DrillEvals } from "../types/analysis";
import {
  getSoundMuted,
  getSoundVolume,
  setSoundMuted as persistSoundMuted,
  setSoundVolume as persistSoundVolume,
} from "../utils/soundSettings";

type BoardOrientation = "white" | "black";

/** Whether the current session's opening-score delta has finished its
 *  provably-fresh reconciliation. */
export type OpeningDeltaFreshness = "pending" | "fresh" | "unavailable";
export type OpeningDeltaSource = "opening_boundary" | "terminal";

export type SessionOpeningDelta = {
  sessionId: string;
  items: OpeningScoreDeltaItem[] | null;
  freshness: OpeningDeltaFreshness;
  source: OpeningDeltaSource;
  reconciliationToken: string;
};

/** Identity of the applied position a drill root confirmation is about. Every
 *  field is load-bearing: the confirmation's staleness guard re-checks all of
 *  them before acting on a late response. */
export type DrillRootConfirmRequest = {
  /** The decision the served move came from; null means the id was never returned. */
  decisionId: string | null;
  sessionId: string;
  /** The live FEN after applying the move. */
  fen: string;
  /** Plies played to reach `fen` — the boundary this confirmation claims. */
  ply: number;
  /** The move that reached the root. */
  uci: string;
};

/** An applied player move, as `applyPlayerMove` reports it. */
export type AppliedPlayerMove = {
  fenAfter: string;
  fenBefore: string;
  uciHistory: string[];
  gameOver: boolean;
  moveIndex: number;
  moveSan: string;
  moveUci: string;
};

let openingDeltaReconciliationNonce = 0;

/** Resolve a React-style SetStateAction (value or updater function). */
const resolve = <T>(update: SetStateAction<T>, prev: T): T =>
  typeof update === "function"
    ? (update as (prev: T) => T)(prev)
    : update;

export const getRatingDisplayLabel = (key: RatingScoreKey): string => {
  if (key === "chesscom") return "Chess.com";
  if (key === "lichess") return "Lichess";
  return "Elo";
};

export type GameState = {
  // --- Game position (hot, changes every move) ---
  /** Authoritative live board position from the game engine. */
  liveFen: string;
  /** Canonical move list for the current game. */
  moveHistory: MoveRecord[];
  /** Selected history index, or null when viewing live position. */
  viewIndex: number | null;

  // --- Session (set once per game, rarely changes) ---
  sessionId: string | null;
  /** Last server-acknowledged branch token for the active session move line. */
  moveLineRevision: number;
  isGameActive: boolean;
  gameResult: GameResult | null;
  playerColor: BoardOrientation;
  playerColorChoice: BoardOrientation | "random";
  boardOrientation: BoardOrientation;
  engineElo: number;
  isRated: boolean;
  isPracticeContinuation: boolean;
  drillOpeningKey: string | null;
  // Saved route and response metadata survive analysis remounts and Again.
  drillLine: string[] | null;
  drillRouteMode: DrillRouteMode;
  drillOpeningMetadata: Pick<OpeningRootItem, "opening_family" | "eco" | "depth"> | null;
  drillOpeningName: string | null;
  /** The reply the server picked, and the opening it was picked under. Null for an
   *  unscheduled drill, where the fields above are also what the player chose. */
  drillAssignment: DrillAssignment | null;
  drillState: DrillSessionState | null;
  drillStrictness: DrillStrictness | null;
  drillStrictnessCp: number | null;
  drillTerminalReason: 'off_route' | 'accuracy' | 'natural_end' | null;
  /** A root-reaching move applied to the board that the backend has not yet
   *  confirmed. NON-NULL ⇒ the drill is NOT root_reached and no further gameplay
   *  may proceed; it covers both the in-flight and the failed case (§17.4.1).
   *
   *  It lives in the store rather than in ChessGame because it must survive a
   *  remount exactly as far as the board and the session do: ChessGame
   *  reconstructs Chess from `liveFen` on mount, so a component-local barrier
   *  would vanish on a route round trip and leave the applied root position
   *  playable — the next player move would then run past an unconfirmed root and
   *  fail the drill off-route. Not persisted: a reload drops the board with it.
   *
   *  The stored object's REFERENCE is also the owning attempt's token — only the
   *  attempt whose object is still here may clear the barrier. */
  drillRootConfirm: DrillRootConfirmRequest | null;
  /** The applied player move whose pre-root route-check has not settled. That
   *  check IS the boundary confirmation when the PLAYER is the one who moves into
   *  the root, so the pending work is durable for the same reason
   *  `drillRootConfirm` is: it must survive a remount (the drill is otherwise
   *  stranded — opponent to move, nothing left to re-drive it) and it must be
   *  invalidated the moment its move leaves live history, or a Retry would submit
   *  a proof for a move no longer on the board. Single source of truth: the
   *  `player-route` recovery carries no payload of its own. */
  drillPendingRouteMove: AppliedPlayerMove | null;
  /** The ply at which the server confirmed the target. Null until then, and for good
   *  when the arrival could not be proven, in which case no clear is offered. */
  drillRootReachedPly: number | null;
  /** The last player ply graded pass after the target. The pips and the run are
   *  derived from this and `drillRootReachedPly`, never stored. */
  drillAcceptedPly: number | null;
  /** The moves still needed to reach the target, by the position they start from. */
  drillGuides: Record<string, string[]>;
  /** What earlier drills of this target achieved. Null when the server predates it. */
  drillRecord: { bestRun: number | null } | null;
  /** History by position from earlier drills, kept current as this one clears more.
   *  Null until it loads. An absent position is new. */
  drillVariations: Record<string, DrillVariationProgress> | null;
  /** What this drill has cleared, the target included. One entry per position. */
  drillClears: DrillClearOutcome[];
  /** Whether this drill's finish was earned, and whether the server has it. */
  drillClearStatus: DrillClearStatus;
  /** The numbers behind an accuracy stop. In the store because the stop panel outlives
   *  history navigation and the /drill-analysis round trip. */
  drillMiss: DrillMiss | null;
  /** A departing drill is saving its moves. No move may be applied or graded until it
   *  has gone, because it would be missing from the line that was just uploaded. */
  isLeavingDrill: boolean;
  /** The reply tree the server offers for this drill. Null when it offers none. */
  drillReplyTreeVersion: number | null;
  /** The player went back to the whole opening. The drill keeps its assignment, but the
   *  next one is no longer narrowed to the assignment's focus. */
  isDrillFocusExited: boolean;
  /** Terminal replay expiry, retained with the board across remounts. */
  drillOpponentExpired: boolean;
  playerRating: number;
  isProvisional: boolean;
  ratingScores: RatingScores;
  ratingChange: RatingChange | null;
  scoreChanges: RatingScores | null;
  /** Opening-score deltas owned by the current session, during live boundary
   *  or terminal reconciliation. Results from replaced sessions are ignored. */
  openingScoreDelta: SessionOpeningDelta | null;
  /** Monotonic token invalidating in-flight delta polls. Deliberate abandonment
   *  (handleReset) bumps it; a poll carrying a stale token is dropped at COMMIT
   *  time, closing the race where a response resolves between abort and commit. */
  openingDeltaPollToken: number;
  soundMuted: boolean;
  soundVolume: number;
};

export type GameActions = {
  markDrillOpponentExpired: (sessionId: string) => void;
  setLiveFen: (update: SetStateAction<string>) => void;
  setMoveHistory: (update: SetStateAction<MoveRecord[]>) => void;
  setViewIndex: (update: SetStateAction<number | null>) => void;
  setSessionId: (update: SetStateAction<string | null>) => void;
  setMoveLineRevision: (update: SetStateAction<number>) => void;
  setIsGameActive: (update: SetStateAction<boolean>) => void;
  setGameResult: (update: SetStateAction<GameResult | null>) => void;
  setPlayerColor: (update: SetStateAction<BoardOrientation>) => void;
  setPlayerColorChoice: (
    update: SetStateAction<BoardOrientation | "random">,
  ) => void;
  setBoardOrientation: (update: SetStateAction<BoardOrientation>) => void;
  setEngineElo: (update: SetStateAction<number>) => void;
  setIsRated: (update: SetStateAction<boolean>) => void;
  setIsPracticeContinuation: (update: SetStateAction<boolean>) => void;
  /** What is drilled and what it was picked under change together, or not at all. */
  setDrillSelection: (
    selection: DrillSelection | null,
    assignment?: DrillAssignment | null,
  ) => void;
  setDrillState: (update: SetStateAction<DrillSessionState | null>) => void;
  setDrillStrictness: (
    update: SetStateAction<DrillStrictness | null>,
  ) => void;
  setDrillStrictnessCp: (update: SetStateAction<number | null>) => void;
  setDrillTerminalReason: (
    update: SetStateAction<'off_route' | 'accuracy' | 'natural_end' | null>,
  ) => void;
  setDrillRootConfirm: (
    update: SetStateAction<DrillRootConfirmRequest | null>,
  ) => void;
  setDrillPendingRouteMove: (
    update: SetStateAction<AppliedPlayerMove | null>,
  ) => void;
  setDrillRootReachedPly: (ply: number | null) => void;
  setDrillAcceptedPly: (ply: number | null) => void;
  addDrillGuide: (fen: string, sans: string[]) => void;
  setDrillRecord: (record: GameState["drillRecord"]) => void;
  setDrillClearStatus: (status: DrillClearStatus) => void;
  /** Commit the history loaded for `sessionId`, unless another drill has replaced it. */
  loadDrillVariations: (
    sessionId: string,
    variations: Record<string, DrillVariationProgress>,
  ) => void;
  recordDrillClears: (outcomes: DrillClearOutcome[]) => void;
  setDrillMiss: (miss: DrillMiss) => void;
  /** Fill in late evals, unless the miss they belong to is no longer the current one. */
  settleDrillMissEvals: (miss: DrillMiss, evals: DrillEvals | null) => void;
  setIsLeavingDrill: (isLeaving: boolean) => void;
  setDrillReplyTreeVersion: (version: number | null) => void;
  setIsDrillFocusExited: (isExited: boolean) => void;
  /** Forget the drill's run, record and pending exit when its session is dropped. */
  clearDrillProgress: () => void;
  setPlayerRating: (update: SetStateAction<number>) => void;
  setIsProvisional: (update: SetStateAction<boolean>) => void;
  setRatingScores: (update: SetStateAction<RatingScores>) => void;
  setRatingChange: (update: SetStateAction<RatingChange | null>) => void;
  setScoreChanges: (update: SetStateAction<RatingScores | null>) => void;
  /** Record the terminal endpoint's warm delta for `sessionId`. */
  setTerminalOpeningDelta: (
    sessionId: string,
    items: OpeningScoreDeltaItem[] | null,
  ) => void;
  /** Claim provisional live ownership only for the current active session. */
  setBoundaryOpeningDeltaPending: (
    sessionId: string,
    reconciliationToken: string,
  ) => void;
  /** Commit a reconciled poll result. Compares against the LIVE sessionId and
   *  poll token inside the updater, so the whole decision is one atomic
   *  transition against the state the commit actually lands on. */
  applyPolledOpeningDelta: (
    sessionId: string,
    items: OpeningScoreDeltaItem[] | null,
    pollToken: number,
    source?: OpeningDeltaSource,
    reconciliationToken?: string,
  ) => void;
  /** Release a matching pending current-session gate when polling genuinely
   *  gives up. Retains the warm items for display. */
  markOpeningDeltaUnavailable: (
    sessionId: string,
    pollToken: number,
    source?: OpeningDeltaSource,
    reconciliationToken?: string,
  ) => void;
  clearBoundaryOpeningDelta: (
    sessionId: string,
    reconciliationToken?: string,
  ) => void;
  /** Flip to a new session and clear the current delta slot as ONE transaction. */
  beginSession: (sessionId: string, moveLineRevision?: number) => void;
  /** Clear the current session's delta slot. */
  clearOpeningDelta: () => void;
  /** Deliberate abandonment: clear the slot and invalidate in-flight polls. */
  abandonOpeningDeltas: () => void;
  setSoundMuted: (update: SetStateAction<boolean>) => void;
  setSoundVolume: (update: SetStateAction<number>) => void;
};

const STARTING_FEN =
  "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";

const NO_DRILL_PROGRESS = {
  drillRootReachedPly: null,
  drillAcceptedPly: null,
  drillGuides: {},
  drillRecord: null,
  drillVariations: null,
  drillClears: [],
  drillClearStatus: "none",
  drillMiss: null,
  isLeavingDrill: false,
  drillReplyTreeVersion: null,
  isDrillFocusExited: false,
} satisfies Partial<GameState>;

/** What the next drill is narrowed to, unless the player asks for something else. */
export const effectiveDrillFocus = (
  s: Pick<GameState, "drillAssignment" | "isDrillFocusExited">,
): DrillFocus | null =>
  s.isDrillFocusExited ? null : (s.drillAssignment?.focus ?? null);

export const useGameStore = create<GameState & GameActions>((set) => ({
  // --- State ---
  liveFen: STARTING_FEN,
  moveHistory: [],
  viewIndex: null,
  sessionId: null,
  moveLineRevision: 0,
  isGameActive: false,
  gameResult: null,
  playerColor: "white",
  playerColorChoice: "random",
  boardOrientation: "white",
  engineElo: 800,
  isRated: true,
  isPracticeContinuation: false,
  drillOpeningKey: null,
  drillLine: null,
  drillRouteMode: "auto",
  drillOpeningMetadata: null,
  drillOpeningName: null,
  drillAssignment: null,
  drillState: null,
  drillStrictness: null,
  drillStrictnessCp: null,
  drillTerminalReason: null,
  drillRootConfirm: null,
  drillPendingRouteMove: null,
  ...NO_DRILL_PROGRESS,
  drillOpponentExpired: false,
  playerRating: 1200,
  isProvisional: true,
  ratingScores: {
    elo: { rating: 1200, is_provisional: true },
    chesscom: null,
    lichess: null,
  },
  ratingChange: null,
  scoreChanges: null,
  openingScoreDelta: null,
  openingDeltaPollToken: 0,
  soundMuted: getSoundMuted(),
  soundVolume: getSoundVolume(),

  // --- Actions ---
  setLiveFen: (u) => set((s) => ({ liveFen: resolve(u, s.liveFen) })),
  setMoveHistory: (u) =>
    set((s) => ({ moveHistory: resolve(u, s.moveHistory) })),
  setViewIndex: (u) => set((s) => ({ viewIndex: resolve(u, s.viewIndex) })),
  setSessionId: (u) => set((s) => {
    const sessionId = resolve(u, s.sessionId);
    return { sessionId, drillOpponentExpired: sessionId === s.sessionId && s.drillOpponentExpired };
  }),
  markDrillOpponentExpired: (sessionId) => set((s) =>
    s.sessionId === sessionId && s.isGameActive && s.drillOpeningKey !== null &&
    (s.drillState === "active" || s.drillState === "root_reached")
      ? { drillOpponentExpired: true } : {}),
  setMoveLineRevision: (u) =>
    set((s) => ({ moveLineRevision: resolve(u, s.moveLineRevision) })),
  setIsGameActive: (u) =>
    set((s) => ({ isGameActive: resolve(u, s.isGameActive) })),
  setGameResult: (u) =>
    set((s) => ({ gameResult: resolve(u, s.gameResult) })),
  setPlayerColor: (u) =>
    set((s) => ({ playerColor: resolve(u, s.playerColor) })),
  setPlayerColorChoice: (u) =>
    set((s) => ({ playerColorChoice: resolve(u, s.playerColorChoice) })),
  setBoardOrientation: (u) =>
    set((s) => ({ boardOrientation: resolve(u, s.boardOrientation) })),
  setEngineElo: (u) => set((s) => ({ engineElo: resolve(u, s.engineElo) })),
  setIsRated: (u) => set((s) => ({ isRated: resolve(u, s.isRated) })),
  setIsPracticeContinuation: (u) =>
    set((s) => ({
      isPracticeContinuation: resolve(u, s.isPracticeContinuation),
    })),
  setDrillSelection: (selection, assignment = null) => set({
    drillAssignment: selection ? assignment : null,
    drillOpeningKey: selection?.opening.opening_key ?? null,
    drillOpeningName: selection?.opening.opening_name ?? null,
    drillLine: selection?.line ? [...selection.line] : null,
    drillRouteMode: selection?.routeMode ?? "auto",
    drillOpeningMetadata: selection ? {
      opening_family: selection.opening.opening_family,
      eco: selection.opening.eco,
      depth: selection.opening.depth,
    } : null,
  }),
  setDrillState: (u) =>
    set((s) => {
      const drillState = resolve(u, s.drillState);
      return {
        drillState,
        drillOpponentExpired: drillState !== "converted" && s.drillOpponentExpired,
      };
    }),
  setDrillStrictness: (u) =>
    set((s) => ({ drillStrictness: resolve(u, s.drillStrictness) })),
  setDrillStrictnessCp: (u) =>
    set((s) => ({ drillStrictnessCp: resolve(u, s.drillStrictnessCp) })),
  setDrillTerminalReason: (u) =>
    set((s) => ({ drillTerminalReason: resolve(u, s.drillTerminalReason) })),
  setDrillRootConfirm: (u) =>
    set((s) => ({ drillRootConfirm: resolve(u, s.drillRootConfirm) })),
  setDrillPendingRouteMove: (u) =>
    set((s) => ({ drillPendingRouteMove: resolve(u, s.drillPendingRouteMove) })),
  setDrillRootReachedPly: (drillRootReachedPly) => set({ drillRootReachedPly }),
  setDrillAcceptedPly: (drillAcceptedPly) => set({ drillAcceptedPly }),
  addDrillGuide: (fen, sans) =>
    set((s) => ({ drillGuides: { ...s.drillGuides, [fen]: sans } })),
  setDrillRecord: (drillRecord) => set({ drillRecord }),
  setDrillClearStatus: (drillClearStatus) => set({ drillClearStatus }),
  loadDrillVariations: (sessionId, loaded) =>
    set((s) => {
      if (s.sessionId !== sessionId) return {};
      const variations = { ...loaded };
      // A clear can land before the history does, and it is newer.
      for (const clear of s.drillClears) variations[clear.position_fen] = clear.progress;
      return { drillVariations: variations };
    }),
  recordDrillClears: (outcomes) =>
    set((s) => {
      const known = new Set(s.drillClears.map((clear) => clear.position_fen));
      const added = outcomes.filter(({ position_fen }) => {
        if (known.has(position_fen)) return false;
        known.add(position_fen);
        return true;
      });
      if (added.length === 0) return {};
      return {
        drillClears: [...s.drillClears, ...added],
        drillVariations: s.drillVariations && {
          ...s.drillVariations,
          ...Object.fromEntries(added.map((c) => [c.position_fen, c.progress])),
        },
      };
    }),
  setDrillMiss: (drillMiss) => set({ drillMiss }),
  settleDrillMissEvals: (miss, evals) =>
    set((s) => (s.drillMiss === miss ? { drillMiss: { ...miss, evals } } : {})),
  setIsLeavingDrill: (isLeavingDrill) => set({ isLeavingDrill }),
  setDrillReplyTreeVersion: (drillReplyTreeVersion) => set({ drillReplyTreeVersion }),
  setIsDrillFocusExited: (isDrillFocusExited) => set({ isDrillFocusExited }),
  setPlayerRating: (u) =>
    set((s) => ({ playerRating: resolve(u, s.playerRating) })),
  setIsProvisional: (u) =>
    set((s) => ({ isProvisional: resolve(u, s.isProvisional) })),
  setRatingScores: (u) =>
    set((s) => ({ ratingScores: resolve(u, s.ratingScores) })),
  setRatingChange: (u) =>
    set((s) => ({ ratingChange: resolve(u, s.ratingChange) })),
  setScoreChanges: (u) =>
    set((s) => ({ scoreChanges: resolve(u, s.scoreChanges) })),
  setTerminalOpeningDelta: (sessionId, items) =>
    set(() => {
      openingDeltaReconciliationNonce += 1;
      return {
        openingScoreDelta: {
          sessionId,
          items,
          freshness: "pending" as const,
          source: "terminal" as const,
          reconciliationToken: `terminal:${openingDeltaReconciliationNonce}`,
        },
      };
    }),

  setBoundaryOpeningDeltaPending: (sessionId, reconciliationToken) =>
    set((s) => {
      if (s.sessionId !== sessionId || !s.isGameActive) return {};
      if (s.openingScoreDelta?.source === "terminal") return {};
      if (
        s.openingScoreDelta?.source === "opening_boundary" &&
        s.openingScoreDelta.reconciliationToken === reconciliationToken
      ) {
        return {};
      }
      return {
        openingScoreDelta: {
          sessionId,
          items: null,
          freshness: "pending" as const,
          source: "opening_boundary" as const,
          reconciliationToken,
        },
      };
    }),

  applyPolledOpeningDelta: (
    sessionId,
    items,
    pollToken,
    requestedSource,
    requestedToken,
  ) =>
    set((s) => {
      // Only the live session can reconcile, including while its replacement
      // request is pending. Reset invalidates all earlier poll tokens.
      if (pollToken !== s.openingDeltaPollToken || sessionId !== s.sessionId) {
        return {};
      }
      const source = requestedSource ?? s.openingScoreDelta?.source ?? "terminal";
      const reconciliationToken =
        requestedToken ??
        s.openingScoreDelta?.reconciliationToken ??
        `terminal:legacy:${pollToken}`;
      const delta: SessionOpeningDelta & { freshness: "fresh" } = {
        sessionId,
        items,
        freshness: "fresh",
        source,
        reconciliationToken,
      };
      const owner = s.openingScoreDelta;
      if (
        owner &&
        (owner.source !== source ||
          owner.reconciliationToken !== reconciliationToken)
      ) {
        return {};
      }
      return { openingScoreDelta: delta };
    }),

  markOpeningDeltaUnavailable: (
    sessionId,
    pollToken,
    requestedSource,
    requestedToken,
  ) =>
    set((s) => {
      if (pollToken !== s.openingDeltaPollToken) return {};
      if (s.sessionId !== sessionId) return {};
      if (
        s.openingScoreDelta?.sessionId !== sessionId ||
        s.openingScoreDelta.freshness !== "pending" ||
        (requestedSource !== undefined &&
          s.openingScoreDelta.source !== requestedSource) ||
        (requestedToken !== undefined &&
          s.openingScoreDelta.reconciliationToken !== requestedToken)
      ) {
        return {};
      }
      return {
        openingScoreDelta: {
          ...s.openingScoreDelta,
          freshness: "unavailable" as const,
        },
      };
    }),

  clearBoundaryOpeningDelta: (sessionId, reconciliationToken) =>
    set((s) => {
      const current = s.openingScoreDelta;
      if (
        current?.sessionId !== sessionId ||
        current.source !== "opening_boundary" ||
        (reconciliationToken !== undefined &&
          current.reconciliationToken !== reconciliationToken)
      ) {
        return {};
      }
      return { openingScoreDelta: null };
    }),

  // Replace session ownership and clear its predecessor's delta atomically.
  // Old polls may finish for telemetry, but cannot commit to the new session.
  beginSession: (sessionId, moveLineRevision = 0) =>
    set(() => ({
      sessionId,
      ...NO_DRILL_PROGRESS,
      drillOpponentExpired: false,
      moveLineRevision,
      openingScoreDelta: null,
    })),

  clearDrillProgress: () => set(() => NO_DRILL_PROGRESS),

  clearOpeningDelta: () => set(() => ({ openingScoreDelta: null })),

  abandonOpeningDeltas: () =>
    set((s) => ({
      openingScoreDelta: null,
      openingDeltaPollToken: s.openingDeltaPollToken + 1,
    })),

  setSoundMuted: (u) =>
    set((s) => ({ soundMuted: persistSoundMuted(resolve(u, s.soundMuted)) })),
  setSoundVolume: (u) =>
    set((s) => ({ soundVolume: persistSoundVolume(resolve(u, s.soundVolume)) })),
}));
