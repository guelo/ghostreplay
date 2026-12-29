import type {
  DrillClearOutcome,
  DrillVariationProgress,
} from "../../../utils/api";
import { DRILL_CLEAR_RUN, type VariationChallenge } from "./drillProgress";
import type { EndGameAnnouncement } from "./status";
import { DRILL_CLEAR_ANNOUNCEMENT } from "./status";

/** What is known about a reply before this drill. Null when the history has not loaded. */
export type VariationStatus = {
  isCleared: boolean;
  /** "New", "Best 2/3" or "Cleared". */
  accomplishment: string;
  /** "3 times". Optional detail, dropped first when space is short. */
  times: string | null;
  isMissed: boolean;
};

const plural = (count: number, one: string, many: string): string =>
  `${count} ${count === 1 ? one : many}`;

export const variationStatus = (
  variations: Record<string, DrillVariationProgress> | null,
  positionFen: string,
): VariationStatus | null =>
  variations && progressStatus(variations[positionFen]);

/** An absent position is new. */
export const progressStatus = (
  progress: DrillVariationProgress | undefined,
): VariationStatus => {
  const isCleared = (progress?.clear_count ?? 0) > 0;
  const isMissed = progress?.missed_last_time ?? false;
  return {
    isCleared,
    accomplishment: isCleared
      ? "Cleared"
      : progress?.best_run
        ? `Best ${progress.best_run}/${DRILL_CLEAR_RUN}`
        : // A reply that was missed at once is not new any more.
          isMissed
          ? ""
          : "New",
    times:
      progress && progress.clear_count > 1
        ? plural(progress.clear_count, "time", "times")
        : null,
    isMissed,
  };
};

const DAY_SECONDS = 86_400;

/**
 * The one card a drill can earn, for its own target only. Null when the clear should
 * stay quiet: an ordinary repeat, or a save that had already been reported.
 */
export const drillClearAnnouncement = (
  finish: DrillClearOutcome | null | undefined,
  targetLabel: string | null,
): EndGameAnnouncement | null => {
  if (!finish?.is_new) return null;
  switch (finish.kind) {
    case "first":
      return DRILL_CLEAR_ANNOUNCEMENT;
    case "recovery":
      return {
        outcome: "drill-clear",
        headline: "Got it this time!",
        reason: "You missed this line last time",
      };
    case "return": {
      const days = Math.floor((finish.elapsed_seconds ?? 0) / DAY_SECONDS);
      return {
        outcome: "drill-clear",
        headline: "Cleared again",
        reason: [
          targetLabel,
          `Previous drill clear ${plural(days, "day", "days")} ago`,
        ]
          .filter(Boolean)
          .join(" · "),
      };
    }
    default:
      return null;
  }
};

/**
 * What changed deeper in the line. The target is left out, because the headline and the
 * run already cover it.
 */
export const deeperChangesText = ({
  clears,
  challenges,
  variations,
  targetFen,
}: {
  clears: DrillClearOutcome[];
  challenges: VariationChallenge[];
  variations: Record<string, DrillVariationProgress> | null;
  targetFen: string | null;
}): string | null => {
  const deeper = clears.filter((clear) => clear.position_fen !== targetFen);
  const count = (kind: DrillClearOutcome["kind"]) =>
    deeper.filter((clear) => clear.kind === kind).length;
  // A better partial run counts only against an earlier one. A clear is already listed.
  const improved = new Set(
    challenges
      .filter(({ positionFen, run }) => {
        const earlier = variations?.[positionFen];
        return (
          positionFen !== targetFen &&
          earlier !== undefined &&
          earlier.clear_count === 0 &&
          earlier.best_run > 0 &&
          run > earlier.best_run
        );
      })
      .map(({ positionFen }) => positionFen),
  ).size;
  const parts: Array<[number, string, string]> = [
    [count("first"), "new variation cleared", "new variations cleared"],
    [count("recovery"), "earlier miss recovered", "earlier misses recovered"],
    [count("return"), "variation cleared again", "variations cleared again"],
    [improved, "personal best improved", "personal bests improved"],
  ];
  const text = parts
    .filter(([total]) => total > 0)
    .map(([total, one, many]) => plural(total, one, many))
    .join(" · ");
  return text || null;
};

/** "This session: 4 cleared, 2 new". Null until something has been cleared. */
export const drillTallyText = (cleared: number, firsts: number): string | null =>
  cleared === 0
    ? null
    : `This session: ${cleared} cleared${firsts > 0 ? `, ${firsts} new` : ""}`;
