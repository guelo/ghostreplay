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

/**
 * Whether the player's latest move after the target is still ungraded. It could yet stop
 * the drill, so nothing may end it as a success meanwhile.
 */
export const isDrillGradePending = (
  moveHistory: MoveRecord[],
  acceptedPly: number | null,
  playerColor: Side,
): boolean =>
  isPlayerPly(moveHistory.length, playerColor) && acceptedPly !== moveHistory.length;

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

/** "8.Qf3" for White, "7...b5" for Black. */
export const numberedMove = (ply: number, san: string): string =>
  `${Math.ceil(ply / 2)}${ply % 2 === 1 ? "." : "..."}${san}`;

/** The same move as drillClearReply, numbered for display. */
export const drillClearLabel = (
  moveHistory: MoveRecord[],
  clearedPly: number,
): string | null => {
  const ply = clearedPly - CLEAR_PLIES_AFTER_REPLY;
  const move = moveHistory[ply - 1];
  return move ? numberedMove(ply, move.san) : null;
};

/** "1.e4 c5 2.Nf3" from the given ply on. */
export const numberedLine = (firstPly: number, sans: string[]): string =>
  sans
    .map((san, index) => {
      const ply = firstPly + index;
      return ply % 2 === 1 || index === 0 ? numberedMove(ply, san) : san;
    })
    .join(" ");

/**
 * The moves still needed to reach the target, from the latest position the server gave a
 * route for. Null once play has left that route: a stale one would name a wrong move.
 */
export const remainingGuide = (
  guides: Record<string, string[]>,
  moveHistory: MoveRecord[],
  startingFen: string,
): string | null => {
  for (let ply = moveHistory.length; ply >= 0; ply -= 1) {
    const sans = guides[ply === 0 ? startingFen : moveHistory[ply - 1].fen];
    if (!sans) continue;
    const played = moveHistory.slice(ply);
    const isFollowed = played.every((move, index) => move.san === sans[index]);
    const rest = sans.slice(played.length);
    return isFollowed && rest.length > 0
      ? numberedLine(moveHistory.length + 1, rest)
      : null;
  }
  return null;
};

/** A book reply this drill has faced, and the good moves made since. */
export type VariationChallenge = {
  positionFen: string;
  ply: number;
  label: string;
  /** Capped at a clear. */
  run: number;
};

/**
 * Every book reply faced at or after the target, in order. Each starts its own three
 * moves, so one good move counts for all of them. Derived, so a takeback undoes it.
 */
export const variationChallenges = (
  moveHistory: MoveRecord[],
  rootPly: number | null,
  acceptedPly: number | null,
  playerColor: Side,
): VariationChallenge[] => {
  if (rootPly === null) return [];
  return moveHistory.flatMap((move, index) => {
    const ply = index + 1;
    if (!move.bookReplyFen || ply < rootPly) return [];
    return [
      {
        positionFen: move.bookReplyFen,
        ply,
        label: numberedMove(ply, move.san),
        run: Math.min(drillRun(ply, acceptedPly, playerColor), DRILL_CLEAR_RUN),
      },
    ];
  });
};

/**
 * The reply worth showing during play: the latest book reply. Past the book that is the
 * deepest one still open. Once it is cleared nothing shallower can be open, so there is
 * nothing to show from the opponent's next move on.
 */
export const currentVariation = (
  challenges: VariationChallenge[],
  historyLength: number,
): VariationChallenge | null => {
  const latest = challenges.at(-1);
  if (!latest) return null;
  const isOver =
    latest.run >= DRILL_CLEAR_RUN && historyLength > latest.ply + CLEAR_PLIES_AFTER_REPLY;
  return isOver ? null : latest;
};
