import { describe, expect, it } from "vitest";
import type { EngineInfo } from "../../../workers/stockfishMessages";
import { MAIA_ELO_BINS } from "../config";
import { fallbackTemperature, pickFallbackMove } from "./fallbackStrength";

const line = (move: string, cp: number): EngineInfo => ({
  pv: [move],
  score: { type: "cp", value: cp },
});

/** The share of `move` among picks drawn evenly across the random range. */
const shareOf = (move: string, lines: EngineInfo[], engineElo: number): number => {
  const draws = 1000;
  let hits = 0;
  for (let i = 0; i < draws; i += 1) {
    if (pickFallbackMove(lines, engineElo, () => (i + 0.5) / draws) === move) hits += 1;
  }
  return hits / draws;
};

describe("fallback strength", () => {
  it("weakens every lower bot level, including those under Stockfish's 1320 floor", () => {
    const temperatures = MAIA_ELO_BINS.map(fallbackTemperature);
    for (let i = 1; i < temperatures.length; i += 1) {
      expect(temperatures[i]).toBeLessThan(temperatures[i - 1]);
    }
    expect(temperatures.at(-1)).toBeGreaterThan(0);
  });

  it("clamps an Elo outside the bot ladder", () => {
    expect(fallbackTemperature(100)).toBe(fallbackTemperature(600));
    expect(fallbackTemperature(3000)).toBe(fallbackTemperature(2600));
  });

  it("plays the best move less often at a lower Elo", () => {
    const lines = [line("e2e4", 40), line("d2d4", 0), line("a2a3", -60), line("g2g4", -160)];
    const shares = [600, 1400, 2600].map((elo) => shareOf("e2e4", lines, elo));
    expect(shares[0]).toBeLessThan(shares[1]);
    expect(shares[1]).toBeLessThan(shares[2]);
    expect(shareOf("g2g4", lines, 600)).toBeGreaterThan(0);
  });

  it("never throws away a mate it has seen, or walks into one, at any level", () => {
    const mates: EngineInfo[] = [
      { pv: ["d1h5"], score: { type: "mate", value: 1 } },
      line("d1d2", 900),
      { pv: ["g2g4"], score: { type: "mate", value: -1 } },
    ];
    expect(shareOf("d1h5", mates, 600)).toBe(1);
    expect(shareOf("g2g4", mates.slice(1), 600)).toBe(0);
  });

  it("skips lines without a move or score and reports when none are usable", () => {
    const sparse: EngineInfo[] = [];
    sparse[1] = line("d2d4", 10);
    sparse[2] = { pv: ["e2e4"] };
    expect(shareOf("d2d4", sparse, 600)).toBe(1);
    expect(pickFallbackMove([], 600)).toBeNull();
  });
});
