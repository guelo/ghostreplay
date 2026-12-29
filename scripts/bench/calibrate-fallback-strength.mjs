#!/usr/bin/env node
// Full games between the browser fallback (the shipped Stockfish build and the app's own
// move sampler) and Maia3 bots. Method and results:
// docs/analysis/fallback-strength-2026-12-28.md.
//
//   node scripts/bench/calibrate-fallback-strength.mjs --out games.jsonl \
//     --python <venv with maia3>/bin/python --weights <dir>/maia3-23m.pt \
//     --pool backend/.maia3_probe/ladder-2026-12-27/pool.json \
//     --matches level:600,level:1400,45:2200 [--skip 0] [--openings 16] [--workers 4]
//
// A match is <fallback>:<Maia level>. The fallback is a temperature in centipawns, or
// "level" for the temperature the app uses at that level. Each opening is played with both
// colors. The bots are played as backend/app/maia3_client.py would play them now, MAIA3_*
// variables included, so MAIA3_TEMPERATURE_CURVE=... tries a curve before it is adopted.
//
// One line per finished game goes to --out, with both engines' settings. A rerun skips the
// games in it that were played with the same settings.

import { execFileSync, spawn } from 'node:child_process'
import { appendFileSync, existsSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import readline from 'node:readline'
import { parseArgs } from 'node:util'
import { Chess } from 'chess.js'
import { runnerImport } from 'vite'

const { values: args } = parseArgs({
  options: {
    out: { type: 'string' },
    python: { type: 'string' },
    weights: { type: 'string' },
    pool: { type: 'string' },
    matches: { type: 'string' },
    skip: { type: 'string', default: '0' },
    openings: { type: 'string', default: '16' },
    workers: { type: 'string', default: '4' },
  },
})
for (const name of ['out', 'python', 'weights', 'pool', 'matches']) {
  if (!args[name]) throw new Error(`--${name} is required`)
}

const load = async (path) =>
  (await runnerImport(resolve(path), { logLevel: 'error' })).module
const { FALLBACK_SEARCH, fallbackTemperature, pickMoveAtTemperature } = await load(
  'src/components/chess-game/domain/fallbackStrength.ts',
)
const { parseUciInfoLine } = await load('src/workers/parseInfo.ts')

const matches = args.matches.split(',').map((match) => {
  const [fallback, level] = match.split(':')
  return {
    level: Number(level),
    temperature: fallback === 'level' ? fallbackTemperature(Number(level)) : Number(fallback),
  }
})

const ASK_BACKEND = `
import json, sys
from pathlib import Path
from app.maia3_client import HISTORY_PLIES, engine_command, maia3_settings
weights, seed, workers, *levels = sys.argv[1:]
settings = maia3_settings()
temperatures = {level: settings.temperature_for(int(level)) for level in levels}
print(json.dumps({
    "historyPlies": HISTORY_PLIES,
    "temperatures": temperatures,
    "bots": {
        level: f"{settings.model} T={t} top_p={settings.top_p} history={HISTORY_PLIES}"
        for level, t in temperatures.items()
    },
    "commands": [
        engine_command(settings, Path(weights), int(seed) + lane)
        for lane in range(int(workers))
    ],
}))
`
const maia = JSON.parse(
  execFileSync(
    resolve(args.python),
    [
      '-c', ASK_BACKEND, resolve(args.weights), String(Date.now() % 1e8), args.workers,
      ...matches.map(({ level }) => String(level)),
    ],
    { cwd: 'backend', encoding: 'utf8' },
  ),
)
const { version } = JSON.parse(readFileSync('node_modules/stockfish/package.json', 'utf8'))
const fallback = `stockfish@${version} depth=${FALLBACK_SEARCH.depth}`

class Uci {
  constructor([command, ...commandArgs], env = process.env) {
    this.child = spawn(command, commandArgs, { stdio: ['pipe', 'pipe', 'inherit'], env })
    this.child.on('exit', (code) => {
      if (!this.quitting) throw new Error(`${command} exited with ${code}`)
    })
    readline
      .createInterface({ input: this.child.stdout })
      .on('line', (line) => this.onLine?.(line))
  }

  /** Send commands and resolve with the first line that starts with `reply`. */
  ask(commands, reply, onLine) {
    return new Promise((done) => {
      this.onLine = (line) => {
        onLine?.(line)
        if (line.startsWith(reply)) done(line)
      }
      for (const command of commands) this.child.stdin.write(`${command}\n`)
    })
  }

  async boot() {
    await this.ask(['uci'], 'uciok')
    await this.ask(['isready'], 'readyok')
    return this
  }

  quit() {
    this.quitting = true
    this.child.stdin.write('quit\n')
  }
}

// The commands stockfishWorker.ts issues for a depth search.
const fallbackMove = async (engine, fen, temperature) => {
  const lines = []
  await engine.ask(
    [
      'ucinewgame',
      `setoption name MultiPV value ${FALLBACK_SEARCH.multipv}`,
      `position fen ${fen}`,
      `go depth ${FALLBACK_SEARCH.depth}`,
    ],
    'bestmove',
    (line) => {
      const info = parseUciInfoLine(line)
      if (info?.pv?.length) lines[(info.multipv ?? 1) - 1] = info
    },
  )
  return pickMoveAtTemperature(lines, temperature)
}

const maiaMove = async (engine, fens, moves, elo) => {
  const recent = moves.slice(-maia.historyPlies)
  const reply = await engine.ask(
    [
      `setoption name Elo value ${elo}`,
      `setoption name Temperature value ${maia.temperatures[elo]}`,
      `position fen ${fens.at(-1 - recent.length)}${recent.length ? ` moves ${recent.join(' ')}` : ''}`,
      'go nodes 1',
    ],
    'bestmove',
  )
  return reply.split(' ')[1]
}

const playGame = async (stockfish, bot, { opening, temperature, level, white }) => {
  const chess = new Chess()
  const fens = [chess.fen()]
  const moves = []
  const push = (uci) => {
    chess.move({ from: uci.slice(0, 2), to: uci.slice(2, 4), promotion: uci[4] })
    fens.push(chess.fen())
    moves.push(uci)
  }
  opening.forEach(push)
  while (!chess.isGameOver()) {
    const fallbackToMove = (chess.turn() === 'w') === white
    push(
      fallbackToMove
        ? await fallbackMove(stockfish, chess.fen(), temperature)
        : await maiaMove(bot, fens, moves, level),
    )
  }
  if (!chess.isCheckmate()) return { score: 0.5, moves }
  return { score: (chess.turn() === 'b') === white ? 1 : 0, moves }
}

const readGames = () =>
  existsSync(args.out)
    ? readFileSync(args.out, 'utf8').split('\n').filter(Boolean).map((line) => JSON.parse(line))
    : []
const keyOf = ({ temperature, fallback, level, bot, index, white }) =>
  [temperature, fallback, level, bot, index, white].join()

const skip = Number(args.skip)
const finished = new Set(readGames().map(keyOf))
const jobs = JSON.parse(readFileSync(args.pool, 'utf8'))
  .opening.slice(skip, skip + Number(args.openings))
  .flatMap(({ moves: opening }, offset) =>
    matches.flatMap(({ level, temperature }) =>
      [true, false].map((white) => ({
        level, temperature, fallback, bot: maia.bots[level], index: skip + offset, white, opening,
      })),
    ),
  )
const queue = jobs.filter((job) => !finished.has(keyOf(job)))
console.log(`${queue.length} games to play, ${jobs.length - queue.length} already in ${args.out}`)

const runWorker = async ([command, env]) => {
  const stockfish = await new Uci([
    'node', 'node_modules/stockfish/bin/stockfish-18-lite-single.js',
  ]).boot()
  const bot = await new Uci(command, env).boot()
  for (let job = queue.shift(); job; job = queue.shift()) {
    const { opening, ...game } = job
    const result = await playGame(stockfish, bot, { ...game, opening })
    appendFileSync(args.out, `${JSON.stringify({ ...game, ...result })}\n`)
  }
  stockfish.quit()
  bot.quit()
}
await Promise.all(maia.commands.slice(0, queue.length).map(runWorker))

const table = {}
for (const { temperature, fallback, level, bot, score } of readGames()) {
  const row = (table[`${fallback} T=${temperature} vs ${level} (${bot})`] ??= { won: 0, drawn: 0, lost: 0 })
  row[score === 1 ? 'won' : score === 0 ? 'lost' : 'drawn'] += 1
}
for (const row of Object.values(table)) {
  row.score = Number(
    ((row.won + row.drawn / 2) / (row.won + row.drawn + row.lost)).toFixed(3),
  )
}
console.table(table)
