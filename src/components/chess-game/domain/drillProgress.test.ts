import { describe, expect, it } from "vitest";
import {
  acceptedPlyAfterTakeback,
  drillClearLabel,
  drillClearReply,
  drillRun,
  remainingGuide,
} from "./drillProgress";

describe("drillRun", () => {
  it.each([
    // The opponent moves first at the target: the player's turns are 7, 9, 11.
    [5 + 1, 5 + 1, "white", 0],
    [6, 7, "white", 1],
    [6, 11, "white", 3],
    // The player moves first at the target.
    [5, 6, "black", 1],
    [5, 10, "black", 3],
    // The player's own move reached it.
    [5, 5, "white", 0],
    [5, 7, "white", 1],
    [5, 11, "white", 3],
    [null, 11, "white", 0],
    [5, null, "white", 0],
  ] as const)("root %s, accepted %s as %s is %s", (root, accepted, color, run) => {
    expect(drillRun(root, accepted, color)).toBe(run);
  });
});

describe("acceptedPlyAfterTakeback", () => {
  it.each([
    [5, 11, 10, "white", 9],
    [5, 11, 6, "white", null],
    [5, 11, 4, "white", null],
    [5, 10, 9, "black", 8],
    // The move taken back had not been graded.
    [5, 9, 10, "white", 9],
    [5, null, 10, "white", null],
  ] as const)(
    "root %s, accepted %s, cut to %s as %s is %s",
    (root, accepted, length, color, expected) => {
      expect(acceptedPlyAfterTakeback(root, accepted, length, color)).toBe(expected);
    },
  );
});

describe("drillClearReply", () => {
  const history = ["a", "b", "c", "d", "e", "f"].map((uci) => ({
    uci,
    san: uci,
    fen: `after-${uci}`,
  }));

  it("names the opponent move five plies before the clear", () => {
    expect(drillClearReply(history, 6, "start")).toEqual({ parent_fen: "start", uci: "a" });
    expect(drillClearReply(history, 7, "start")).toEqual({
      parent_fen: "after-a",
      uci: "b",
    });
    expect(drillClearReply(history, 5, "start")).toBeUndefined();
  });

  it("numbers that move for display", () => {
    expect(drillClearLabel(history, 6)).toBe("1.a");
    expect(drillClearLabel(history, 7)).toBe("1...b");
    expect(drillClearLabel(history, 8)).toBe("2.c");
    expect(drillClearLabel(history, 5)).toBeNull();
  });
});

describe("remainingGuide", () => {
  const history = (...sans: string[]) =>
    sans.map((san, index) => ({ san, uci: "", fen: `after-${index + 1}-${san}` }));
  const guides = {
    start: ["e4", "c5", "Nf3", "d6"],
    "after-3-Nc3": ["d6", "Nf3", "Nf6"],
  };

  it.each([
    [[], "1.e4 c5 2.Nf3 d6"],
    [["e4"], "1...c5 2.Nf3 d6"],
    [["e4", "c5"], "2.Nf3 d6"],
    // The server gave a new route after this move.
    [["e4", "c5", "Nc3"], "2...d6 3.Nf3 Nf6"],
    // Off the known route, and nothing newer has arrived.
    [["e4", "c5", "d4"], null],
    // At the target.
    [["e4", "c5", "Nf3", "d6"], null],
  ])("after %s", (played, expected) => {
    expect(remainingGuide(guides, history(...played), "start")).toBe(expected);
  });
});
