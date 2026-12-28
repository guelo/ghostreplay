import { useId, useState } from "react";
import { explainScore } from "../openings/explainScore";
import { useScoreExplanation } from "../hooks/useScoreExplanation";
import type { OpeningPlayerColor, OpeningScoreSnapshot } from "../utils/api";
import type { OpeningTreeNodeView } from "./OpeningTreeNodeCard";
import "./OpeningScoreExplanation.css";

interface OpeningScoreExplanationProps {
  fen: string;
  playerColor: OpeningPlayerColor;
  node: Pick<OpeningTreeNodeView, "ply" | "score" | "terminalReason">;
  /** The published scores that `node.score` belongs to. */
  snapshot: OpeningScoreSnapshot;
  /** The server has newer scores than `snapshot`. */
  onOutdated: () => void;
}

/**
 * "Why this score?" on the selected card. Nothing is requested until it is opened: the
 * server replays the player's games to answer.
 */
function OpeningScoreExplanation({
  fen,
  playerColor,
  node,
  snapshot,
  onOutdated,
}: OpeningScoreExplanationProps) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const { state, retry } = useScoreExplanation(
    // A card without a score already says so; there is nothing to look up.
    open && node.score !== null,
    playerColor,
    fen,
    snapshot,
    onOutdated,
  );

  const toggle = () => {
    // Opening again keeps an explanation, but asks again after anything else.
    const unanswered =
      state.phase === "error" ||
      (state.phase === "loaded" && state.explanation.status !== "ok");
    if (!open && unanswered) retry();
    setOpen(!open);
  };

  const newerScores = (
    <p>Newer scores are on the way. This updates when they arrive.</p>
  );
  const body = () => {
    if (node.score === null) {
      return (
        <p>
          {node.terminalReason === "opening_boundary"
            ? "The opening ends here, so this position has no score."
            : "There’s no score yet. It needs a graded move of yours in or after this position."}
        </p>
      );
    }
    if (state.phase === "error") {
      return (
        <>
          <p>Couldn’t load the details.</p>
          <button
            type="button"
            className="opening-score-explanation__retry"
            onClick={retry}
          >
            Try again
          </button>
        </>
      );
    }
    if (state.phase === "loading") return <p>Looking through your games…</p>;
    if (state.phase === "waiting") return newerScores;
    switch (state.explanation.status) {
      case "changed":
      case "rebuilding":
        return newerScores;
      case "unavailable":
        return <p>Details aren’t available for this score right now.</p>;
      case "no_evidence":
        return <p>There’s no recorded practice behind this position.</p>;
      case "ok":
        return (
          <ul>
            {explainScore(state.explanation, { ply: node.ply, playerColor }).map(
              (line) => (
                <li key={line}>{line}</li>
              ),
            )}
          </ul>
        );
    }
  };

  return (
    <div className="opening-score-explanation">
      <button
        type="button"
        className="opening-score-explanation__toggle"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={toggle}
      >
        Why this score?
      </button>
      <div
        id={panelId}
        className="opening-score-explanation__panel"
        aria-live="polite"
        hidden={!open}
      >
        {open && body()}
      </div>
    </div>
  );
}

export default OpeningScoreExplanation;
