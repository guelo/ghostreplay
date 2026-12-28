import type { MouseEvent as ReactMouseEvent } from "react";

type DrillAgainButtonProps = {
  onClick: (event: ReactMouseEvent<HTMLButtonElement>) => void;
  label?: string;
  /** Keep the button event-capable while its opening score is reconciling. */
  pending: boolean;
  primary?: boolean;
  disabled?: boolean;
};

const DrillAgainButton = ({
  onClick,
  label = "Again",
  pending,
  primary = false,
  disabled,
}: DrillAgainButtonProps) => (
  <button
    className={`chess-button${primary ? " primary" : ""}${pending ? " drill-again-waiting" : ""}`}
    type="button"
    onClick={onClick}
    disabled={disabled}
    aria-disabled={pending || undefined}
    aria-busy={pending || undefined}
    aria-label={pending ? "Updating score before another drill" : undefined}
  >
    {pending ? "Updating score…" : label}
  </button>
);

export default DrillAgainButton;
