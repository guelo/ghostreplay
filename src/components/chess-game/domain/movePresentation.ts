import type React from "react";
import { Chess } from "chess.js";
import type { AnalysisResult } from "../../../hooks/useMoveAnalysis";
import { toWhitePerspective, toWhitePerspectiveMate } from "../../../workers/analysisUtils";
import { STARTING_FEN } from "../config";

export type MoveRecord = {
  san: string;
  fen: string; // Position after this move
  uci: string;
  decisionSource?: "ghost_path" | "backend_engine" | "local_fallback";
  targetBlunderId?: number | null;
  /** In a drill, the position this move led to when it was an opponent's book reply. On
   *  the move itself so that a takeback removes it with the move. */
  bookReplyFen?: string | null;
};

export type BlunderAlert = {
  moveSan: string;
  moveUci: string;
  bestMoveUci: string;
  bestMoveSan: string;
  delta: number;
  moveIndex: number;
  sourceFen: string;
  shouldRewind: boolean;
};

export type ReviewFailInfo = {
  userMoveSan: string;
  bestMoveSan: string;
  userMoveUci: string;
  bestMoveUci: string;
  evalLoss: number;
  moveIndex: number;
  auto: boolean;
};

export type DrillFailInfo = {
  playedMoveUci: string;
  suggestionUcis: string[];
  correctionFen: string;
  moveIndex: number;
};

export type MoveArrow = {
  startSquare: string;
  endSquare: string;
  color: string;
};

const PLAYED_ARROW_COLOR = "rgba(248, 113, 113, 0.8)";
// react-chessboard exposes no class for arrows, so the drill-stop pulse in
// ChessGame.css selects the suggestion by this exact stroke string. Change both
// together; e2e/drill-stop-correction.spec.ts fails if they drift.
const SUGGESTION_ARROW_COLOR = "rgba(52, 211, 153, 0.8)";

export const shouldRestoreLiveTerminalBoard = (
  chess: Pick<Chess, "isGameOver">,
  blunderAlert: BlunderAlert | null,
  reviewFailModal: ReviewFailInfo | null,
  drillFailInfo: DrillFailInfo | null,
): boolean =>
  chess.isGameOver() &&
  (blunderAlert?.shouldRewind === true ||
    reviewFailModal?.auto === true ||
    drillFailInfo !== null);

export const fenBeforeMove = (
  moveHistory: MoveRecord[],
  moveIndex: number,
): string => {
  if (moveIndex <= 0) {
    return STARTING_FEN;
  }
  return moveHistory[moveIndex - 1]?.fen ?? STARTING_FEN;
};

export const sanForUciMove = (sourceFen: string, moveUci: string): string => {
  try {
    const tempChess = new Chess(sourceFen);
    const from = moveUci.slice(0, 2);
    const to = moveUci.slice(2, 4);
    const promotion = moveUci.slice(4) || undefined;
    const appliedMove = tempChess.move({ from, to, promotion });
    return appliedMove?.san ?? moveUci;
  } catch {
    return moveUci;
  }
};

export const buildBlunderAlert = ({
  moveHistory,
  moveIndex,
  moveSan,
  moveUci,
  bestMoveUci,
  delta,
  shouldRewind = false,
}: {
  moveHistory: MoveRecord[];
  moveIndex: number;
  moveSan: string;
  moveUci: string;
  bestMoveUci: string;
  delta: number;
  shouldRewind?: boolean;
}): BlunderAlert => {
  const sourceFen = fenBeforeMove(moveHistory, moveIndex);
  return {
    moveSan,
    moveUci,
    bestMoveUci,
    bestMoveSan: sanForUciMove(sourceFen, bestMoveUci),
    delta,
    moveIndex,
    sourceFen,
    shouldRewind,
  };
};

export const deriveLastMoveSquares = (
  moveHistory: MoveRecord[],
  viewIndex: number | null,
): Record<string, React.CSSProperties> => {
  const idx = viewIndex === null ? moveHistory.length - 1 : viewIndex;
  if (idx < 0 || idx >= moveHistory.length) return {};

  const uci = moveHistory[idx].uci;
  const from = uci.slice(0, 2);
  const to = uci.slice(2, 4);
  const style: React.CSSProperties = { background: "rgba(255, 255, 0, 0.4)" };
  return { [from]: style, [to]: style };
};

export const deriveAnnotatedMoves = (
  moveHistory: MoveRecord[],
  analysisMap: Map<number, AnalysisResult>,
) => {
  return moveHistory.map((m, i) => {
    const analysis = analysisMap.get(i);
    return {
      san: m.san,
      classification: analysis?.classification ?? undefined,
      eval:
        analysis?.playedEval != null
          ? toWhitePerspective(analysis.playedEval, i)
          : undefined,
      evalMate:
        analysis?.playedEvalMate != null
          ? toWhitePerspectiveMate(analysis.playedEvalMate, i)
          : null,
    };
  });
};

export const deriveBlunderArrows = (
  reviewFailModal: ReviewFailInfo | null,
  blunderAlert: BlunderAlert | null,
  drillFailInfo: DrillFailInfo | null = null,
): MoveArrow[] => {
  if (drillFailInfo) {
    return [
      {
        startSquare: drillFailInfo.playedMoveUci.slice(0, 2),
        endSquare: drillFailInfo.playedMoveUci.slice(2, 4),
        color: PLAYED_ARROW_COLOR,
      },
      ...drillFailInfo.suggestionUcis.map((uci) => ({
        startSquare: uci.slice(0, 2),
        endSquare: uci.slice(2, 4),
        color: SUGGESTION_ARROW_COLOR,
      })),
    ];
  }

  if (reviewFailModal) {
    return [
      {
        startSquare: reviewFailModal.userMoveUci.slice(0, 2),
        endSquare: reviewFailModal.userMoveUci.slice(2, 4),
        color: PLAYED_ARROW_COLOR,
      },
      {
        startSquare: reviewFailModal.bestMoveUci.slice(0, 2),
        endSquare: reviewFailModal.bestMoveUci.slice(2, 4),
        color: SUGGESTION_ARROW_COLOR,
      },
    ];
  }

  if (!blunderAlert) return [];

  return [
    {
      startSquare: blunderAlert.moveUci.slice(0, 2),
      endSquare: blunderAlert.moveUci.slice(2, 4),
      color: PLAYED_ARROW_COLOR,
    },
    {
      startSquare: blunderAlert.bestMoveUci.slice(0, 2),
      endSquare: blunderAlert.bestMoveUci.slice(2, 4),
      color: SUGGESTION_ARROW_COLOR,
    },
  ];
};
