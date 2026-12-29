type DrillFocusLabelProps = {
  /** The move the focus ends on, "7.f4". */
  move: string | null;
  openingName: string;
  /** Omit for a copy that only holds the label's place. */
  onBack?: () => void;
  /** The next drill is already being set up. */
  disabled?: boolean;
};

/** What the next drills are narrowed to, and the way back to the whole opening. */
const DrillFocusLabel = ({
  move,
  openingName,
  onBack,
  disabled,
}: DrillFocusLabelProps) => {
  const back = `Back to ${openingName}`;
  return (
    <div
      className="drill-focus"
      role={onBack && "group"}
      aria-label={onBack && "Practice focus"}
    >
      <span className="drill-focus__label">
        Focus{move && <> · <strong>{move}</strong></>}
      </span>
      {onBack ? (
        <button
          type="button"
          className="drill-focus__back"
          onClick={onBack}
          disabled={disabled}
        >
          {back}
        </button>
      ) : (
        <span className="drill-focus__back">{back}</span>
      )}
    </div>
  );
};

export default DrillFocusLabel;
