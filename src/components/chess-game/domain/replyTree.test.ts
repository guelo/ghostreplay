import { describe, expect, it } from "vitest";
import { makeReplyTree } from "../../../test/replyTreeFixture";
import type { DrillAssignment } from "../../../utils/api";
import {
  focusFallbackText,
  focusMove,
  groupsAfter,
  indexReplyTree,
  onlyMoveStretch,
  replyPath,
  stretchMoves,
} from "./replyTree";

const index = indexReplyTree(makeReplyTree());

describe("reply tree", () => {
  it("separates the player's own choices at the opening", () => {
    expect(index.roots.map((group) => group.player_move)).toEqual(["1...e5", "1...c5"]);
  });

  it("starts at the reply behind the last decision played", () => {
    expect(index.playedPlace).toBe("r-nf3");
    expect(indexReplyTree(makeReplyTree({ played_group_ids: [] })).playedPlace).toBeNull();
  });

  it("knows the way to a reply, and none to one that is gone", () => {
    expect(replyPath(index, "r-c3").map((reply) => reply.san)).toEqual([
      "2.Nf3",
      "3.Bc4",
      "4.c3",
    ]);
    expect(replyPath(index, "gone")).toEqual([]);
  });

  it("joins only decisions without a choice on either side", () => {
    const [afterItalian] = groupsAfter(index, index.replies.get("r-it")!);
    const stretch = onlyMoveStretch(index, afterItalian);
    expect(stretchMoves(stretch)).toBe("3...Bc5 4.c3 Nf6 5.d3");
    expect(onlyMoveStretch(index, index.roots[0])).toEqual([]);
    // A lone decision is no shorter as a summary.
    expect(onlyMoveStretch(index, index.groups.get("g-nf6")!)).toEqual([]);
  });

  it("does not call a cut-off branch the only continuation", () => {
    const tree = makeReplyTree();
    tree.groups[3].replies[0].children_truncated = true;
    const cut = indexReplyTree(tree);
    expect(onlyMoveStretch(cut, cut.groups.get("g-bc5")!)).toEqual([]);
  });

  it("numbers the move a focus ends on from its own line", () => {
    expect(focusMove({ fen: "f", line: ["e2e4", "e7e5", "g1f3"] })).toBe("2.Nf3");
    expect(focusMove({ fen: "f", line: ["e2e4", "e7e5"] })).toBe("1...e5");
    expect(focusMove({ fen: "f", line: ["e2e5"] })).toBeNull();
  });

  it("explains a focused drill only when nothing below the focus was picked", () => {
    const assignment = {
      focus: { fen: "f", line: [] },
      fallback_reason: null,
    } as unknown as DrillAssignment;
    expect(focusFallbackText(assignment, "2.Nf3")).toBeNull();
    expect(
      focusFallbackText({ ...assignment, fallback_reason: "no_known_move" }, "2.Nf3"),
    ).toContain("2.Nf3");
    expect(
      focusFallbackText(
        { ...assignment, focus: null, fallback_reason: "no_known_move" },
        null,
      ),
    ).toBeNull();
  });
});
