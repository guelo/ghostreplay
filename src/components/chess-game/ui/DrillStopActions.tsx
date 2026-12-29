import { memo } from "react";
import type { MouseEvent as ReactMouseEvent, ReactNode } from "react";
import type {
  DrillClearStatus,
  DrillMiss,
  DrillMissLine,
  DrillStopCorrection,
  DrillTerminalReason,
} from "../domain/status";
import {
  deriveDrillCorrectionLines,
  deriveDrillStopBanner,
  drillClearText,
  drillMissLines,
} from "../domain/status";
import DrillAgainButton from "./DrillAgainButton";
import DrillRecap, { type DrillRecapProps } from "./DrillRecap";
import SettingsGearIcon from "./SettingsGearIcon";
import WarningTriangleIcon from "./WarningTriangleIcon";

type DrillStopActionsProps = {
  terminalReason: DrillTerminalReason;
  /** The moves behind the board's correction arrows; null when there are none. */
  correction?: DrillStopCorrection | null;
  /** The numbers behind an accuracy stop. Other stops ignore it. */
  miss?: DrillMiss | null;
  /** This drill's finish, which a later miss does not undo. */
  clearStatus?: DrillClearStatus;
  /** What the drill achieved. Null when the target was never reached. */
  recap?: DrillRecapProps | null;
  /** Replay the same opponent moves. Omit where there is no line to replay. */
  onRetryLine?: () => void;
  onAnotherDrill: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  anotherDrillLabel?: string;
  /** The server has nothing left to pick. Everything else stays usable. */
  isAnotherDrillUnavailable?: boolean;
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
  /** A way out of that error. */
  errorAction?: ReactNode;
};

const MissLine = ({
  line: { label, moves, evalText },
  tone,
}: {
  line: DrillMissLine;
  tone: "played" | "better";
}) => (
  <p className={`drill-stop-banner__move drill-stop-banner__move--${tone}`}>
    {label} <strong>{moves}</strong>
    {evalText !== null && ` (${evalText})`}
  </p>
);

const DrillStopActions = ({
  terminalReason,
  correction = null,
  miss = null,
  clearStatus = "none",
  recap = null,
  onRetryLine,
  onAnotherDrill,
  anotherDrillLabel,
  isAnotherDrillUnavailable = false,
  onAnotherDrillSettings,
  onAnalyze,
  analyzeEnabled,
  showAnalyze = true,
  isPreparing,
  disabled,
  drillAgainPending = false,
  errorMessage,
  errorAction,
}: DrillStopActionsProps) => {
  // Bordered, icon-led banner: the durable reason for the stop (g-kfc6w) and,
  // when the board rewound to show one, the correction in chess notation
  // (g-pas3x). No live region here — ChessGame's status element announces a
  // correction and the fanfare announces a stop on a final position, so another
  // one would read the stop twice.
  const { variant, headline, detail } = deriveDrillStopBanner(
    terminalReason,
    clearStatus === "saved",
  );
  const missLines =
    miss && terminalReason === "accuracy" ? drillMissLines(miss) : null;
  const lines =
    correction && !missLines ? deriveDrillCorrectionLines(correction) : null;
  // A fail headline already names the stop, so the moves replace the longer
  // explanation instead of adding to it. After a clear the headline is the clear,
  // so the explanation stays. The miss lines explain the stop under any headline.
  const showDetail =
    detail !== null && !missLines && !(lines && variant === "fail");
  // A miss before the clear leaves something to fix; after it, the line is done.
  const isRetryPrimary = onRetryLine !== undefined && clearStatus === "none";
  const retryButton = onRetryLine && (
    <button
      className={`chess-button${isRetryPrimary ? " primary" : ""}`}
      type="button"
      onClick={onRetryLine}
      disabled={isPreparing || disabled}
    >
      Retry this line
    </button>
  );

  return (
    <div
      className="chess-start-error drill-stop-panel"
      role="region"
      aria-label={`Drill ${terminalReason === null && clearStatus === "saved" ? "finished" : "stopped"} — choose next action`}
    >
      <div className={`drill-stop-banner drill-stop-banner--${variant}`}>
        <div className="drill-stop-banner__header">
          {variant === "fail" && <WarningTriangleIcon />}
          <span className="drill-stop-banner__headline">{headline}</span>
        </div>
        {recap && <DrillRecap {...recap} />}
        {showDetail && <p className="drill-stop-banner__detail">{detail}</p>}
        {missLines && (
          <>
            <MissLine line={missLines.played} tone="played" />
            <MissLine line={missLines.best} tone="better" />
            <p className="drill-stop-banner__detail">{missLines.limit}</p>
          </>
        )}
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
        {clearStatus === "failed" && (
          <p className="drill-stop-banner__detail">{drillClearText("failed")}</p>
        )}
      </div>
      {errorMessage && (
        <p role="alert" className="drill-stop-error">
          {errorMessage}
        </p>
      )}
      {errorMessage && errorAction}
      <div className="chess-post-game-actions">
        {isRetryPrimary && retryButton}
        <span className="drill-again-group">
          <DrillAgainButton
            onClick={onAnotherDrill}
            label={anotherDrillLabel}
            pending={drillAgainPending}
            primary={!isRetryPrimary}
            disabled={isPreparing || disabled || isAnotherDrillUnavailable}
          />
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
        {!isRetryPrimary && retryButton}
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
