import {
  memo,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  formatScore,
  getGradeText,
  getGradeToken,
  getPriorityLabel,
} from "../../../openings/format";
import type {
  OpeningLineageItem,
  OpeningScoreDeltaItem,
  OpeningScoreStatus,
} from "../../../utils/api";
import {
  badgeFor,
  describeOpeningDeltaBadge,
  formatOpeningDeltaValue,
  resolveOpeningScore,
  type OpeningDeltaBadge,
} from "../../../utils/openingDeltaBadge";
import { numberedMove } from "../domain/drillProgress";
import "./OpeningsBar.css";

type OpeningsBarProps = {
  /** Named positions in the order they were played. */
  lineage: OpeningLineageItem[];
  /** Ply of each item's `moves[0]` (1 = White's move 1). */
  startPly: number;
  scoreChanges?: OpeningScoreDeltaItem[] | null;
  scoreStatus?: OpeningScoreStatus;
  pendingScoreIndices?: ReadonlySet<number>;
  /** The drill's current variation, attached below the bar in both states. */
  variationSlot?: ReactNode;
  /** A copy of the same size without controls, for the hidden bar that holds the place
   *  of an open one. Only needed when the slot has controls. */
  variationPlaceholder?: ReactNode;
};

/** Kept clear between the open list and the bottom of the viewport. */
const VIEWPORT_MARGIN_PX = 10;
/** Kept clear between a lifted panel and the row of game controls. */
const CONTROLS_MARGIN_PX = 4;
const CUE_INSET_PX = 8;
const MIN_CUE_PX = 22;

type ScrollCue = { earlier: boolean; later: boolean };
const NO_SCROLL: ScrollCue = { earlier: false, later: false };

const scrollHint = ({ earlier, later }: ScrollCue): string | null => {
  if (earlier && later) return "Scroll through openings";
  if (earlier) return "Scroll for earlier openings";
  if (later) return "Scroll for later openings";
  return null;
};

const BookIcon = () => (
  <svg
    className="openings-bar__icon"
    width="18"
    height="18"
    viewBox="0 0 24 24"
    aria-hidden="true"
  >
    <path d="M12 6.1C9 4 4.6 4.3 2 5.3v14c2.6-1 7-1.3 10 .8 3-2.1 7.4-1.8 10-.8v-14c-2.6-1-7-1.3-10 .8z" />
    <path d="M12 6v14M5 9q2.1-.5 4 .2M5 12.5q2.1-.5 4 .2M15 9.2q1.9-.7 4-.2M15 12.7q1.9-.7 4-.2" />
  </svg>
);

const Chevron = ({ up }: { up: boolean }) => (
  <svg
    className="openings-bar__icon"
    width="19"
    height="19"
    viewBox="0 0 24 24"
    aria-hidden="true"
  >
    <path d={up ? "M6 15l6-6 6 6" : "M6 9l6 6 6-6"} />
  </svg>
);

const Score = ({
  score,
  badge,
  isPending,
}: {
  score: number | null;
  badge: OpeningDeltaBadge | null;
  isPending: boolean;
}) => (
  <span className="openings-bar__score">
    {isPending ? (
      <span className="openings-bar__score-loading">
        <span className="sr-only">Score loading</span>
      </span>
    ) : (
      <span className="openings-bar__score-value">
        <span aria-hidden={score === null}>
          {formatScore(score)}
        </span>
        {score === null ? (
          <span className="sr-only">No score</span>
        ) : (
          <span
            className={`openings-bar__grade openings-bar__grade--${getGradeToken(score)}`}
            role="img"
            aria-label={getGradeText(score)}
          >
            {getPriorityLabel(score)}
          </span>
        )}
      </span>
    )}
    {badge && (
      <span
        className={`openings-bar__change openings-bar__change--${badge.dir}`}
        role="img"
        aria-label={describeOpeningDeltaBadge(badge)}
      >
        {badge.dir === "up" ? "▲ +" : "▼ "}
        {formatOpeningDeltaValue(badge.diff)}
      </span>
    )}
  </span>
);

/**
 * The openings played so far, on phones (g-xzphb). One bar names the current opening;
 * tapping it opens the earlier ones over the left of the evaluation graph.
 *
 * Opening the list must not move anything else. The panel is taken out of flow, and a
 * hidden copy of the collapsed bar holds its place, because a long name makes that
 * bar taller than the open header.
 *
 * Renders two children for the game grid: the bar, and while open a layer over the graph
 * that closes the list, so a tap meant to dismiss it never selects a move.
 */
const OpeningsBar = ({
  lineage,
  startPly,
  scoreChanges,
  scoreStatus = "ready",
  pendingScoreIndices,
  variationSlot,
  variationPlaceholder = variationSlot,
}: OpeningsBarProps) => {
  const listId = useId();
  const [isOpen, setIsOpen] = useState(false);
  const [cue, setCue] = useState<ScrollCue>(NO_SCROLL);
  const rootRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const entries = useMemo(() => {
    const changeByKey = new Map(
      (scoreChanges ?? []).map((change) => [change.opening_key, change]),
    );
    return lineage.map((item, index) => {
      const change = changeByKey.get(item.opening_key);
      const san = item.moves.at(-1);
      return {
        key: `${item.opening_key}:${index}`,
        name: item.opening_name,
        move:
          san === undefined
            ? null
            : numberedMove(startPly + item.moves.length - 1, san),
        score: resolveOpeningScore(change, item.score),
        badge: badgeFor(change),
        isPending:
          !change &&
          (scoreStatus === "pending" || pendingScoreIndices?.has(index) === true),
      };
    });
  }, [lineage, startPly, scoreChanges, scoreStatus, pendingScoreIndices]);
  const current = entries.at(-1);
  const currentKey = current?.key;

  const syncCue = useCallback(() => {
    const list = listRef.current;
    if (!list) return;
    const max = list.scrollHeight - list.clientHeight;
    const top = Math.max(0, Math.min(list.scrollTop, max));
    const earlier = top > 0.5;
    const later = top < max - 0.5;
    setCue((previous) =>
      previous.earlier === earlier && previous.later === later
        ? previous
        : { earlier, later },
    );
    const track = list.clientHeight - CUE_INSET_PX * 2;
    const length = Math.max(
      MIN_CUE_PX,
      (track * list.clientHeight) / list.scrollHeight,
    );
    const offset = max > 0 ? ((track - length) * top) / max : 0;
    panelRef.current?.style.setProperty("--openings-cue-length", `${length}px`);
    panelRef.current?.style.setProperty("--openings-cue-offset", `${offset}px`);
  }, []);

  // Lift the open panel over the move strip when the list would run off screen. It
  // stops below the game controls; on a shorter screen the page scrolls instead.
  const fitPanel = useCallback(() => {
    const panel = panelRef.current;
    const list = listRef.current;
    if (!panel || !list) return;
    panel.style.transform = "";
    const overflow =
      list.getBoundingClientRect().bottom -
      (window.innerHeight - VIEWPORT_MARGIN_PX);
    const controls = rootRef.current?.parentElement?.querySelector(".controls-row");
    const room = controls
      ? panel.getBoundingClientRect().top -
        controls.getBoundingClientRect().bottom -
        CONTROLS_MARGIN_PX
      : 0;
    const lift = Math.ceil(Math.max(0, Math.min(overflow, room)));
    if (lift > 0) panel.style.transform = `translateY(-${lift}px)`;
  }, []);

  // Start at the current opening, and return to it when a move reaches a new one.
  useLayoutEffect(() => {
    const list = listRef.current;
    if (isOpen && list) list.scrollTop = list.scrollHeight;
  }, [isOpen, currentKey]);

  useLayoutEffect(() => {
    const panel = panelRef.current;
    const layout = rootRef.current?.parentElement;
    if (!isOpen || !panel || !layout) return;
    const settle = () => {
      fitPanel();
      syncCue();
    };
    // Rows above come and go with drill messages, and the list grows with the game.
    const observer = new ResizeObserver(settle);
    for (const area of layout.children) observer.observe(area);
    if (listRef.current?.firstElementChild) {
      observer.observe(listRef.current.firstElementChild);
    }
    window.addEventListener("resize", settle);
    // Where the page scrolls, the room below the list changes as it does.
    window.addEventListener("scroll", fitPanel, { passive: true });
    fitPanel();
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", settle);
      window.removeEventListener("scroll", fitPanel);
      panel.style.transform = "";
    };
  }, [isOpen, fitPanel, syncCue]);

  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setIsOpen(false);
      toggleRef.current?.focus({ preventScroll: true });
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [isOpen]);

  if (!current) return null;

  const summary = (
    <>
      <BookIcon />
      <span className="openings-bar__name">{current.name}</span>
      <Score
        score={current.score}
        badge={current.badge}
        isPending={current.isPending}
      />
      <Chevron up={false} />
    </>
  );
  const hint = scrollHint(cue);

  return (
    <>
      <div
        className={`openings-bar${isOpen ? " openings-bar--open" : ""}`}
        ref={rootRef}
      >
        {isOpen && (
          <div className="openings-bar__placeholder" aria-hidden="true">
            <div className="openings-bar__header">{summary}</div>
            {variationPlaceholder}
          </div>
        )}
        <div className="openings-bar__panel" ref={panelRef}>
          <button
            type="button"
            className="openings-bar__header"
            ref={toggleRef}
            aria-expanded={isOpen}
            aria-controls={isOpen ? listId : undefined}
            onClick={() => setIsOpen((open) => !open)}
          >
            {isOpen ? (
              <>
                <BookIcon />
                <span className="openings-bar__title">
                  Openings{" "}
                  <span className="openings-bar__count">{entries.length}</span>
                </span>
                {hint && (
                  <span className="openings-bar__hint" aria-hidden="true">
                    {hint}
                  </span>
                )}
                <Chevron up />
              </>
            ) : (
              <>
                <span className="sr-only">Current opening:</span>{" "}
                {summary}
              </>
            )}
          </button>
          {variationSlot}
          {isOpen && (
            <div
              className={[
                "openings-bar__popover",
                cue.earlier ? "openings-bar__popover--earlier" : "",
                cue.later ? "openings-bar__popover--later" : "",
              ]
                .filter(Boolean)
                .join(" ")}
            >
              <div
                className="openings-bar__list"
                id={listId}
                ref={listRef}
                role="region"
                aria-label="Openings played"
                tabIndex={0}
                onScroll={syncCue}
              >
                <ol>
                  {entries.map((entry) => (
                    <li
                      key={entry.key}
                      className="openings-bar__row"
                      aria-current={entry.key === currentKey || undefined}
                    >
                      <span className="openings-bar__row-top">
                        <span>{entry.move}</span>
                        <Score
                          score={entry.score}
                          badge={entry.badge}
                          isPending={entry.isPending}
                        />
                      </span>
                      <span className="openings-bar__row-name">{entry.name}</span>
                    </li>
                  ))}
                </ol>
              </div>
              {hint && <span className="openings-bar__cue" aria-hidden="true" />}
            </div>
          )}
        </div>
      </div>
      {isOpen && (
        <button
          type="button"
          className="openings-bar-dismiss"
          aria-label="Close openings"
          tabIndex={-1}
          onClick={() => setIsOpen(false)}
        />
      )}
    </>
  );
};

export default memo(OpeningsBar);
