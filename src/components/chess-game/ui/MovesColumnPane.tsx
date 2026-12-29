import { useLayoutEffect, useRef } from "react";
import type { ReactNode, UIEvent } from "react";
import { drillReviewScroll } from "../../../services/drillReview";
import type { DrillReviewTab } from "../../../stores/drillReviewStore";

type MovesColumnPaneProps = {
  /** Prefix of the element ids that tie the panel to its tab. */
  id: string;
  tab: DrillReviewTab;
  /** Null while there are no tabs, and this is the whole column. */
  selectedTab: DrillReviewTab | null;
  sessionId: string | null;
  children: ReactNode;
};

/**
 * One view of the moves column. The other one stays mounted, but out of the layout, so it
 * has no focusable controls and keeps its state. Browsers may drop the scroll position of
 * an element without a layout, and leaving for the analysis unmounts it, so positions are
 * noted as they change and put back when the view is shown again.
 */
const MovesColumnPane = ({
  id,
  tab,
  selectedTab,
  sessionId,
  children,
}: MovesColumnPaneProps) => {
  const ref = useRef<HTMLDivElement>(null);
  const isTabbed = selectedTab !== null;
  const isShown = !isTabbed || selectedTab === tab;

  useLayoutEffect(() => {
    const pane = ref.current;
    if (!isTabbed || !isShown || !sessionId || !pane) return;
    for (const [key, [top, left]] of drillReviewScroll(sessionId)) {
      const [owner, className] = key.split(" ");
      if (owner !== tab) continue;
      const element = pane.classList.contains(className)
        ? pane
        : pane.getElementsByClassName(className)[0];
      if (!element) continue;
      element.scrollTop = top;
      element.scrollLeft = left;
    }
  }, [isShown, isTabbed, sessionId, tab]);

  // In the capture phase, because scroll events do not bubble up from the lists inside.
  const handleScroll = (event: UIEvent<HTMLDivElement>) => {
    if (!isTabbed || !isShown || !sessionId) return;
    const element = event.target as HTMLElement;
    const className = element.classList[0];
    if (!className) return;
    drillReviewScroll(sessionId).set(`${tab} ${className}`, [
      element.scrollTop,
      element.scrollLeft,
    ]);
  };

  return (
    <div
      ref={ref}
      className={`moves-pane moves-pane--${tab}${isTabbed ? " moves-pane--tabbed" : ""}`}
      hidden={!isShown}
      onScrollCapture={handleScroll}
      {...(isTabbed && {
        role: "tabpanel",
        id: `${id}-${tab}-panel`,
        "aria-labelledby": `${id}-${tab}-tab`,
      })}
    >
      {children}
    </div>
  );
};

export default MovesColumnPane;
