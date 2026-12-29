import { execFileSync, spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, expect, it } from 'vitest'

const script = fileURLToPath(new URL('./land.sh', import.meta.url))
const BRANCH = 'refs/heads/ci/g-example'
let scratch, remote, local, other, env, state, onPush

beforeEach(() => {
  scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'land-')))
  remote = path.join(scratch, 'remote.git')
  local = path.join(scratch, 'local')
  other = path.join(scratch, 'other')
  state = path.join(scratch, 'state')
  const bin = path.join(scratch, 'bin')
  fs.mkdirSync(bin)
  const inherited = Object.entries(process.env).filter(([key]) => !key.startsWith('GIT_'))
  env = {
    ...Object.fromEntries(inherited),
    GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_AUTHOR_NAME: 'Test', GIT_AUTHOR_EMAIL: 'test@example.invalid',
    GIT_COMMITTER_NAME: 'Test', GIT_COMMITTER_EMAIL: 'test@example.invalid',
    PATH: `${bin}${path.delimiter}${process.env.PATH}`,
    LAND_POLL_SECONDS: '0.05',
    GH_STATE: state,
    GH_REMOTE: remote,
  }
  // Stands in for GitHub: $GH_STATE holds what `gh run view` reports, or "error", and
  // $GH_STATE.run the ID of the newest gate run, once there is one.
  const gh = path.join(bin, 'gh')
  fs.writeFileSync(gh, `#!/bin/sh
case "$1 $2 $*" in
  "run list "*) [ ! -e "$GH_STATE.run" ] || cat "$GH_STATE.run" ;;
  "run view "*"--json url"*) echo "https://example.invalid/runs/$3" ;;
  "run view "*"--json jobs"*) echo "  backend: failure" ;;
  "run view "*) s=$(cat "$GH_STATE"); [ "$s" = error ] && exit 1; echo "$s" ;;
  "api "*) for ref; do :; done; git --git-dir="$GH_REMOTE" update-ref -d "refs/heads/\${ref##*/heads/}" ;;
  *) exit 9 ;;
esac
`)
  fs.chmodSync(gh, 0o755)
  setGate('in_progress ')

  git(scratch, 'init', '-q', '--bare', '--initial-branch=master', remote)
  git(scratch, 'init', '-q', '--initial-branch=master', local)
  git(local, 'remote', 'add', 'origin', remote)
  fs.mkdirSync(path.join(local, '.github/workflows'), { recursive: true })
  fs.writeFileSync(path.join(local, '.github/workflows/gate.yml'), 'name: gate\n')
  git(local, 'add', '.')
  commit(local, 'seed')
  git(local, 'push', '-q', 'origin', 'master')
  git(scratch, 'clone', '-q', remote, other)

  // From here on, a push starts run 7 at once.
  onPush = path.join(remote, 'hooks/post-receive')
  fs.mkdirSync(path.dirname(onPush), { recursive: true })
  fs.writeFileSync(onPush, '#!/bin/sh\necho 7 > "$GH_STATE.run"\n')
  fs.chmodSync(onPush, 0o755)
})

afterEach(() => {
  fs.rmSync(scratch, { recursive: true, force: true })
})

function git(cwd, ...args) {
  return execFileSync('git', args, { cwd, env, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim()
}

function commit(cwd, message) {
  git(cwd, 'commit', '-q', '--allow-empty', '-m', message)
  return git(cwd, 'rev-parse', 'HEAD')
}

// Replaced in one step, so the stub never reads a half-written file.
function replaceFile(file, value) {
  fs.writeFileSync(`${file}.new`, value)
  fs.renameSync(`${file}.new`, file)
}
const setGate = (value) => replaceFile(state, value)

const remoteRef = (ref) => git(local, 'ls-remote', 'origin', ref).split('\t')[0]
const remoteMaster = () => remoteRef('refs/heads/master')

function land(...args) {
  const child = spawn('bash', [script, ...args], { cwd: local, env })
  const result = { output: '' }
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => { result.output += chunk })
  }
  result.done = new Promise((resolve) => {
    child.on('close', (status) => { result.status = status; resolve(result) })
  })
  return result
}

const waiting = (run) =>
  expect.poll(() => run.output, { timeout: 10_000 }).toContain('Waiting for the gate')

it('lands the tested commit and those before it, not one made while CI ran', async () => {
  const before = remoteMaster()
  commit(local, 'agent 1')
  const mine = commit(local, 'agent 2')
  const run = land('g-example')
  await waiting(run)
  expect(remoteRef(BRANCH)).toBe(mine)
  expect(remoteMaster()).toBe(before)

  commit(local, 'agent 3')
  setGate('completed success')
  await run.done
  expect(run.status, run.output).toBe(0)
  expect(remoteMaster()).toBe(mine)
  expect(remoteRef(BRANCH)).toBe('')
  expect(run.output).toContain(`LANDED: ${mine}`)
}, 30_000)

it.each(['failure', 'cancelled'])('leaves master alone when the gate ends in %s', async (conclusion) => {
  const before = remoteMaster()
  const mine = commit(local, 'broken')
  setGate(`completed ${conclusion}`)
  const run = await land('g-example').done
  expect(run.status, run.output).toBe(1)
  expect(remoteMaster()).toBe(before)
  expect(run.output).toContain(`NOT LANDED: ${mine}`)

  // After `gh run rerun`, the same command picks the run up again.
  setGate('completed success')
  const again = await land('g-example').done
  expect(again.status, again.output).toBe(0)
  expect(remoteMaster()).toBe(mine)
}, 30_000)

it('waits for the new run after a push, instead of reporting an old one', async () => {
  const mine = commit(local, 'mine')
  setGate('completed failure')
  expect((await land('g-example').done).status).toBe(1)

  // Landing the same commit again after its branch was deleted: GitHub still lists
  // run 7, and takes a moment to create the next one.
  git(remote, 'update-ref', '-d', BRANCH)
  fs.rmSync(onPush)
  const run = land('g-example')
  await expect.poll(() => remoteRef(BRANCH), { timeout: 10_000 }).toBe(mine)
  await new Promise((resolve) => setTimeout(resolve, 300))
  expect(run.output).not.toContain('Waiting for the gate')

  setGate('completed success')
  replaceFile(`${state}.run`, '8')
  await run.done
  expect(run.status, run.output).toBe(0)
  expect(run.output).toContain('runs/8')
  expect(remoteMaster()).toBe(mine)
}, 30_000)

it('keeps waiting when GitHub cannot be reached for a moment', async () => {
  const mine = commit(local, 'mine')
  const run = land('g-example')
  await waiting(run)
  setGate('error')
  await new Promise((resolve) => setTimeout(resolve, 150))
  setGate('completed success')
  await run.done
  expect(run.status, run.output).toBe(0)
  expect(remoteMaster()).toBe(mine)
}, 30_000)

it('counts as landed when a later commit that includes it landed first', async () => {
  commit(local, 'mine')
  const run = land('g-example')
  await waiting(run)
  const later = commit(local, 'later')
  git(local, 'push', '-q', 'origin', `${later}:refs/heads/master`)
  setGate('completed failure')
  await run.done
  expect(run.status, run.output).toBe(0)
  expect(remoteMaster()).toBe(later)
}, 30_000)

it('never overwrites work that reached master from another checkout', async () => {
  const mine = commit(local, 'mine')
  const run = land('g-example')
  await waiting(run)
  const theirs = commit(other, 'theirs')
  git(other, 'push', '-q', 'origin', 'master')
  setGate('completed success')
  await run.done
  expect(run.status, run.output).toBe(2)
  expect(remoteMaster()).toBe(theirs)
  expect(run.output).toContain(`NOT LANDED: ${mine}`)

  // The next attempt stops before it spends any CI time.
  const again = await land('g-example', commit(local, 'mine again')).done
  expect(again.status, again.output).toBe(2)
  expect(again.output).toContain('origin/master has commits')
  expect(again.output).not.toContain('Waiting for the gate')
}, 30_000)

it('refuses a commit that has no gate workflow, and a bad bead id', async () => {
  const before = remoteMaster()
  expect((await land('master').done).status).toBe(2)
  git(local, 'rm', '-q', '.github/workflows/gate.yml')
  commit(local, 'no gate')
  const run = await land('g-example').done
  expect(run.status, run.output).toBe(2)
  expect(remoteRef(BRANCH)).toBe('')
  expect(remoteMaster()).toBe(before)
}, 30_000)
