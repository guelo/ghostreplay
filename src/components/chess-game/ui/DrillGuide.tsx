import { memo } from "react";

type DrillGuideProps = {
  /** The reply being practised, "6.Bg5". Null when the opening itself is drilled. */
  reply: string | null;
  /** The moves still needed to get there, both sides. */
  moves: string;
};

/** The way to the target. The player may know two moves here, and only one leads there. */
const DrillGuide = ({ reply, moves }: DrillGuideProps) => (
  <p className="drill-guide" role="group" aria-label="Moves to the drill">
    <span className="drill-guide__label">{reply ? `To ${reply}:` : "To the drill:"}</span>{" "}
    <strong>{moves}</strong>
  </p>
);

export default memo(DrillGuide);
