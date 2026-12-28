import { DRILL_CLEAR_RUN } from "../domain/drillProgress";
import { drillRunText } from "../domain/status";

export type DrillProgressProps = {
  /** Accepted moves after the target. */
  run: number;
  bestRun: number | null;
  /** The finish is saved, so the panel may call the line cleared. */
  isCleared: boolean;
};

/**
 * The three moves that clear a line, then the run once they are filled. The pips are
 * decoration for the text beside them, which is what a screen reader gets.
 */
const DrillProgress = ({ run, bestRun, isCleared }: DrillProgressProps) => {
  const isFull = run >= DRILL_CLEAR_RUN;
  return (
    <>
      {isFull ? (
        // Phones have room for the number only.
        <span className="drill-pips__count" aria-hidden="true">
          {isCleared ? "✓" : ""}
          {run}
        </span>
      ) : (
        <span className="drill-pips" aria-hidden="true">
          {Array.from({ length: DRILL_CLEAR_RUN }, (_, index) => (
            <span
              key={index}
              className={`drill-pips__pip${index < run ? " drill-pips__pip--filled" : ""}`}
            />
          ))}
        </span>
      )}
      <span className="drill-pips__text">
        {isFull
          ? `${isCleared ? "Cleared · " : ""}${drillRunText(run, bestRun)}`
          : `${run} of ${DRILL_CLEAR_RUN} good moves`}
      </span>
    </>
  );
};

export default DrillProgress;
