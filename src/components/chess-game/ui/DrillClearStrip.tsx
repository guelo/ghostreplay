import { memo } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { drillClearText, type DrillClearStatus } from "../domain/status";
import DrillAgainButton from "./DrillAgainButton";

type DrillClearStripProps = {
  status: Exclude<DrillClearStatus, "none">;
  /** Again leaves without a stop panel, so the strip carries the run and the tally. */
  runText: string | null;
  tallyText: string | null;
  onAgain: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  againLabel?: string;
  againPending: boolean;
  disabled?: boolean;
};

/** Says the line is cleared while play goes on, and offers the way out. */
const DrillClearStrip = ({
  status,
  runText,
  tallyText,
  onAgain,
  againLabel,
  againPending,
  disabled,
}: DrillClearStripProps) => (
  <div
    className={`drill-clear-strip drill-clear-strip--${status}`}
    role="region"
    aria-label="Drill progress"
  >
    <div className="drill-clear-strip__summary">
      {/* Only the headline is announced; the run changes with every move. */}
      <p className="drill-clear-strip__text" role="status">
        {drillClearText(status)}
      </p>
      {runText && <p className="drill-clear-strip__detail">{runText}</p>}
      {tallyText && <p className="drill-clear-strip__detail">{tallyText}</p>}
    </div>
    <div className="chess-post-game-actions">
      <DrillAgainButton
        onClick={onAgain}
        label={againLabel}
        pending={againPending}
        disabled={disabled}
      />
    </div>
  </div>
);

export default memo(DrillClearStrip);
