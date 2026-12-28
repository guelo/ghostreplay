// How a finished game reached its terminal state. Optional on GameResult so
// existing/synthetic constructions (and any untagged pseudo-end) stay valid and
// fall back to a type-derived default (see deriveEndGameAnnouncement).
export type GameEndReason =
  | "checkmate"
  | "stalemate"
  | "threefold"
  | "insufficient"
  | "fifty_move"
  | "draw"
  | "resignation";

export type GameResult = {
  type: "checkmate_win" | "checkmate_loss" | "draw" | "resign";
  message: string;
  reason?: GameEndReason;
};

// Human-facing termination labels for the end-game fanfare subtitle (g-8079).
export const REASON_LABELS: Record<GameEndReason, string> = {
  checkmate: "Checkmate",
  stalemate: "Stalemate",
  threefold: "Threefold repetition",
  insufficient: "Insufficient material",
  fifty_move: "Fifty-move rule",
  draw: "Draw",
  resignation: "Resignation",
};

// Fallback reason when a GameResult carries no explicit `reason` (older/synthetic
// constructions). Keyed off the coarse result type.
const defaultReasonFor = (type: GameResult["type"]): GameEndReason => {
  switch (type) {
    case "checkmate_win":
    case "checkmate_loss":
      return "checkmate";
    case "resign":
      return "resignation";
    case "draw":
    default:
      return "draw";
  }
};

// Card tone for the over-the-board fanfare. "drill-stop" joins the three
// genuine-game outcomes so a stopped drill can reuse the same card (g-kfc6w).
// "drill-clear" appears during live play, so unlike the others it never takes clicks.
export type FanfareTone = "win" | "loss" | "draw" | "drill-stop" | "drill-clear";

export type EndGameAnnouncement = {
  // Drives the `end-game-fanfare--${outcome}` variant class.
  outcome: FanfareTone;
  headline: string;
  reason: string;
};

/**
 * Pure mapping from a finished GameResult to the dramatic over-the-board fanfare
 * copy (g-8079): the big outcome word + the termination-type subtitle. A missing
 * `reason` falls back to the type-derived default so no path renders blank.
 */
export const deriveEndGameAnnouncement = (
  result: GameResult,
): EndGameAnnouncement => {
  const outcome =
    result.type === "checkmate_win"
      ? "win"
      : result.type === "draw"
        ? "draw"
        : "loss";
  const headline =
    outcome === "win" ? "Victory" : outcome === "draw" ? "Draw" : "Defeat";
  const reason = REASON_LABELS[result.reason ?? defaultReasonFor(result.type)];
  return { outcome, headline, reason };
};

export type DrillTerminalReason =
  | "off_route"
  | "accuracy"
  | "natural_end"
  | null;

/**
 * Single source of truth for drill-stop wording (g-kfc6w). Three surfaces read
 * it: the over-the-board fanfare (`headline` + `reason`), the persistent
 * moves-column banner (`headline` + `detail`), and `engineMessage` (`detail`).
 *
 * `reason` and `detail` are deliberately different strings for the same stop:
 * when the stopping move also ends the game, the fanfare and the banner are on
 * screen at the same time, so sharing a string would make every getByText for
 * it ambiguous.
 */
const DRILL_STOP_COPY = {
  accuracy: {
    headline: "Bad move",
    reason: "Too inaccurate",
    detail: "That move exceeded this drill's centipawn limit",
  },
  off_route: {
    headline: "Off route",
    reason: "Left the route",
    detail: "That's not how you get to the opening",
  },
} as const;

/** Shown the first time a player ever clears a target. Later clears stay quiet. */
export const DRILL_CLEAR_ANNOUNCEMENT: EndGameAnnouncement = {
  outcome: "drill-clear",
  headline: "Line cleared",
  reason: "Play on or go again",
};

export type DrillClearStatus = "none" | "saving" | "saved" | "failed";

/** What the client may claim about a finish. Only a saved one is simply "cleared". */
export const drillClearText = (
  status: Exclude<DrillClearStatus, "none">,
): string =>
  status === "saved"
    ? "Line cleared"
    : status === "saving"
      ? "Saving your clear…"
      : "Three good moves, but the clear could not be saved";

/** "5 good moves · best 3". The best is left out when there is none to compare. */
export const drillRunText = (run: number, bestRun: number | null): string => {
  const moves = `${run} good move${run === 1 ? "" : "s"}`;
  return bestRun ? `${moves} · best ${bestRun}` : moves;
};

/** Neutral banner headline for a drill that stopped without failing. */
const DRILL_STOP_NEUTRAL_HEADLINE = "Drill stopped.";

/**
 * engineMessage text for a stop. Same copy as the panel banner, so the two can
 * never drift; a stop with no recorded reason falls back to the neutral
 * headline rather than claiming a failure mode it does not know about.
 */
export const drillStopEngineMessage = (reason: DrillTerminalReason): string =>
  reason === "accuracy" || reason === "off_route"
    ? DRILL_STOP_COPY[reason].detail
    : DRILL_STOP_NEUTRAL_HEADLINE;

/**
 * Fanfare copy for a drill stop, or null when there is nothing to announce.
 * `natural_end` already ends the game for real and gets the genuine game-end
 * fanfare; a null reason has no story to tell.
 */
export const deriveDrillStopAnnouncement = (
  reason: DrillTerminalReason,
): EndGameAnnouncement | null => {
  if (reason !== "accuracy" && reason !== "off_route") return null;
  const copy = DRILL_STOP_COPY[reason];
  return {
    outcome: "drill-stop",
    headline: copy.headline,
    reason: copy.reason,
  };
};

/**
 * Persistent stop-panel banner copy. Always returns something — the panel is
 * the durable record of the stop. A miss after a clear leads with the clear and
 * still names the miss.
 */
export const deriveDrillStopBanner = (
  reason: DrillTerminalReason,
  isCleared = false,
): {
  variant: "fail" | "neutral" | "cleared";
  headline: string;
  detail: string | null;
} => {
  if (isCleared && reason === "accuracy") {
    return {
      variant: "cleared",
      headline: drillClearText("saved"),
      detail: DRILL_STOP_COPY.accuracy.detail,
    };
  }
  if (reason !== "accuracy" && reason !== "off_route") {
    return {
      variant: "neutral",
      headline: DRILL_STOP_NEUTRAL_HEADLINE,
      detail: null,
    };
  }
  const copy = DRILL_STOP_COPY[reason];
  return { variant: "fail", headline: copy.headline, detail: copy.detail };
};

/**
 * What a stopped drill rewound the board to show: the move that stopped it and
 * the moves that would have kept it going, in chess notation. Only exists when
 * the board rewinds — a stop on a final position has no correction (g-pas3x).
 */
export type DrillStopCorrection = {
  /** Unique per stop; a new id starts the board pulses. */
  id: number;
  reason: "accuracy" | "off_route";
  playedSan: string;
  suggestionSans: string[];
};

export type DrillCorrectionLine = { label: string; moves: string };

/** Banner lines for a correction. `suggestion` is null when none is known. */
export const deriveDrillCorrectionLines = ({
  reason,
  playedSan,
  suggestionSans,
}: DrillStopCorrection): {
  played: DrillCorrectionLine;
  suggestion: DrillCorrectionLine | null;
} => {
  const suggestionLabel =
    reason === "accuracy"
      ? "Better move"
      : suggestionSans.length === 1
        ? "Route move"
        : "Route moves";
  return {
    played: { label: "You played", moves: playedSan },
    suggestion:
      suggestionSans.length > 0
        ? { label: suggestionLabel, moves: suggestionSans.join(", ") }
        : null,
  };
};

/** The same stop and moves as one screen-reader announcement. */
export const deriveDrillCorrectionAnnouncement = (
  correction: DrillStopCorrection,
): string => {
  const { played, suggestion } = deriveDrillCorrectionLines(correction);
  return [
    DRILL_STOP_COPY[correction.reason].headline,
    `${played.label} ${played.moves}`,
    ...(suggestion ? [`${suggestion.label} ${suggestion.moves}`] : []),
  ]
    .map((sentence) => `${sentence}.`)
    .join(" ");
};

/**
 * Opponent avatar mood for a finished game. The opponent is "victorious" when
 * the player lost (checkmate loss or resignation) and "defeated" when the
 * player won. Draws return null — the avatar image is left unchanged.
 */
export const deriveOpponentAvatarMood = (
  gameResult: GameResult | null,
): "victorious" | "defeated" | null => {
  if (!gameResult) return null;
  switch (gameResult.type) {
    case "checkmate_win":
      return "defeated";
    case "checkmate_loss":
    case "resign":
      return "victorious";
    case "draw":
    default:
      return null;
  }
};

type ChessStatusSource = {
  isCheckmate: () => boolean;
  isDraw: () => boolean;
  isGameOver: () => boolean;
  inCheck: () => boolean;
  turn: () => "w" | "b";
};

export const deriveStatusText = (chess: ChessStatusSource): string => {
  if (chess.isCheckmate()) {
    const winningColor = chess.turn() === "w" ? "Black" : "White";
    return `${winningColor} wins by checkmate`;
  }

  if (chess.isDraw()) {
    return "Drawn position";
  }

  if (chess.isGameOver()) {
    return "Game over";
  }

  const active = chess.turn() === "w" ? "White" : "Black";
  const suffix = chess.inCheck() ? " (check)" : "";
  return `${active} to move${suffix}`;
};

export const deriveGameStatusBadge = (
  isGameActive: boolean,
  gameResult: GameResult | null,
): { label: string; className: string } | null => {
  if (isGameActive) {
    return { label: "Live", className: "game-status-badge--live" };
  }

  if (!gameResult) return null;

  switch (gameResult.type) {
    case "checkmate_win":
      return {
        label: "Win — Checkmate",
        className: "game-status-badge--win",
      };
    case "checkmate_loss":
      return {
        label: "Loss — Checkmate",
        className: "game-status-badge--loss",
      };
    case "draw":
      return { label: "Draw", className: "game-status-badge--other" };
    case "resign":
      return { label: "Resigned", className: "game-status-badge--other" };
    default:
      return null;
  }
};
