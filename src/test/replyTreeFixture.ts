import { Chess } from "chess.js";
import type {
  DrillReplyTree,
  DrillTreeGroup,
  DrillTreeReply,
  DrillVariationProgress,
} from "../utils/api";

/** Black after 1.e4, so the player moves first and has one group for each known move. */
const ANCHOR_LINE = ["e2e4"];
const fenAfter = (line: string[]): string => {
  const board = new Chess();
  for (const uci of line) board.move({ from: uci.slice(0, 2), to: uci.slice(2, 4) });
  return board.fen();
};

export const progress = (
  best_run: number,
  clear_count = 0,
  missed_last_time = false,
): DrillVariationProgress => ({ best_run, clear_count, missed_last_time });

const reply = (
  id: string,
  san: string,
  line: string[],
  preview: string,
  overrides: Partial<DrillTreeReply> = {},
): DrillTreeReply => ({
  id,
  san,
  position_fen: fenAfter(line),
  progress: progress(0),
  pick: { parent_fen: fenAfter(line.slice(0, -1)), uci: line.at(-1)!, line },
  preview,
  within_focus: true,
  child_group_ids: [],
  children_truncated: false,
  focus_option: null,
  focus_unavailable_reason: "no_book_replies",
  ...overrides,
});

const group = (
  id: string,
  parent_reply_id: string | null,
  player_move: string,
  replies: DrillTreeReply[],
): DrillTreeGroup => ({
  id,
  parent_reply_id,
  decision_fen: replies[0].pick.parent_fen,
  player_move,
  cleared: replies.filter((item) => item.progress.clear_count > 0).length,
  total: replies.length,
  replies,
});

const KNIGHT = [...ANCHOR_LINE, "e7e5", "g1f3"];
const ITALIAN = [...KNIGHT, "b8c6", "f1c4"];

/**
 * 1...e5   2.Nf3 (played) → 2...Nc6  3.Bb5, 3.Bc4 → 3...Bc5 4.c3 Nf6 5.d3 (no choice)
 *          2.Bc4
 * 1...c5   2.Nc3
 */
export const makeReplyTree = (
  overrides: Partial<DrillReplyTree> = {},
): DrillReplyTree => ({
  version: 1,
  session_id: "drill-finish",
  player_color: "black",
  anchor: {
    opening_key: fenAfter(ANCHOR_LINE),
    opening_name: "King's Pawn Game",
    opening_family: "King's Pawn Game",
    eco: "B00",
    depth: 1,
    line: null,
    route_mode: "auto",
  },
  focus: null,
  groups: [
    group("g-e5", null, "1...e5", [
      reply("r-nf3", "2.Nf3", KNIGHT, "1...e5 2.Nf3", {
        progress: progress(3, 4),
        child_group_ids: ["g-nc6"],
        focus_option: { fen: fenAfter(KNIGHT), line: KNIGHT },
        focus_unavailable_reason: null,
      }),
      reply("r-bc4", "2.Bc4", [...ANCHOR_LINE, "e7e5", "f1c4"], "1...e5 2.Bc4"),
    ]),
    group("g-c5", null, "1...c5", [
      reply("r-nc3", "2.Nc3", [...ANCHOR_LINE, "c7c5", "b1c3"], "1...c5 2.Nc3", {
        progress: progress(0, 0, true),
        focus_unavailable_reason: "no_known_move",
      }),
    ]),
    group("g-nc6", "r-nf3", "2...Nc6", [
      reply("r-bb5", "3.Bb5", [...KNIGHT, "b8c6", "f1b5"], "1...e5 2.Nf3 Nc6 3.Bb5", {
        progress: progress(2, 0, true),
      }),
      reply("r-it", "3.Bc4", ITALIAN, "1...e5 2.Nf3 Nc6 3.Bc4", {
        child_group_ids: ["g-bc5"],
        focus_option: { fen: fenAfter(ITALIAN), line: ITALIAN },
        focus_unavailable_reason: null,
      }),
    ]),
    group("g-bc5", "r-it", "3...Bc5", [
      reply(
        "r-c3",
        "4.c3",
        [...ITALIAN, "f8c5", "c2c3"],
        "1...e5 2.Nf3 Nc6 3.Bc4 Bc5 4.c3",
        { child_group_ids: ["g-nf6"] },
      ),
    ]),
    group("g-nf6", "r-c3", "4...Nf6", [
      reply(
        "r-d3",
        "5.d3",
        [...ITALIAN, "f8c5", "c2c3", "g8f6", "d2d3"],
        "1...e5 2.Nf3 Nc6 3.Bc4 Bc5 4.c3 Nf6 5.d3",
      ),
    ]),
  ],
  played_group_ids: ["g-e5", "g-nc6"],
  truncated: false,
  root_truncated: false,
  empty_reason: null,
  ...overrides,
});
