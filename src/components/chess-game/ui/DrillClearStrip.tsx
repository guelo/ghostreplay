import { memo } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { drillClearText, type DrillClearStatus } from "../domain/status";
import DrillAgainButton from "./DrillAgainButton";

type DrillClearStripProps = {
  status: Exclude<DrillClearStatus, "none">;
  onAgain: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  againPending: boolean;
  disabled?: boolean;
};

/** Says the line is cleared while play goes on, and offers the way out. */
const DrillClearStrip = ({
  status,
  onAgain,
  againPending,
  disabled,
}: DrillClearStripProps) => (
  <div
    className={`drill-clear-strip drill-clear-strip--${status}`}
    role="region"
    aria-label="Drill progress"
  >
    <p className="drill-clear-strip__text" role="status">
      {drillClearText(status)}
    </p>
    <div className="chess-post-game-actions">
      <DrillAgainButton
        onClick={onAgain}
        pending={againPending}
        disabled={disabled}
      />
    </div>
  </div>
);

export default memo(DrillClearStrip);
