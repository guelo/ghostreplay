import { memo } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import type {
  DrillStopCorrection,
  DrillTerminalReason,
} from "../domain/status";
import {
  deriveDrillCorrectionLines,
  deriveDrillStopBanner,
} from "../domain/status";
import SettingsGearIcon from "./SettingsGearIcon";
import WarningTriangleIcon from "./WarningTriangleIcon";

type DrillStopActionsProps = {
  terminalReason: DrillTerminalReason;
  /** The moves behind the board's correction arrows; null when there are none. */
  correction?: DrillStopCorrection | null;
  onAnotherDrill: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  /** Open the setup overlay to change drill settings (gear button). */
  onAnotherDrillSettings: () => void;
  onAnalyze: () => void;
  /** Hide the Analyze button when there are no moves to review. */
  analyzeEnabled: boolean;
  /**
   * Hide Analyze entirely. Defaults to showing it for the live drill-stopped
   * state.
   */
  showAnalyze?: boolean;
  /** Disable Analyze and show a preparing label while the snapshot is built. */
  isPreparing: boolean;
  /** Disable the restart actions while a new drill is starting. */
  disabled?: boolean;
  /** Keep restart event-capable while its opening score is reconciling. */
  drillAgainPending?: boolean;
  /** Non-blocking error (e.g. abandon failed) shown above the actions. */
  errorMessage?: string | null;
};

const DrillStopActions = ({
  terminalReason,
  correction = null,
  onAnotherDrill,
  onAnotherDrillSettings,
  onAnalyze,
  analyzeEnabled,
  showAnalyze = true,
  isPreparing,
  disabled,
  drillAgainPending = false,
  errorMessage,
}: DrillStopActionsProps) => {
  // Bordered, icon-led banner: the durable reason for the stop (g-kfc6w) and,
  // when the board rewound to show one, the correction in chess notation
  // (g-pas3x). No live region here — ChessGame's status element announces a
  // correction and the fanfare announces a stop on a final position, so another
  // one would read the stop twice.
  const { variant, headline, detail } = deriveDrillStopBanner(terminalReason);
  const lines = correction ? deriveDrillCorrectionLines(correction) : null;
  // A fail headline already names the stop, so the moves replace the longer
  // explanation instead of adding to it.
  const showDetail = detail !== null && !(lines && variant === "fail");

  return (
    <div
      className="chess-start-error drill-stop-panel"
      role="region"
      aria-label="Drill stopped — choose next action"
    >
      <div className={`drill-stop-banner drill-stop-banner--${variant}`}>
        <div className="drill-stop-banner__header">
          {variant === "fail" && <WarningTriangleIcon />}
          <span className="drill-stop-banner__headline">{headline}</span>
        </div>
        {showDetail && <p className="drill-stop-banner__detail">{detail}</p>}
        {lines && (
          <p className="drill-stop-banner__move drill-stop-banner__move--played">
            {lines.played.label} <strong>{lines.played.moves}</strong>
          </p>
        )}
        {lines?.suggestion && (
          <p className="drill-stop-banner__move drill-stop-banner__move--better">
            {lines.suggestion.label} <strong>{lines.suggestion.moves}</strong>
          </p>
        )}
      </div>
      {errorMessage && (
        <p role="alert" className="drill-stop-error">
          {errorMessage}
        </p>
      )}
      <div className="chess-post-game-actions">
        <span className="drill-again-group">
          <button
            className={`chess-button primary${drillAgainPending ? " drill-again-waiting" : ""}`}
            type="button"
            onClick={onAnotherDrill}
            disabled={isPreparing || disabled}
            aria-disabled={drillAgainPending || undefined}
            aria-busy={drillAgainPending || undefined}
            aria-label={
              drillAgainPending
                ? "Updating score before another drill"
                : undefined
            }
          >
            {drillAgainPending ? "Updating score…" : "Again"}
          </button>
          <button
            className="drill-settings-gear"
            type="button"
            aria-label="Change drill settings"
            title="Change drill settings"
            onClick={onAnotherDrillSettings}
            disabled={isPreparing || disabled}
          >
            <SettingsGearIcon />
          </button>
        </span>
        {showAnalyze && analyzeEnabled && (
          <button
            className="chess-button"
            type="button"
            onClick={onAnalyze}
            disabled={isPreparing}
          >
            {isPreparing ? "Preparing analysis…" : "Analyze"}
          </button>
        )}
      </div>
    </div>
  );
};

export default memo(DrillStopActions);
