import type { EngineInfo, EngineScore } from "../../../workers/stockfishMessages";

/**
 * Strength limits for the browser Stockfish that replaces the opponent when
 * `/api/game/next-opponent-move` fails.
 *
 * Stockfish's own UCI_Elo starts at 1320, above the lowest bot levels. Instead,
 * every legal move is scored by one shallow search and the move is drawn with
 * probability proportional to exp(centipawns / temperature). A higher
 * temperature spreads the draw over worse moves. No strength option is set on
 * the engine, so there is nothing a later search could inherit.
 */

/** Depth, not time, limits the search, so strength does not depend on the device.
 *  Stockfish caps multipv at the number of legal moves, which is at most 218. */
export const FALLBACK_SEARCH = {
  depth: 6,
  multipv: 256,
  streamInfo: false,
} as const;

/**
 * [engineElo, temperature in centipawns], linear in between.
 *
 * Calibrated in full games to score about 50% against the Maia3 bot it stands in
 * for, not to an outside rating scale: docs/analysis/fallback-strength-2026-12-28.md.
 * Changing FALLBACK_SEARCH, the Stockfish build or the Maia3 temperature curve
 * calls for a new run of scripts/bench/calibrate-fallback-strength.mjs.
 */
const TEMPERATURE_ANCHORS = [
  [600, 90],
  [1000, 70],
  [1400, 64],
  [2000, 42],
  [2600, 22],
] as const;

export const fallbackTemperature = (engineElo: number): number => {
  const [first] = TEMPERATURE_ANCHORS;
  if (engineElo <= first[0]) return first[1];
  let [lowElo, low]: readonly [number, number] = first;
  for (const [elo, temperature] of TEMPERATURE_ANCHORS) {
    if (engineElo <= elo) {
      return low + ((temperature - low) * (engineElo - lowElo)) / (elo - lowElo);
    }
    [lowElo, low] = [elo, temperature];
  }
  return low;
};

/** Mates outrank every centipawn score, nearer ones first. */
const MATE_VALUE = 10_000;
const MATE_PLY_VALUE = 50;

const scoreValue = ({ type, value }: EngineScore): number =>
  type === "cp"
    ? value
    : Math.sign(value) * (MATE_VALUE - MATE_PLY_VALUE * Math.abs(value));

/** Draw one move from a completed search's lines. Null when no line is usable. */
export const pickMoveAtTemperature = (
  lines: readonly EngineInfo[],
  temperature: number,
  random: () => number = Math.random,
): string | null => {
  const candidates = lines
    .flatMap(({ pv, score }) =>
      pv?.[0] && score ? [{ move: pv[0], value: scoreValue(score) }] : [],
    )
    .sort((a, b) => b.value - a.value);
  if (candidates.length === 0) return null;

  const best = candidates[0].value;
  const weights = candidates.map(({ value }) =>
    Math.exp((value - best) / temperature),
  );
  let remaining = random() * weights.reduce((sum, weight) => sum + weight, 0);
  const drawn = weights.findIndex((weight) => (remaining -= weight) < 0);
  // Rounding can leave a sliver past the last weight; the best move takes it.
  return candidates[Math.max(drawn, 0)].move;
};

export const pickFallbackMove = (
  lines: readonly EngineInfo[],
  engineElo: number,
  random?: () => number,
): string | null =>
  pickMoveAtTemperature(lines, fallbackTemperature(engineElo), random);
