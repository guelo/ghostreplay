import { memo } from "react";
import { DRILL_CLEAR_RUN } from "../domain/drillProgress";
import type { VariationStatus } from "../domain/drillRecap";

type DrillVariationPillProps = {
  /** The opponent's reply, "8.Qf3". Never the move the player should find next. */
  label: string;
  /** Good moves since that reply. */
  run: number;
  /** Null while the history is loading, or when it could not be loaded. */
  status: VariationStatus | null;
};

/** The book reply being answered: this run, and what earlier drills achieved. */
const DrillVariationPill = ({ label, run, status }: DrillVariationPillProps) => (
  <div className="drill-variation" role="group" aria-label="Current variation">
    <div className="drill-variation__line">
      <span className="drill-variation__move" title={label}>
        {label}
      </span>
      <span className="drill-variation__run">
        <span className="sr-only">
          {`${run} of ${DRILL_CLEAR_RUN} good moves this time`}
        </span>
        <span className="drill-pips" aria-hidden="true">
          {Array.from({ length: DRILL_CLEAR_RUN }, (_, index) => (
            <span
              key={index}
              className={`drill-pips__pip${index < run ? " drill-pips__pip--filled" : ""}`}
            />
          ))}
        </span>
      </span>
    </div>
    {status && (
      <p className="drill-variation__status">
        {status.accomplishment && (
          <span
            className={`drill-variation__done${status.isCleared ? " drill-variation__done--cleared" : ""}`}
          >
            {status.isCleared && <span aria-hidden="true">✓ </span>}
            {status.accomplishment}
          </span>
        )}
        {status.times && (
          <span className="drill-variation__times">{status.times}</span>
        )}
        {status.isMissed && (
          <span className="drill-variation__missed">Missed last time</span>
        )}
      </p>
    )}
  </div>
);

export default memo(DrillVariationPill);
