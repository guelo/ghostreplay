import { memo } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { drillClearText, type DrillClearStatus } from "../domain/status";
import DrillAgainButton from "./DrillAgainButton";

/** A reply below the target, cleared for the first time ever. */
export type DrillClearNotice = {
  id: number;
  /** "7.f4". */
  label: string;
  /** The run, when it has passed the earlier best and nothing has said so yet. */
  best: number | null;
};

/** From here on ("10.O-O-O") the move is set smaller, to stay clear of the button. */
const LONG_LABEL_LENGTH = 8;

type DrillClearStripProps = {
  status: Exclude<DrillClearStatus, "none">;
  /** Again leaves without a stop panel, so the strip carries the run and the tally. */
  runText: string | null;
  tallyText: string | null;
  /** Briefly covers the summary. The parent takes it away again. */
  notice?: DrillClearNotice | null;
  onAgain: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  againLabel?: string;
  againPending: boolean;
  /** End the drill and show the replies. Omit when there is no tree to show. */
  onSeeReplies?: () => void;
  /** The latest move is still being graded, or taken back. */
  isSeeRepliesDisabled?: boolean;
  disabled?: boolean;
};

/** Says the line is cleared while play goes on, and offers the way out. */
const DrillClearStrip = ({
  status,
  runText,
  tallyText,
  notice = null,
  onAgain,
  againLabel,
  againPending,
  onSeeReplies,
  isSeeRepliesDisabled = false,
  disabled,
}: DrillClearStripProps) => (
  <div
    className={`drill-clear-strip drill-clear-strip--${status}${notice ? " drill-clear-strip--noticed" : ""}`}
    role="region"
    aria-label="Drill progress"
  >
    <div className="drill-clear-strip__body">
      {/* Stays in place under a notice, so the strip keeps its size. */}
      <div className="drill-clear-strip__summary">
        {/* Only the headline is announced; the run changes with every move. */}
        <p className="drill-clear-strip__text" role="status">
          {drillClearText(status)}
        </p>
        {runText && <p className="drill-clear-strip__detail">{runText}</p>}
        {tallyText && <p className="drill-clear-strip__detail">{tallyText}</p>}
      </div>
      {/* Always mounted: a live region announces changes to what it already holds. */}
      <div className="drill-clear-strip__notice" role="status">
        {notice && (
          <div key={notice.id} className="drill-clear-strip__first-clear">
            <svg
              className="drill-clear-strip__check"
              viewBox="0 0 20 20"
              aria-hidden="true"
            >
              <circle cx="10" cy="10" r="10" fill="currentColor" />
              <path
                d="m5.7 10.2 2.77 2.8 5.94-6.2"
                fill="none"
                stroke="white"
                strokeWidth="2.15"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            <div className="drill-clear-strip__achievement">
              <span className="drill-clear-strip__eyebrow">First clear</span>{" "}
              <strong
                className={`drill-clear-strip__move${notice.label.length >= LONG_LABEL_LENGTH ? " drill-clear-strip__move--long" : ""}`}
              >
                {notice.label}
              </strong>{" "}
              {notice.best !== null && (
                <span className="drill-clear-strip__best">
                  New best: {notice.best}
                </span>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
    <div className="chess-post-game-actions">
      <DrillAgainButton
        onClick={onAgain}
        label={againLabel}
        pending={againPending}
        disabled={disabled}
      />
      {onSeeReplies && (
        <button
          className="chess-button"
          type="button"
          onClick={onSeeReplies}
          disabled={disabled || isSeeRepliesDisabled}
        >
          End &amp; see replies
        </button>
      )}
    </div>
  </div>
);

export default memo(DrillClearStrip);
