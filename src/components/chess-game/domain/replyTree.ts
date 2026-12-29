import { Chess } from "chess.js";
import type {
  DrillAssignment,
  DrillFocus,
  DrillReplyTree,
  DrillTreeEmptyReason,
  DrillTreeGroup,
  DrillTreeReply,
} from "../../../utils/api";
import { numberedMove } from "./drillProgress";

export type ReplyTreeIndex = {
  /** The decisions at the opening itself. */
  roots: DrillTreeGroup[];
  groups: ReadonlyMap<string, DrillTreeGroup>;
  replies: ReadonlyMap<string, DrillTreeReply>;
  /** The group each reply belongs to. */
  groupOf: ReadonlyMap<string, DrillTreeGroup>;
  playedGroupIds: ReadonlySet<string>;
  /** The reply behind the deepest decision played. Null is the opening itself. */
  playedPlace: string | null;
};

export const indexReplyTree = (tree: DrillReplyTree): ReplyTreeIndex => {
  const groups = new Map(tree.groups.map((group) => [group.id, group]));
  const last = groups.get(tree.played_group_ids.at(-1) ?? "");
  return {
    roots: tree.groups.filter((group) => group.parent_reply_id === null),
    groups,
    replies: new Map(
      tree.groups.flatMap((group) => group.replies.map((reply) => [reply.id, reply])),
    ),
    groupOf: new Map(
      tree.groups.flatMap((group) => group.replies.map((reply) => [reply.id, group])),
    ),
    playedGroupIds: new Set(tree.played_group_ids),
    playedPlace: last?.parent_reply_id ?? null,
  };
};

/** The player's known moves after a reply, each with the decision it leads to. */
export const groupsAfter = (
  index: ReplyTreeIndex,
  reply: DrillTreeReply,
): DrillTreeGroup[] =>
  reply.child_group_ids.flatMap((id) => index.groups.get(id) ?? []);

/** The replies on the way from the opening to this one, itself included. */
export const replyPath = (
  index: ReplyTreeIndex,
  replyId: string | null,
): DrillTreeReply[] => {
  const path: DrillTreeReply[] = [];
  let id = replyId;
  while (id !== null) {
    const reply = index.replies.get(id);
    if (!reply) return [];
    path.unshift(reply);
    id = index.groupOf.get(id)?.parent_reply_id ?? null;
  }
  return path;
};

/**
 * Decisions in a row where the opponent has one reply and the player one known move.
 * Empty when there is only one: a single row is as short as its own summary.
 */
export const onlyMoveStretch = (
  index: ReplyTreeIndex,
  first: DrillTreeGroup,
): DrillTreeGroup[] => {
  const stretch: DrillTreeGroup[] = [];
  let next: DrillTreeGroup | undefined = first;
  while (next && next.total === 1 && next.replies.length === 1) {
    stretch.push(next);
    const [reply]: DrillTreeReply[] = next.replies;
    const after = groupsAfter(index, reply);
    next = after.length === 1 && !reply.children_truncated ? after[0] : undefined;
  }
  return stretch.length > 1 ? stretch : [];
};

/** "6...e6 7.f4 Be7" from separately numbered moves, one after the other. */
export const joinMoves = (moves: Array<string | null>): string =>
  moves
    .filter((move) => move !== null)
    .map((move, index) => (index === 0 ? move : move.replace(/^\d+\.{3}/, "")))
    .join(" ");

export const stretchMoves = (stretch: DrillTreeGroup[]): string =>
  joinMoves(stretch.flatMap((group) => [group.player_move, group.replies[0].san]));

/** "6...e6 7.f4": one step of the way down. */
export const stepMoves = (index: ReplyTreeIndex, reply: DrillTreeReply): string =>
  joinMoves([index.groupOf.get(reply.id)?.player_move ?? null, reply.san]);

/** "7.f4", the move a focus ends on. Null when its line cannot be replayed. */
export const focusMove = (focus: DrillFocus): string | null => {
  const board = new Chess();
  let san: string | null = null;
  try {
    for (const uci of focus.line) {
      san = board.move({
        from: uci.slice(0, 2),
        to: uci.slice(2, 4),
        promotion: uci.slice(4) || undefined,
      }).san;
    }
  } catch {
    return null;
  }
  return san && numberedMove(focus.line.length, san);
};

export const EMPTY_TREE_TEXT: Record<DrillTreeEmptyReason, string> = {
  anchor_off_book:
    "This opening isn't in the opening book, so there are no replies to show.",
  anchor_unavailable:
    "The moves that lead to this opening aren't known, so its replies can't be shown.",
  no_book_replies: "The opening book has no replies below this opening.",
  no_known_move:
    "You haven't played a book move from this opening yet. Its replies appear here once you have.",
};

/** Why nothing can be practiced below a reply. */
export const practiceGapText = (reply: DrillTreeReply): string =>
  reply.focus_unavailable_reason === "no_known_move"
    ? `You haven't played a book move after ${reply.san} yet, so there is nothing deeper to practice.`
    : `The opening book has no replies below ${reply.san}.`;

/** Why a focused drill practices the focus itself. Null when it practices a reply below. */
export const focusFallbackText = (
  assignment: DrillAssignment | null,
  move: string | null,
): string | null => {
  if (!assignment?.focus || !assignment.fallback_reason) return null;
  const place = move ?? "this position";
  return assignment.fallback_reason === "no_known_move"
    ? `You haven't played a book move after ${place} yet, so this drill starts at ${place} itself.`
    : `No reply below ${place} could be set up, so this drill starts at ${place} itself.`;
};
