import { execFileSync, spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, expect, it } from 'vitest'

const hook = fileURLToPath(new URL('../.githooks/pre-push', import.meta.url))
let scratch, main, linked, env, record, hold

beforeEach(() => {
  scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pre-push-lock-')))
  main = path.join(scratch, 'main')
  linked = path.join(scratch, 'linked')
  record = path.join(scratch, 'record')
  hold = path.join(scratch, 'hold')
  const bin = path.join(scratch, 'bin')
  const inherited = Object.entries(process.env).filter(
    ([key]) => !key.startsWith('GIT_') && !key.startsWith('GHOSTREPLAY_TEST_PG_'),
  )
  env = {
    ...Object.fromEntries(inherited),
    GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_CONFIG_NOSYSTEM: '1',
    PATH: `${bin}${path.delimiter}${process.env.PATH}`,
    GATE_RECORD: record,
    GATE_HOLD: hold,
  }
  fs.mkdirSync(bin)
  // Stands in for every gate command. The lint gate blocks while $GATE_HOLD exists.
  const stub = path.join(bin, 'npm')
  fs.writeFileSync(stub, `#!/bin/sh
[ "$1" = -c ] && exit 0
echo "$PWD" >>"$GATE_RECORD"
if [ "$2" = lint ]; then
  while [ -e "$GATE_HOLD" ]; do sleep 0.05; done
  exit "\${GATE_LINT_STATUS:-0}"
fi
`)
  fs.chmodSync(stub, 0o755)
  const git = (...args) => execFileSync('git', args, { cwd: main, env })
  fs.mkdirSync(main)
  git('init', '-q')
  git('config', 'user.name', 'Test')
  git('config', 'user.email', 'test@example.invalid')
  fs.writeFileSync(path.join(main, '.gitignore'), '.test-results\n.venv\n')
  git('add', '.gitignore')
  git('commit', '-qm', 'seed')
  git('worktree', 'add', '-q', '--detach', linked)
  for (const tree of [main, linked]) {
    fs.mkdirSync(path.join(tree, 'backend/.venv/bin'), { recursive: true })
    fs.symlinkSync(stub, path.join(tree, 'backend/.venv/bin/python'))
  }
})

afterEach(() => {
  fs.rmSync(hold, { force: true })
  fs.rmSync(scratch, { recursive: true, force: true })
})

function run(tree, extraEnv = {}) {
  const child = spawn('bash', [hook], { cwd: tree, env: { ...env, ...extraEnv } })
  const result = { output: '', status: undefined }
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => { result.output += chunk })
  }
  result.done = new Promise((resolve) => {
    child.on('close', (status) => { result.status = status; resolve(result) })
  })
  return result
}

const gatesRun = () => fs.existsSync(record) ? fs.readFileSync(record, 'utf8').trim().split('\n').length : 0
const GATES = 7
const runLogs = (tree) =>
  fs.readdirSync(path.join(tree, '.test-results/pre-push')).filter((name) => name !== 'latest').sort()

/** Start `second` while `first` holds the lock, then let both finish. */
async function overlap(firstEnv, secondTree, whileWaiting = () => {}) {
  fs.writeFileSync(hold, '')
  const first = run(main, firstEnv)
  await expect.poll(gatesRun, { timeout: 10_000 }).toBe(1)
  const second = run(secondTree)
  await expect.poll(() => second.output, { timeout: 10_000 }).toContain('Waiting for another pre-push gate')
  expect(second.output).toContain(main)
  expect(gatesRun()).toBe(1)
  whileWaiting()
  fs.rmSync(hold)
  await Promise.all([first.done, second.done])
  return { first, second }
}

it('skips a waiting push when the same checkout passed meanwhile', async () => {
  const { first, second } = await overlap({}, main)
  expect([first.status, second.status], first.output + second.output).toEqual([0, 0])
  expect(gatesRun()).toBe(GATES)
  expect(second.output).toContain('not repeating it')
}, 30_000)

it.each([
  { change: 'an untracked file appeared', firstEnv: {}, firstStatus: 0, edit: () => fs.writeFileSync(path.join(main, 'new'), 'x') },
  { change: 'a tracked file changed', firstEnv: {}, firstStatus: 0, edit: () => fs.appendFileSync(path.join(main, '.gitignore'), 'x\n') },
  { change: 'the first gate failed', firstEnv: { GATE_LINT_STATUS: '1' }, firstStatus: 1, edit: () => {} },
])('runs a waiting push when $change', async ({ firstEnv, firstStatus, edit }) => {
  const { first, second } = await overlap(firstEnv, main, edit)
  expect([first.status, second.status], first.output + second.output).toEqual([firstStatus, 0])
  expect(gatesRun()).toBe(2 * GATES)
}, 30_000)

it('runs a waiting push when the files cannot all be read', async () => {
  const unreadable = path.join(main, 'unreadable')
  fs.writeFileSync(unreadable, 'x')
  fs.chmodSync(unreadable, 0o000)
  const { first, second } = await overlap({}, main)
  expect([first.status, second.status], first.output + second.output).toEqual([0, 0])
  expect(gatesRun()).toBe(2 * GATES)
}, 30_000)

it('makes linked worktrees wait but not share a pass', async () => {
  const { first, second } = await overlap({}, linked)
  expect([first.status, second.status], first.output + second.output).toEqual([0, 0])
  const trees = fs.readFileSync(record, 'utf8').trim().split('\n')
  expect(trees).toEqual([...Array(GATES).fill(main), ...Array(GATES).fill(linked)])
}, 30_000)

it('always runs a push that did not wait, with its own logs', async () => {
  await run(main).done
  const [firstLogs] = runLogs(main)
  const second = await run(main).done
  expect(second.status, second.output).toBe(0)
  expect(gatesRun()).toBe(2 * GATES)
  expect(runLogs(main)).toHaveLength(2)
  const latest = fs.readlinkSync(path.join(main, '.test-results/pre-push/latest'))
  expect(latest).not.toBe(firstLogs)
  expect(second.output).toContain(latest)
}, 30_000)
