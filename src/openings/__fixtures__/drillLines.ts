import { Chess } from "chess.js";

/** Normalized (4-field) FEN reached by replaying UCI moves from the start. */
export function fenAfter(line: readonly string[]): string {
  const board = new Chess();
  for (const uci of line) {
    board.move({ from: uci.slice(0, 2), to: uci.slice(2, 4), promotion: uci.slice(4) || undefined });
  }
  return board.fen().split(" ").slice(0, 4).join(" ");
}

/** Deterministic acyclic line of `plies` legal moves that never ends the game. */
export function acyclicLine(plies: number): string[] {
  const board = new Chess();
  const seen = new Set([board.fen().split(" ").slice(0, 4).join(" ")]);
  const line: string[] = [];
  while (line.length < plies) {
    const next = board.moves({ verbose: true }).find((move) => {
      board.move(move);
      const fen = board.fen().split(" ").slice(0, 4).join(" ");
      const fresh = !seen.has(fen) && !board.isGameOver();
      board.undo();
      return fresh;
    });
    if (!next) throw new Error(`acyclicLine stuck at ply ${line.length}`);
    board.move(next);
    seen.add(board.fen().split(" ").slice(0, 4).join(" "));
    line.push(next.lan);
  }
  return line;
}

/** 1.Nf3 Nf6 2.d4 d5 — Queen's Pawn Game: Symmetrical Variation (D02) by transposition. */
export const NF3_D4_LINE = ["g1f3", "g8f6", "d2d4", "d7d5"];
export const NF3_D4_FEN = "rnbqkb1r/ppp1pppp/5n2/3p4/3P4/5N2/PPP1PPPP/RNBQKB1R w KQkq -";

/** Indian Defense: Knights Variation (A46). */
export const A46_FEN = "rnbqkb1r/pppppppp/5n2/8/3P4/5N2/PPP1PPPP/RNBQKB1R b KQkq -";
/** 1.Nf3 Nf6 2.d4 Ng8 3.Ng1 Nf6 4.Nf3 — a book edge into A46 that repeats ply 3. */
export const CYCLIC_LINE = ["g1f3", "g8f6", "d2d4", "f6g8", "f3g1", "g8f6", "g1f3"];

export const E4_FEN = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq -";
export const E4_C5_FEN = "rnbqkbnr/pp1ppppp/8/2p5/4P3/8/PPPP1PPP/RNBQKBNR w KQkq -";
