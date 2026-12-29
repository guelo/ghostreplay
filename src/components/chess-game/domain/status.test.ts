import { describe, expect, it } from "vitest";
import {
  REASON_LABELS,
  deriveDrillCorrectionAnnouncement,
  deriveDrillCorrectionLines,
  deriveDrillStopAnnouncement,
  deriveDrillStopBanner,
  deriveEndGameAnnouncement,
  drillMissLines,
  drillStopEngineMessage,
  type DrillMiss,
  type DrillStopCorrection,
  type DrillTerminalReason,
  type GameEndReason,
  type GameResult,
} from "./status";

describe("deriveEndGameAnnouncement", () => {
  it("maps a checkmate win to Victory with the tagged reason", () => {
    const result: GameResult = {
      type: "checkmate_win",
      message: "Checkmate! You won!",
      reason: "checkmate",
    };
    expect(deriveEndGameAnnouncement(result)).toEqual({
      outcome: "win",
      headline: "Victory",
      reason: "Checkmate",
    });
  });

  it("maps a checkmate loss to Defeat", () => {
    const result: GameResult = {
      type: "checkmate_loss",
      message: "Checkmate! You lost.",
      reason: "checkmate",
    };
    expect(deriveEndGameAnnouncement(result)).toMatchObject({
      outcome: "loss",
      headline: "Defeat",
      reason: "Checkmate",
    });
  });

  it("maps a resignation to Defeat", () => {
    const result: GameResult = {
      type: "resign",
      message: "You resigned.",
      reason: "resignation",
    };
    expect(deriveEndGameAnnouncement(result)).toMatchObject({
      outcome: "loss",
      headline: "Defeat",
      reason: "Resignation",
    });
  });

  it.each([
    ["stalemate", "Stalemate"],
    ["threefold", "Threefold repetition"],
    ["insufficient", "Insufficient material"],
    ["fifty_move", "Fifty-move rule"],
    ["draw", "Draw"],
  ] as const)("maps a %s draw to Draw with its label", (reason, label) => {
    const result: GameResult = { type: "draw", message: "x", reason };
    expect(deriveEndGameAnnouncement(result)).toEqual({
      outcome: "draw",
      headline: "Draw",
      reason: label,
    });
  });

  it("falls back to a type-derived reason when `reason` is omitted", () => {
    // Older/synthetic GameResults have no reason; the default keeps the subtitle
    // sensible rather than blank.
    expect(
      deriveEndGameAnnouncement({ type: "checkmate_win", message: "x" }).reason,
    ).toBe("Checkmate");
    expect(
      deriveEndGameAnnouncement({ type: "checkmate_loss", message: "x" }).reason,
    ).toBe("Checkmate");
    expect(
      deriveEndGameAnnouncement({ type: "resign", message: "x" }).reason,
    ).toBe("Resignation");
    expect(
      deriveEndGameAnnouncement({ type: "draw", message: "x" }).reason,
    ).toBe("Draw");
  });
});

describe("REASON_LABELS", () => {
  it("has a non-empty label for every GameEndReason", () => {
    const reasons: GameEndReason[] = [
      "checkmate",
      "stalemate",
      "threefold",
      "insufficient",
      "fifty_move",
      "draw",
      "resignation",
    ];
    for (const reason of reasons) {
      expect(REASON_LABELS[reason]).toBeTruthy();
    }
    // Completeness the other direction: no stray keys beyond the union.
    expect(Object.keys(REASON_LABELS).sort()).toEqual([...reasons].sort());
  });
});

describe("deriveDrillStopAnnouncement", () => {
  it("announces an accuracy stop with the drill-stop tone", () => {
    expect(deriveDrillStopAnnouncement("accuracy")).toEqual({
      outcome: "drill-stop",
      headline: "Bad move",
      reason: "Too inaccurate",
    });
  });

  it("announces an off-route stop", () => {
    expect(deriveDrillStopAnnouncement("off_route")).toEqual({
      outcome: "drill-stop",
      headline: "Off route",
      reason: "Left the route",
    });
  });

  it("announces nothing for a natural end (the real game-end fanfare covers it)", () => {
    expect(deriveDrillStopAnnouncement("natural_end")).toBeNull();
  });

  it("announces nothing for an untagged stop", () => {
    expect(deriveDrillStopAnnouncement(null)).toBeNull();
  });
});

describe("deriveDrillStopBanner", () => {
  it("returns the fail variant with a detail line for an accuracy stop", () => {
    expect(deriveDrillStopBanner("accuracy")).toEqual({
      variant: "fail",
      headline: "Bad move",
      detail: "That move exceeded this drill's centipawn limit",
    });
  });

  it("returns the fail variant with a detail line for an off-route stop", () => {
    expect(deriveDrillStopBanner("off_route")).toEqual({
      variant: "fail",
      headline: "Off route",
      detail: "That's not how you get to the opening",
    });
  });

  it("shows a drill the player finished after a clear as the clear, not as a stop", () => {
    expect(deriveDrillStopBanner(null, true)).toEqual({
      variant: "cleared",
      headline: "Line cleared",
      detail: null,
    });
  });

  it.each<DrillTerminalReason>(["natural_end", null])(
    "returns the neutral variant with no detail for %s",
    (reason) => {
      expect(deriveDrillStopBanner(reason)).toEqual({
        variant: "neutral",
        headline: "Drill stopped.",
        detail: null,
      });
    },
  );
});

describe("drill stop correction", () => {
  const correction = (
    overrides: Partial<DrillStopCorrection> = {},
  ): DrillStopCorrection => ({
    id: 1,
    reason: "accuracy",
    playedSan: "a3",
    suggestionSans: ["Nf3"],
    ...overrides,
  });

  it.each([
    ["Better move", "Nf3", correction()],
    ["Route move", "e4", correction({ reason: "off_route", suggestionSans: ["e4"] })],
    [
      "Route moves",
      "e4, d4",
      correction({ reason: "off_route", suggestionSans: ["e4", "d4"] }),
    ],
  ])("labels the suggestion %s %s", (label, moves, value) => {
    expect(deriveDrillCorrectionLines(value)).toEqual({
      played: { label: "You played", moves: "a3" },
      suggestion: { label, moves },
    });
  });

  it("has no suggestion line when no move is known", () => {
    expect(
      deriveDrillCorrectionLines(correction({ suggestionSans: [] })).suggestion,
    ).toBeNull();
  });

  it("announces the stop and the moves in one sentence run", () => {
    expect(deriveDrillCorrectionAnnouncement(correction())).toBe(
      "Bad move. You played a3. Better move Nf3.",
    );
    expect(
      deriveDrillCorrectionAnnouncement(
        correction({ reason: "off_route", suggestionSans: [] }),
      ),
    ).toBe("Off route. You played a3.");
  });
});

describe("drillMissLines", () => {
  const text = (overrides: Partial<DrillMiss> = {}) => {
    const lines = drillMissLines({
      playedSan: "a3",
      bestSan: "e4",
      limitCp: 50,
      evals: { playedCp: -32, bestCp: 35 },
      ...overrides,
    });
    if (!lines) return null;
    return [
      ...[lines.played, lines.best].map(
        ({ label, moves, evalText }) =>
          `${label} ${moves}${evalText === null ? "" : ` (${evalText})`}`,
      ),
      lines.limit,
    ];
  };

  it.each<[string, Partial<DrillMiss>, string[]]>([
    [
      "a limit above 0",
      {},
      ["You: a3 (−0.32)", "Best: e4 (+0.35)", "Loss: 67 cp · limit 50 cp"],
    ],
    [
      "Black, where the worse move has the higher eval",
      { evals: { playedCp: 90, bestCp: 20 } },
      ["You: a3 (+0.90)", "Best: e4 (+0.20)", "Loss: 70 cp · limit 50 cp"],
    ],
    [
      "limit 0",
      { limitCp: 0 },
      ["You: a3 (−0.32)", "Best: e4 (+0.35)", "Loss: 67 cp · best only"],
    ],
    [
      "equal evals at limit 0",
      { limitCp: 0, evals: { playedCp: 0, bestCp: 0 } },
      ["You: a3 (0.00)", "Best: e4 (0.00)", "Loss: 0 cp · best only"],
    ],
    [
      "evals still running",
      { limitCp: 0, evals: "pending" },
      ["You: a3 (…)", "Best: e4 (…)", "Loss: … · best only"],
    ],
    [
      "no evals at limit 0",
      { limitCp: 0, evals: null },
      ["You: a3", "Best: e4", "Limit: best only"],
    ],
    [
      "no evals at a limit above 0",
      { evals: null },
      ["You: a3", "Best: e4", "Limit: 50 cp"],
    ],
    [
      "a loss over the 1000 cp cap",
      { evals: { playedCp: -1032, bestCp: 35 } },
      ["You: a3 (−10.32)", "Best: e4 (+0.35)", "Loss: 1067 cp · limit 50 cp"],
    ],
    [
      "a move that allows mate",
      { evals: { playedCp: -9970, bestCp: 35 } },
      ["You: a3 (−M3)", "Best: e4 (+0.35)", "Limit: 50 cp"],
    ],
    [
      "a mate in one missed by White",
      { evals: { playedCp: 120, bestCp: 10000 } },
      ["You: a3 (+1.20)", "Best: e4 (#)", "Limit: 50 cp"],
    ],
    [
      "a mate in one missed by Black",
      { limitCp: 0, evals: { playedCp: -120, bestCp: -10000 } },
      ["You: a3 (−1.20)", "Best: e4 (#)", "Limit: best only"],
    ],
  ])("covers %s", (_name, overrides, expected) => {
    expect(text(overrides)).toEqual(expected);
  });

  it("has nothing to show when a move is unknown", () => {
    expect(text({ bestSan: null })).toBeNull();
    expect(text({ playedSan: null })).toBeNull();
  });
});

describe("drill stop copy", () => {
  // A stop on a final position has the fanfare and the panel banner on screen at
  // the same time, so a shared string would make every getByText for it
  // ambiguous.
  it.each<DrillTerminalReason>(["accuracy", "off_route"])(
    "never renders the same string on the card and in the panel for %s",
    (reason) => {
      const announcement = deriveDrillStopAnnouncement(reason);
      const banner = deriveDrillStopBanner(reason);
      expect(announcement).not.toBeNull();
      expect(announcement!.reason).not.toBe(banner.detail);
    },
  );

  it("sources the engine message from the banner detail", () => {
    expect(drillStopEngineMessage("accuracy")).toBe(
      deriveDrillStopBanner("accuracy").detail,
    );
    expect(drillStopEngineMessage("off_route")).toBe(
      deriveDrillStopBanner("off_route").detail,
    );
  });

  it("falls back to the neutral headline when the stop has no reason", () => {
    expect(drillStopEngineMessage("natural_end")).toBe(
      deriveDrillStopBanner("natural_end").headline,
    );
    expect(drillStopEngineMessage(null)).toBe(
      deriveDrillStopBanner(null).headline,
    );
  });
});
