import type { MoveRecord } from "./movePresentation";

type Side = "white" | "black";

/** Accepted moves after the target that clear the line. */
export const DRILL_CLEAR_RUN = 3;

/** Three player moves always end this many plies after the reply that started them. */
const CLEAR_PLIES_AFTER_REPLY = 2 * DRILL_CLEAR_RUN - 1;

const isPlayerPly = (ply: number, playerColor: Side): boolean =>
  ply % 2 === (playerColor === "white" ? 1 : 0);

const firstPlayerPlyAfter = (ply: number, playerColor: Side): number =>
  isPlayerPly(ply + 1, playerColor) ? ply + 1 : ply + 2;

/**
 * The run: accepted player moves after the target. Derived from the two plies on
 * every read, so the pips cannot drift from the board after a takeback.
 */
export const drillRun = (
  rootPly: number | null,
  acceptedPly: number | null,
  playerColor: Side,
): number => {
  if (rootPly === null || acceptedPly === null) return 0;
  const first = firstPlayerPlyAfter(rootPly, playerColor);
  return acceptedPly < first ? 0 : Math.floor((acceptedPly - first) / 2) + 1;
};

/** The last accepted ply once the line has been cut back to `historyLength` plies. */
export const acceptedPlyAfterTakeback = (
  rootPly: number | null,
  acceptedPly: number | null,
  historyLength: number,
  playerColor: Side,
): number | null => {
  if (rootPly === null || acceptedPly === null) return null;
  if (acceptedPly <= historyLength) return acceptedPly;
  const last = isPlayerPly(historyLength, playerColor)
    ? historyLength
    : historyLength - 1;
  return last > rootPly ? last : null;
};

export type DrillClearReply = { parent_fen: string; uci: string };

/** The opponent move that started the three accepted moves ending at `clearedPly`. */
export const drillClearReply = (
  moveHistory: MoveRecord[],
  clearedPly: number,
  startingFen: string,
): DrillClearReply | undefined => {
  const index = clearedPly - CLEAR_PLIES_AFTER_REPLY - 1;
  const move = moveHistory[index];
  if (!move) return undefined;
  const parentFen = index === 0 ? startingFen : moveHistory[index - 1].fen;
  return { parent_fen: parentFen, uci: move.uci };
};
