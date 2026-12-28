import { describe, expect, it } from "vitest";
import type { DrillClearOutcome } from "../../../utils/api";
import {
  currentVariation,
  numberedMove,
  variationChallenges,
} from "./drillProgress";
import {
  deeperChangesText,
  drillClearAnnouncement,
  drillTallyText,
  variationStatus,
} from "./drillRecap";
import type { MoveRecord } from "./movePresentation";

const move = (san: string, bookReplyFen?: string): MoveRecord => ({
  san,
  uci: "",
  fen: "",
  bookReplyFen,
});

// The design's example: 6.Bg5 delivers the target at ply 11 and Black answers.
const NAJDORF = [
  ...Array.from({ length: 10 }, () => move("?", "before the target")),
  move("Bg5", "bg5"),
  move("e6"),
  move("f4", "f4"),
  move("Qc7"),
  move("Qf3", "qf3"),
  move("b5"),
  move("O-O-O", "castles"),
];

const runs = (history: MoveRecord[], accepted: number | null) =>
  variationChallenges(history, 11, accepted, "black").map(({ label, run }) => [
    label,
    run,
  ]);

describe("variationChallenges", () => {
  it("counts one good move for every open reply", () => {
    expect(runs(NAJDORF, 16)).toEqual([
      ["6.Bg5", 3],
      ["7.f4", 2],
      ["8.Qf3", 1],
      ["9.O-O-O", 0],
    ]);
  });

  it("clears the next reply with each further move", () => {
    const longer = [...NAJDORF, move("b4"), move("e5"), move("Bb7")];
    expect(runs(longer, 18).map(([, run]) => run)).toEqual([3, 3, 2, 1]);
    expect(runs(longer, 20).map(([, run]) => run)).toEqual([3, 3, 3, 2]);
  });

  it("rewinds with the board", () => {
    expect(runs(NAJDORF.slice(0, 13), 12)).toEqual([
      ["6.Bg5", 1],
      ["7.f4", 0],
    ]);
  });

  it("has none until the target is confirmed", () => {
    expect(variationChallenges(NAJDORF, null, null, "black")).toEqual([]);
  });

  it("numbers Black's replies with dots", () => {
    expect(numberedMove(14, "b5")).toBe("7...b5");
  });
});

describe("currentVariation", () => {
  // 9.a3 leaves the book, so 8.Qf3 at ply 15 is the last reply to answer.
  const past = [...NAJDORF.slice(0, 16), move("a3")];
  const shown = (history: MoveRecord[], accepted: number) =>
    currentVariation(
      variationChallenges(history, 11, accepted, "black"),
      history.length,
    )?.label ?? null;

  it("shows the latest book reply", () => {
    expect(shown(NAJDORF, 16)).toBe("9.O-O-O");
  });

  it("keeps the deepest open reply past the book, then goes", () => {
    expect(shown(past, 16)).toBe("8.Qf3");
    const cleared = [...past, move("h6"), move("a4"), move("g6")];
    expect(shown(cleared, 20)).toBe("8.Qf3");
    expect(shown([...cleared, move("a5")], 20)).toBeNull();
  });
});

describe("variationStatus", () => {
  const status = (best_run: number, clear_count: number, missed_last_time: boolean) => {
    const found = variationStatus(
      { p: { best_run, clear_count, missed_last_time } },
      "p",
    )!;
    return [found.accomplishment, found.times, found.isMissed];
  };

  it("keeps the accomplishment and the retry flag apart", () => {
    expect(status(0, 0, true)).toEqual(["", null, true]);
    expect(status(1, 0, false)).toEqual(["Best 1/3", null, false]);
    expect(status(2, 0, true)).toEqual(["Best 2/3", null, true]);
    expect(status(3, 1, false)).toEqual(["Cleared", null, false]);
    expect(status(3, 4, true)).toEqual(["Cleared", "4 times", true]);
  });

  it("calls a reply new only once the history has loaded", () => {
    expect(variationStatus(null, "p")).toBeNull();
    expect(variationStatus({}, "p")?.accomplishment).toBe("New");
  });
});

const clear = (
  position_fen: string,
  kind: DrillClearOutcome["kind"],
): DrillClearOutcome => ({
  position_fen,
  kind,
  is_new: true,
  elapsed_seconds: 86_400,
  progress: { best_run: 3, clear_count: 1, missed_last_time: false },
});

describe("recap", () => {
  it("counts what changed deeper, without the target or a first partial run", () => {
    expect(
      deeperChangesText({
        clears: [
          clear("target", "first"),
          clear("a", "first"),
          clear("b", "first"),
          clear("c", "recovery"),
          clear("d", "return"),
          clear("e", "repeat"),
        ],
        challenges: [
          { positionFen: "better", ply: 15, label: "", run: 2 },
          { positionFen: "same", ply: 17, label: "", run: 1 },
          { positionFen: "unknown", ply: 19, label: "", run: 1 },
        ],
        variations: {
          better: { best_run: 1, clear_count: 0, missed_last_time: false },
          same: { best_run: 1, clear_count: 0, missed_last_time: false },
        },
        targetFen: "target",
      }),
    ).toBe(
      "2 new variations cleared · 1 earlier miss recovered · 1 variation cleared again · 1 personal best improved",
    );
  });

  it("says nothing when nothing changed", () => {
    expect(
      deeperChangesText({
        clears: [clear("target", "first")],
        challenges: [],
        variations: null,
        targetFen: "target",
      }),
    ).toBeNull();
    expect(drillTallyText(0, 0)).toBeNull();
    expect(drillTallyText(3, 0)).toBe("This session: 3 cleared");
  });

  it("gives one day its own wording and stays quiet for an older server", () => {
    expect(drillClearAnnouncement(clear("t", "return"), null)?.reason).toBe(
      "Previous drill clear 1 day ago",
    );
    expect(drillClearAnnouncement(undefined, "6.Bg5")).toBeNull();
  });
});
