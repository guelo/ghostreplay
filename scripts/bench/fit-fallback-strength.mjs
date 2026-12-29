#!/usr/bin/env node
// Which fallback temperature matches each bot level, from games played by
// calibrate-fallback-strength.mjs. Method and results:
// docs/analysis/fallback-strength-2026-12-28.md.
//
//   node scripts/bench/fit-fallback-strength.mjs --games fit.jsonl \
//     --ladder 600:0,800:158,... [--max-temperature 150]
//
// --ladder is each bot level's measured strength in Elo above the lowest one. It has to come
// from bots with the same settings as the ones in the games.
//
// The fallback's strength is modelled as a quadratic in its temperature, fitted to the scores
// by logistic regression. Intervals resample openings, with a fixed seed.

import { readFileSync } from 'node:fs'
import { parseArgs } from 'node:util'

const { values: args } = parseArgs({
  options: {
    games: { type: 'string' },
    ladder: { type: 'string' },
    'max-temperature': { type: 'string', default: '150' },
  },
})
for (const name of ['games', 'ladder']) {
  if (!args[name]) throw new Error(`--${name} is required`)
}

const ladder = new Map(args.ladder.split(',').map((item) => item.split(':').map(Number)))
const games = readFileSync(args.games, 'utf8')
  .split('\n')
  .filter(Boolean)
  .map((line) => JSON.parse(line))
  .filter(({ temperature }) => temperature <= Number(args['max-temperature']))

// One strength per level and one fallback curve only make sense for one set of settings.
const settings = new Map()
for (const { level, bot, fallback } of games) {
  if (!ladder.has(level)) throw new Error(`--ladder has no strength for ${level}`)
  for (const [name, value] of [[`the ${level} bot`, bot], ['the fallback', fallback]]) {
    if (!value) throw new Error(`a game does not say how ${name} was set`)
    if ((settings.get(name) ?? value) !== value) {
      throw new Error(`${name} has two settings: ${settings.get(name)} and ${value}`)
    }
    settings.set(name, value)
  }
}

const ELO_SCALE = Math.LN10 / 400
/** Terms of the quadratic. Temperature is in units of 100 centipawns. */
const terms = (temperature) => [1, temperature / 100, (temperature / 100) ** 2]
const strengthAt = (weights, temperature) =>
  terms(temperature).reduce((sum, term, i) => sum + term * weights[i], 0)

/** Solve a small linear system by Gauss-Jordan elimination with pivoting. */
const solve = (matrix, vector) => {
  const rows = matrix.map((row, i) => [...row, vector[i]])
  for (let col = 0; col < rows.length; col += 1) {
    let pivot = col
    for (let r = col; r < rows.length; r += 1) {
      if (Math.abs(rows[r][col]) > Math.abs(rows[pivot][col])) pivot = r
    }
    ;[rows[col], rows[pivot]] = [rows[pivot], rows[col]]
    for (let r = 0; r < rows.length; r += 1) {
      if (r === col) continue
      const factor = rows[r][col] / rows[col][col]
      rows[r] = rows[r].map((value, c) => value - factor * rows[col][c])
    }
  }
  return rows.map((row, i) => row.at(-1) / row[i])
}

/** Newton steps, capped at 300 Elo. The slight pull to START keeps every resample solvable. */
const START = [900, -900, 0]
const PULL = 1e-7
const fit = (sample) => {
  let weights = START
  for (let step = 0; step < 60; step += 1) {
    const gradient = weights.map((weight, i) => -PULL * (weight - START[i]))
    const hessian = START.map((_, i) => START.map((__, j) => (i === j ? PULL : 0)))
    for (const { temperature, level, score } of sample) {
      const x = terms(temperature)
      const gap = strengthAt(weights, temperature) - ladder.get(level)
      const expected = 1 / (1 + Math.exp(-ELO_SCALE * gap))
      for (let i = 0; i < x.length; i += 1) {
        gradient[i] += ELO_SCALE * (score - expected) * x[i]
        for (let j = 0; j < x.length; j += 1) {
          hessian[i][j] += ELO_SCALE ** 2 * expected * (1 - expected) * x[i] * x[j]
        }
      }
    }
    const move = solve(hessian, gradient)
    const scale = Math.min(1, 300 / Math.max(...move.map(Math.abs)))
    weights = weights.map((weight, i) => weight + scale * move[i])
  }
  return weights
}

/** The lowest temperature at which the fallback is no stronger than `strength`. */
const temperatureFor = (weights, strength) => {
  for (let temperature = 0; temperature <= 200; temperature += 0.25) {
    if (strengthAt(weights, temperature) <= strength) return temperature
  }
  return Infinity
}

let state = 1
const random = () => {
  // mulberry32
  state = (state + 0x6d2b79f5) | 0
  let t = Math.imul(state ^ (state >>> 15), 1 | state)
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
  return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32
}
const openings = Object.values(Object.groupBy(games, ({ index }) => index))
const resamples = Array.from({ length: 2000 }, () =>
  fit(openings.flatMap(() => openings[Math.floor(random() * openings.length)])),
)
const best = fit(games)
const withInterval = (statistic) => {
  const sorted = resamples.map(statistic).sort((a, b) => a - b)
  const at = (share) => sorted[Math.round(share * (sorted.length - 1))]
  return { fit: statistic(best), low: at(0.025), high: at(0.975) }
}

console.log(`${games.length} games, ${openings.length} openings`)
console.log('Fallback strength by temperature, in Elo on the ladder')
console.table(
  Object.fromEntries(
    [...new Set(games.map(({ temperature }) => temperature))]
      .sort((a, b) => a - b)
      .map((t) => [t, withInterval((weights) => Math.round(strengthAt(weights, t)))]),
  ),
)
console.log('Temperature that matches each bot level')
console.table(
  Object.fromEntries(
    [...ladder].map(([level, strength]) => [
      level,
      withInterval((weights) => temperatureFor(weights, strength)),
    ]),
  ),
)
