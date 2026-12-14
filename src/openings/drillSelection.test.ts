import { describe, expect, it } from "vitest";
import {
  MAX_DRILL_LINE_PLY,
  isCompleteDrillSelection,
  navigationDrillSelection,
  pendingNavigationOpeningKey,
  storedDrillSelection,
  storedPrefsOpeningKey,
  treeDrillSelection,
  validateDrillLine,
  type DrillSelection,
} from "./drillSelection";
import {
  A46_FEN,
  CYCLIC_LINE,
  NF3_D4_FEN,
  NF3_D4_LINE,
  acyclicLine,
  fenAfter,
} from "./__fixtures__/drillLines";

const PROMOTION_FEN = "r6k/1P6/8/8/8/8/8/K7 w - - 0 1";

function selection(overrides: Partial<DrillSelection> = {}): DrillSelection {
  return {
    opening: {
      opening_key: NF3_D4_FEN,
      opening_name: "Queen's Pawn Game: Symmetrical Variation",
      opening_family: "Queen's Pawn Game",
      eco: "D02",
      depth: 4,
    },
    line: [...NF3_D4_LINE],
    routeMode: "prefer_line",
    ...overrides,
  };
}

describe("validateDrillLine", () => {
  it("accepts a transposed route and returns the canonical 4-field target", () => {
    expect(validateDrillLine(NF3_D4_LINE, NF3_D4_FEN)).toEqual({ ok: true, targetFen: NF3_D4_FEN });
    expect(validateDrillLine(NF3_D4_LINE, `${NF3_D4_FEN} 0 3`)).toEqual({ ok: true, targetFen: NF3_D4_FEN });
    expect(validateDrillLine(NF3_D4_LINE)).toEqual({ ok: true, targetFen: NF3_D4_FEN });
  });

  it("canonicalizes non-canonical castling-rights ordering", () => {
    const shuffled = A46_FEN.replace("KQkq", "qkQK");
    expect(validateDrillLine(CYCLIC_LINE.slice(0, 3), shuffled)).toEqual({ ok: true, targetFen: A46_FEN });
  });

  it("accepts castling, en passant, and the longest allowed line", () => {
    const castles = ["e2e4", "e7e5", "g1f3", "g8f6", "f1c4", "f8c5", "e1g1", "e8g8"];
    expect(validateDrillLine(castles).ok).toBe(true);
    const queenside = ["d2d4", "d7d5", "b1c3", "b8c6", "c1f4", "c8f5", "d1d2", "d8d7", "e1c1", "e8c8"];
    expect(validateDrillLine(queenside).ok).toBe(true);
    const enPassant = ["e2e4", "a7a6", "e4e5", "d7d5", "e5d6"];
    expect(validateDrillLine(enPassant, fenAfter(enPassant)).ok).toBe(true);
    const longest = acyclicLine(MAX_DRILL_LINE_PLY);
    expect(validateDrillLine(longest, fenAfter(longest)).ok).toBe(true);
  });

  it("accepts every promotion piece", () => {
    const line = ["a2a4", "b7b5", "a4b5", "a7a6", "b5a6", "c8b7", "a6b7", "h7h6"];
    for (const piece of ["q", "r", "b", "n"]) {
      expect(validateDrillLine([...line, `b7a8${piece}`]).ok).toBe(true);
    }
  });

  it("rejects missing, empty, and overlong lines", () => {
    expect(validateDrillLine(null).ok).toBe(false);
    expect(validateDrillLine(undefined).ok).toBe(false);
    expect(validateDrillLine([]).ok).toBe(false);
    const overlong = acyclicLine(MAX_DRILL_LINE_PLY + 1);
    expect(validateDrillLine(overlong, fenAfter(overlong))).toEqual({
      ok: false, reason: "This route is too long to guide a drill.",
    });
  });

  it("rejects malformed, illegal, and promotion-mismatched moves", () => {
    for (const bad of [["e2e5"], ["e2e2"], ["E2E4"], ["e2e4q"], [null as unknown as string], ["e2"]]) {
      expect(validateDrillLine(bad).ok).toBe(false);
    }
    const toPromotion = ["a2a4", "b7b5", "a4b5", "a7a6", "b5a6", "c8b7", "a6b7", "h7h6"];
    expect(validateDrillLine([...toPromotion, "b7a8"]).ok).toBe(false);
    // A promotion position never reached from the start still has no route.
    expect(validateDrillLine(["b7b8"], PROMOTION_FEN).ok).toBe(false);
  });

  it("rejects a route that revisits a position", () => {
    expect(validateDrillLine(CYCLIC_LINE, A46_FEN)).toEqual({
      ok: false, reason: "This route revisits a position and cannot guide a drill.",
    });
    expect(validateDrillLine(["g1f3", "g8f6", "f3g1", "f6g8"]).ok).toBe(false);
  });

  it("rejects malformed, truncated, and mismatched targets", () => {
    for (const target of [null, "not a fen", NF3_D4_FEN.split(" ").slice(0, 3).join(" "), A46_FEN]) {
      expect(validateDrillLine(NF3_D4_LINE, target)).toEqual({
        ok: false, reason: "This route does not reach the selected opening.",
      });
    }
  });
});

describe("treeDrillSelection", () => {
  it("builds a preferred-route selection with a copied line and canonical key", () => {
    const line = [...NF3_D4_LINE];
    const result = treeDrillSelection({
      targetFen: NF3_D4_FEN.replace("KQkq", "qkQK"),
      line,
      displayName: "Queen's Pawn Game: Symmetrical Variation",
      eco: "D02",
    });
    expect(result).toEqual({
      opening: {
        opening_key: NF3_D4_FEN,
        opening_name: "Queen's Pawn Game: Symmetrical Variation",
        opening_family: "",
        eco: "D02",
        depth: 4,
      },
      line: NF3_D4_LINE,
      routeMode: "prefer_line",
    });
    expect(result?.line).not.toBe(line);
    expect(treeDrillSelection({ targetFen: NF3_D4_FEN, line })?.opening).toMatchObject({
      opening_name: "Custom line", eco: null,
    });
  });

  it("never falls back to an empty automatic selection", () => {
    const overlong = acyclicLine(MAX_DRILL_LINE_PLY + 1);
    for (const target of [
      { targetFen: NF3_D4_FEN },
      { targetFen: NF3_D4_FEN, line: [] },
      { targetFen: A46_FEN, line: CYCLIC_LINE },
      { targetFen: fenAfter(overlong), line: overlong },
      { targetFen: fenAfter(["e2e4"]), line: ["e2e4q"] },
      { targetFen: A46_FEN, line: NF3_D4_LINE },
    ]) {
      expect(treeDrillSelection(target)).toBeNull();
    }
  });
});

describe("navigation drill selections", () => {
  it("turns a valid tree navigation into a preferred-route selection", () => {
    const nav = { targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], playerColor: "black" };
    expect(navigationDrillSelection(nav)).toMatchObject({ line: NF3_D4_LINE, routeMode: "prefer_line" });
    expect(pendingNavigationOpeningKey(nav)).toBeNull();
  });

  it("routes legacy FEN-only targets through the registered-opening lookup", () => {
    for (const nav of [
      { targetFen: A46_FEN, playerColor: "white" },
      { targetFen: A46_FEN, line: [], playerColor: "white" },
    ]) {
      expect(navigationDrillSelection(nav)).toBeNull();
      expect(pendingNavigationOpeningKey(nav)).toBe(A46_FEN);
    }
  });

  it("rejects an invalid tree route without downgrading it to automatic guidance", () => {
    for (const nav of [
      { targetFen: A46_FEN, line: CYCLIC_LINE, playerColor: "white" },
      { targetFen: A46_FEN, line: NF3_D4_LINE, playerColor: "white" },
    ]) {
      expect(navigationDrillSelection(nav)).toBeNull();
      expect(pendingNavigationOpeningKey(nav)).toBeNull();
    }
  });

  it("validates complete selections", () => {
    const preferred = navigationDrillSelection({ selection: selection(), playerColor: "white" });
    expect(preferred).toEqual(selection());
    expect(pendingNavigationOpeningKey({ selection: selection(), playerColor: "white" })).toBeNull();
    expect(navigationDrillSelection({ selection: selection({ line: [] }), playerColor: "white" })).toBeNull();
    expect(navigationDrillSelection({ selection: selection({ line: [], routeMode: "auto" }), playerColor: "white" })).toBeNull();
    expect(navigationDrillSelection({ selection: selection({ line: CYCLIC_LINE }), playerColor: "white" })).toBeNull();
    const mismatched = selection({ opening: { ...selection().opening, opening_key: A46_FEN } });
    expect(navigationDrillSelection({ selection: mismatched, playerColor: "white" })).toBeNull();
  });

  it("validates an automatic selection's strict route like a preferred one", () => {
    const offBook = selection({ routeMode: "auto" });
    expect(navigationDrillSelection({ selection: offBook, playerColor: "white" })).toEqual(offBook);
    expect(navigationDrillSelection({ selection: selection({ line: CYCLIC_LINE, routeMode: "auto" }), playerColor: "white" })).toBeNull();
    const mismatched = selection({ opening: { ...selection().opening, opening_key: A46_FEN }, routeMode: "auto" });
    expect(navigationDrillSelection({ selection: mismatched, playerColor: "white" })).toBeNull();
  });

  it("resolves a route-free automatic selection only through the roots lookup", () => {
    for (const openingKey of [A46_FEN, `${A46_FEN} 2 2`, fenAfter(["h2h3"])]) {
      const auto = selection({ opening: { ...selection().opening, opening_key: openingKey }, line: null, routeMode: "auto" });
      expect(navigationDrillSelection({ selection: auto, playerColor: "white" })).toBeNull();
      expect(pendingNavigationOpeningKey({ selection: auto, playerColor: "white" })).toBe(openingKey);
    }
  });

  it("rejects a payload that mixes navigation variants", () => {
    const ambiguous = [
      { targetFen: A46_FEN, line: [...CYCLIC_LINE], openingKey: A46_FEN, playerColor: "white" },
      { targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], openingKey: A46_FEN, playerColor: "white" },
      { selection: selection(), openingKey: A46_FEN, playerColor: "white" },
      { selection: selection(), targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], playerColor: "white" },
    ];
    for (const nav of ambiguous) {
      const typed = nav as unknown as Parameters<typeof navigationDrillSelection>[0];
      expect(navigationDrillSelection(typed)).toBeNull();
      expect(pendingNavigationOpeningKey(typed)).toBeNull();
    }
  });

  it("treats malformed navigation state as no selection instead of throwing", () => {
    const { line: _omitted, ...withoutLine } = selection({ routeMode: "auto" });
    const malformed: unknown[] = [
      "drill",
      { selection: withoutLine, playerColor: "white" },
      { selection: { ...selection(), opening: null }, playerColor: "white" },
      { selection: selection({ line: [42] as unknown as string[] }), playerColor: "white" },
      { selection: { ...selection(), opening: { ...selection().opening, depth: "4" } }, playerColor: "white" },
      { targetFen: A46_FEN, line: "g1f3", playerColor: "white" },
      { targetFen: 42, playerColor: "white" },
      { openingKey: 42, playerColor: "white" },
    ];
    for (const nav of malformed) {
      const typed = nav as Parameters<typeof navigationDrillSelection>[0];
      expect(navigationDrillSelection(typed)).toBeNull();
      expect(pendingNavigationOpeningKey(typed)).toBeNull();
    }
    expect(navigationDrillSelection({ targetFen: NF3_D4_FEN, line: [...NF3_D4_LINE], displayName: 7 as unknown as string, eco: 3 as unknown as string, playerColor: "white" }))
      .toMatchObject({ opening: { opening_name: "Custom line", eco: null } });
  });

  it("reads only a non-empty string opening key from stored prefs", () => {
    expect(storedPrefsOpeningKey({ openingKey: A46_FEN })).toBe(A46_FEN);
    for (const prefs of [{ openingKey: 42 }, { openingKey: "" }, {}, null, "prefs", 3]) {
      expect(storedPrefsOpeningKey(prefs)).toBeNull();
    }
  });

  it("resolves explicit opening keys only through the roots lookup", () => {
    expect(navigationDrillSelection({ openingKey: A46_FEN, playerColor: "white" })).toBeNull();
    expect(pendingNavigationOpeningKey({ openingKey: A46_FEN, playerColor: "white" })).toBe(A46_FEN);
    expect(navigationDrillSelection(undefined)).toBeNull();
    expect(pendingNavigationOpeningKey(undefined)).toBeNull();
  });
});

describe("isCompleteDrillSelection", () => {
  it("never accepts an empty line", () => {
    expect(isCompleteDrillSelection(selection())).toBe(true);
    expect(isCompleteDrillSelection(selection({ line: null, routeMode: "auto" }))).toBe(true);
    expect(isCompleteDrillSelection(selection({ line: [], routeMode: "auto" }))).toBe(false);
    expect(isCompleteDrillSelection(selection({ line: [] }))).toBe(false);
    expect(isCompleteDrillSelection(selection({ line: null }))).toBe(false);
    expect(isCompleteDrillSelection(null)).toBe(false);
  });

  it("reads the stored session selection only when metadata is complete", () => {
    const store = {
      drillOpeningKey: NF3_D4_FEN,
      drillOpeningName: "Queen's Pawn Game: Symmetrical Variation",
      drillOpeningMetadata: { opening_family: "Queen's Pawn Game", eco: "D02", depth: 4 },
      drillLine: [...NF3_D4_LINE],
      drillRouteMode: "prefer_line" as const,
    };
    expect(storedDrillSelection(store)).toEqual(selection());
    expect(storedDrillSelection({ ...store, drillOpeningMetadata: null })).toBeNull();
    expect(storedDrillSelection({ ...store, drillOpeningName: null })).toBeNull();
  });
});
