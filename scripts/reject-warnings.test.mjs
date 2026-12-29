import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { expect, it } from 'vitest'

const script = fileURLToPath(new URL('./reject-warnings.sh', import.meta.url))
const run = (command) => spawnSync('bash', [script, 'sh', '-c', command], {
  encoding: 'utf8',
  // In a UTF-8 locale, macOS sed stops at a byte that is not valid UTF-8.
  env: { ...process.env, LC_ALL: 'C.UTF-8' },
})

it.each([
  { name: 'passes clean output through', command: 'echo built', status: 0 },
  { name: "keeps the command's own exit status", command: 'echo warning: x; exit 7', status: 7 },
  { name: 'rejects a warning on stderr', command: 'echo "Warning: x" >&2', status: 1 },
  { name: 'rejects a coloured Vite notice', command: "printf '\\033[33m(!) chunk\\033[39m\\n'", status: 1 },
  { name: 'rejects a warning after a byte that is not UTF-8', command: "printf '\\377\\nWarning: x\\n'", status: 1 },
  { name: 'rejects a React act() warning', command: 'echo "update was not wrapped in act(...)"', status: 1 },
])('$name', ({ command, status }) => {
  const result = run(command)
  expect(result.status, result.stdout + result.stderr).toBe(status)
})
