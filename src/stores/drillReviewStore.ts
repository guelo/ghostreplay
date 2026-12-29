import { create } from "zustand";
import type {
  DrillStopCorrection,
  DrillTerminalReason,
} from "../components/chess-game/domain/status";
import { getStoredUserId } from "../contexts/authStorage";
import type { DrillReplyTree } from "../utils/api";

export type DrillReviewTab = "moves" | "replies";

/**
 * How a drill ended, kept for the screen after the drill has been left. The game store
 * then only says "abandoned", which is neither the miss nor the clear. Everything else on
 * the screen (run, tally, miss numbers) is still in the game store.
 */
export type FinishedDrill = {
  /** Null when the player finished a cleared drill. */
  terminalReason: DrillTerminalReason;
  correction: DrillStopCorrection | null;
};

export type ReplyTreeView = {
  /** What the player opened or closed, by id. Everything else keeps its default. */
  toggled: Readonly<Record<string, boolean>>;
  selectedReplyId: string | null;
  /** Every reply selected so far. The way to each stays open after it is closed. */
  visitedReplyIds: readonly string[];
  /** The selected reply's moves are on screen, waiting for Start or Cancel. */
  isPreviewing: boolean;
  /**
   * The reply whose next decision narrow screens show. Null is the opening itself, and
   * undefined the deepest decision that was played.
   */
  place: string | null | undefined;
};

export const NEW_REPLY_TREE_VIEW: ReplyTreeView = {
  toggled: {},
  selectedReplyId: null,
  visitedReplyIds: [],
  isPreviewing: false,
  place: undefined,
};

export type DrillReviewError = {
  /** Where the failed start came from. */
  tab: DrillReviewTab;
  message: string;
};

export type DrillReview = {
  /** Who the replies belong to. */
  owner: string | null;
  sessionId: string;
  tab: DrillReviewTab;
  finished: FinishedDrill | null;
  /** The one snapshot. `data` outlives a refresh, and one that fails. */
  tree: {
    status: "idle" | "loading" | "ready" | "error";
    data: DrillReplyTree | null;
  };
  view: ReplyTreeView;
  error: DrillReviewError | null;
  /** Positions the server found nothing below. */
  exhaustedFocusFens: readonly string[];
};

type DrillReviewPatch = Partial<Omit<DrillReview, "owner" | "sessionId">>;

type DrillReviewStore = {
  review: DrillReview | null;
  /** The record of this drill, made when there is none. */
  open: (sessionId: string) => DrillReview;
  /** Ignored once the drill or the account is no longer the one on record. */
  update: (
    sessionId: string,
    patch: DrillReviewPatch | ((review: DrillReview) => DrillReviewPatch),
  ) => void;
  clear: () => void;
};

const newReview = (sessionId: string): DrillReview => ({
  owner: getStoredUserId(),
  sessionId,
  tab: "moves",
  finished: null,
  tree: { status: "idle", data: null },
  view: NEW_REPLY_TREE_VIEW,
  error: null,
  exhaustedFocusFens: [],
});

export const ownsDrillReview = (
  review: DrillReview | null,
  sessionId: string | null,
): review is DrillReview =>
  review !== null &&
  review.sessionId === sessionId &&
  review.owner === getStoredUserId();

/**
 * What the player is looking at after a drill: one record, for one drill of one account.
 * Outside ChessGame, because /drill-analysis unmounts that and comes back.
 */
export const useDrillReviewStore = create<DrillReviewStore>((set, get) => ({
  review: null,
  open: (sessionId) => {
    const current = get().review;
    if (ownsDrillReview(current, sessionId)) return current;
    const review = newReview(sessionId);
    set({ review });
    return review;
  },
  update: (sessionId, patch) =>
    set(({ review }) =>
      ownsDrillReview(review, sessionId)
        ? {
            review: {
              ...review,
              ...(typeof patch === "function" ? patch(review) : patch),
            },
          }
        : {},
    ),
  clear: () => set({ review: null }),
}));
