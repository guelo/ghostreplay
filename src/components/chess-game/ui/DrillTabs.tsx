import type { KeyboardEvent } from "react";
import type { DrillReviewTab } from "../../../stores/drillReviewStore";

type DrillTabsProps = {
  /** Prefix of the element ids that tie each tab to its panel. */
  id: string;
  tab: DrillReviewTab;
  onSelect: (tab: DrillReviewTab) => void;
};

const TABS: Array<{ tab: DrillReviewTab; label: string }> = [
  { tab: "moves", label: "Moves" },
  { tab: "replies", label: "Replies" },
];

/** What the moves column shows once a drill is over. */
const DrillTabs = ({ id, tab: selected, onSelect }: DrillTabsProps) => {
  const handleKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    const target = {
      ArrowLeft: "moves",
      Home: "moves",
      ArrowRight: "replies",
      End: "replies",
    }[event.key] as DrillReviewTab | undefined;
    if (!target) return;
    event.preventDefault();
    // The move list listens on the window for the same arrow keys.
    event.stopPropagation();
    onSelect(target);
    document.getElementById(`${id}-${target}-tab`)?.focus();
  };

  return (
    <div
      className="segmented-toggle drill-tabs"
      role="tablist"
      aria-label="Moves or replies"
    >
      {TABS.map(({ tab, label }) => {
        const isSelected = tab === selected;
        return (
          <button
            key={tab}
            id={`${id}-${tab}-tab`}
            className={`chess-button toggle${isSelected ? " active" : ""}`}
            type="button"
            role="tab"
            aria-selected={isSelected}
            aria-controls={`${id}-${tab}-panel`}
            tabIndex={isSelected ? 0 : -1}
            onClick={() => onSelect(tab)}
            onKeyDown={handleKeyDown}
          >
            {label}
          </button>
        );
      })}
    </div>
  );
};

export default DrillTabs;
