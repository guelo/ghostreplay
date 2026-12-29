import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../analytics/posthog', () => ({ captureEvent: vi.fn() }))

import { AUTH_STORAGE_KEYS } from '../contexts/authStorage'
import { __resetAuthRenewalForTests } from '../utils/api'
import {
  allImported,
  json,
  lichessGames,
  ndjson,
  signInAs,
  type ImportRequest,
} from '../test/lichess'
import {
  captureImportAccount,
  lookUpLichessAccount,
  removeLichessImports,
  startLichessImport,
  type LichessImportOutcome,
} from './lichessImport'

type Answer = Response | Promise<Response>

/** The export's body, one element per network chunk. An Error breaks the connection. */
type Parts = (string | Uint8Array | Error)[]

const fetchMock = vi.fn<typeof fetch>()
let exportAnswer: () => Answer
let postAnswer: (body: NonNullable<ImportRequest['body']>, call: number) => Answer
let posts: ImportRequest[]
let exportUrl: string | null
let exportSignal: AbortSignal | null

const streamOf = (parts: Parts, { hang = false } = {}): Response => {
  const encoder = new TextEncoder()
  const queue = [...parts]
  return new Response(
    new ReadableStream<Uint8Array>(
      {
        start(controller) {
          exportSignal?.addEventListener('abort', () => {
            try {
              controller.error(new DOMException('Aborted', 'AbortError'))
            } catch {
              // Already closed.
            }
          })
        },
        pull(controller) {
          const part = queue.shift()
          if (part instanceof Error) controller.error(part)
          else if (part !== undefined) {
            controller.enqueue(typeof part === 'string' ? encoder.encode(part) : part)
          } else if (!hang) controller.close()
          else return new Promise(() => {})
        },
      },
      { highWaterMark: 0 },
    ),
  )
}

const exports = (parts: Parts, options?: { hang?: boolean }) => {
  exportAnswer = () => streamOf(parts, options)
}

beforeEach(() => {
  __resetAuthRenewalForTests()
  localStorage.removeItem(AUTH_STORAGE_KEYS.credentials)
  posts = []
  exportUrl = null
  exportSignal = null
  exports([])
  postAnswer = (body) => json(allImported(body))
  fetchMock.mockReset().mockImplementation(async (input, init) => {
    const url = String(input)
    if (url.startsWith('https://lichess.org/api/games/user/')) {
      exportUrl = url
      exportSignal = init?.signal ?? null
      return exportAnswer()
    }
    if (url.endsWith('/api/imports/lichess')) {
      const request: ImportRequest = {
        method: init?.method ?? 'GET',
        token: new Headers(init?.headers).get('Authorization')?.replace('Bearer ', ''),
        body: init?.body ? JSON.parse(String(init.body)) : null,
      }
      posts.push(request)
      return postAnswer(request.body!, posts.length)
    }
    throw new Error(`Unexpected request to ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
  localStorage.removeItem(AUTH_STORAGE_KEYS.token)
})

const begin = async (knownIds: string[] = [], period: 'year' | 'all' = 'all') => {
  if (!localStorage.getItem(AUTH_STORAGE_KEYS.token)) signInAs(1)
  return startLichessImport({
    account: await captureImportAccount(1),
    username: 'Player_1',
    period,
    knownIds,
    onProgress: () => {},
  })
}
const run = async (knownIds?: string[]): Promise<LichessImportOutcome> =>
  (await begin(knownIds)).outcome

const sent = () => posts.map(({ body }) => [body!.games.length, body!.final])
const sentIds = () => posts.flatMap(({ body }) => body!.games.map((game) => game.id))

describe('reading the export', () => {
  it('joins games that are split across network chunks', async () => {
    const games = [{ id: 'abcd0001', note: 'é' }, { id: 'abcd0002' }]
    const bytes = new TextEncoder().encode(ndjson(games))
    // One byte at a time also splits the two-byte letter.
    exports(Array.from(bytes, (byte) => new Uint8Array([byte])))
    const outcome = await run()
    expect(posts.flatMap(({ body }) => body!.games)).toEqual(games)
    expect(outcome).toMatchObject({ problem: null, counts: { found: 2, imported: 2 } })
  })

  it.each([
    ['ends inside a line', [ndjson(lichessGames(3)), '{"id":"cut']],
    ['breaks off', [ndjson(lichessGames(3)), new Error('reset')]],
  ])('imports what arrived when the stream %s', async (_, parts) => {
    exports(parts)
    const outcome = await run()
    expect(sent()).toEqual([[3, true]])
    expect(outcome).toMatchObject({ problem: 'connection_lost', counts: { imported: 3 } })
  })

  it('asks for the last 12 months or for everything', async () => {
    await (await begin([], 'year')).outcome
    const since = Number(new URL(exportUrl!).searchParams.get('since'))
    const days = (Date.now() - since) / 86_400_000
    expect(days).toBeGreaterThan(364)
    expect(days).toBeLessThan(367)

    await (await begin([], 'all')).outcome
    expect(new URL(exportUrl!).searchParams.has('since')).toBe(false)
  })

  it.each([
    [404, 'export_refused'],
    [429, 'rate_limited'],
    [503, 'lichess_unavailable'],
  ])('reports status %i', async (status, problem) => {
    exportAnswer = () => json({}, status)
    expect(await run()).toMatchObject({ problem, uploadAttempted: false })
    expect(posts).toEqual([])
  })
})

describe('uploading', () => {
  it('reports each game as it is read, before any upload', async () => {
    signInAs(1)
    exports([ndjson(lichessGames(3))], { hang: true })
    const found: number[] = []
    const importRun = startLichessImport({
      account: await captureImportAccount(1),
      username: 'Player_1',
      period: 'all',
      knownIds: ['game0001'],
      onProgress: (counts) => found.push(counts.found),
    })
    await vi.waitFor(() => expect(found).toEqual([1, 2, 3]))
    expect(posts).toEqual([])
    importRun.stop()
    await importRun.outcome
  })

  it('sends chunks of ten, one at a time, and finishes with the last', async () => {
    let active = 0
    let most = 0
    postAnswer = async (body) => {
      most = Math.max(most, (active += 1))
      await new Promise((resolve) => setTimeout(resolve, 1))
      active -= 1
      return json(allImported(body))
    }
    exports([ndjson(lichessGames(23))])
    const outcome = await run()
    expect(sent()).toEqual([[10, false], [10, false], [3, true]])
    expect(most).toBe(1)
    expect(outcome).toMatchObject({
      problem: null,
      uploadAttempted: true,
      uploadUnconfirmed: false,
      rating: 1540,
      counts: { found: 23, imported: 23, newTargets: 23 },
    })
  })

  it('finishes with a request of its own when the last chunk was full', async () => {
    exports([ndjson(lichessGames(10))])
    await run()
    expect(sent()).toEqual([[10, false], [0, true]])
  })

  it('never sends known games, but sends an old one that was analysed later', async () => {
    const [first, later, last] = lichessGames(3)
    exports([ndjson([first, later, last])])
    const outcome = await run([first.id, last.id])
    expect(sentIds()).toEqual([later.id])
    expect(outcome.counts).toMatchObject({ found: 3, imported: 1, alreadyImported: 2 })
  })

  it('counts each result, with the reasons for skipped games', async () => {
    const result = (rest: object) => ({
      external_id: null, reason: null, session_id: null, target: 'none', ...rest,
    })
    postAnswer = () =>
      json({
        results: [
          result({ status: 'imported', target: 'existing' }),
          result({ status: 'duplicate' }),
          result({ status: 'failed' }),
          result({ status: 'skipped', reason: 'not_standard' }),
          result({ status: 'skipped', reason: 'not_standard' }),
        ],
        rating: null,
      })
    exports([ndjson(lichessGames(5))])
    expect(await run()).toMatchObject({
      counts: { imported: 1, alreadyImported: 1, failed: 1, skipped: 2, newTargets: 0 },
      skipReasons: { not_standard: 2 },
      rating: null,
    })
  })
})

describe('finishing', () => {
  it('stops at once, and lets the upload on its way finish', async () => {
    let answer: (response: Response) => void = () => {}
    postAnswer = (body, call) =>
      call === 1
        ? new Promise((resolve) => {
            answer = () => resolve(json(allImported(body)))
          })
        : json(allImported(body))
    exports([ndjson(lichessGames(15))], { hang: true })
    const importRun = await begin()
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    importRun.stop()
    expect(exportSignal!.aborted).toBe(true)
    answer(json({}))
    expect(await importRun.outcome).toMatchObject({
      problem: 'stopped',
      counts: { imported: 10 },
    })
    expect(sent()).toEqual([[10, false], [0, true]])
  })

  it('stops while it waits for Lichess, without sending a partial chunk', async () => {
    exports([ndjson(lichessGames(3))], { hang: true })
    const importRun = await begin()
    await new Promise((resolve) => setTimeout(resolve, 5))
    importRun.stop()
    expect(await importRun.outcome).toMatchObject({
      problem: 'stopped',
      uploadAttempted: false,
    })
    expect(posts).toEqual([])
  })

  it('ends after an upload without an answer, and still finishes', async () => {
    postAnswer = (body, call) => {
      if (call === 1) throw new TypeError('Failed to fetch')
      return json(allImported(body))
    }
    exports([ndjson(lichessGames(25))])
    expect(await run()).toMatchObject({
      problem: 'server_unavailable',
      uploadAttempted: true,
      uploadUnconfirmed: true,
      unfinished: false,
      rating: 1540,
    })
    expect(sent()).toEqual([[10, false], [0, true]])
  })

  it('repeats a failed last request once, without its games', async () => {
    postAnswer = () => json({}, 503)
    exports([ndjson(lichessGames(2))])
    expect(await run()).toMatchObject({
      problem: 'server_unavailable',
      uploadUnconfirmed: true,
    })
    expect(sent()).toEqual([[2, true], [0, true]])
  })

  it.each([
    ['the last chunk was full', []],
    ['every game was known', lichessGames(10).map((game) => game.id)],
  ])('reports that it could not finish when %s', async (_, knownIds) => {
    postAnswer = (body) => (body.final ? json({}, 503) : json(allImported(body)))
    exports([ndjson(lichessGames(10))])
    expect(await run(knownIds)).toMatchObject({
      problem: 'server_unavailable',
      uploadUnconfirmed: false,
      unfinished: true,
    })
    expect(sent().slice(-2)).toEqual([[0, true], [0, true]])
  })

  it('reports no problem when the repeated last request succeeds', async () => {
    postAnswer = (body, call) => (call === 2 ? json({}, 503) : json(allImported(body)))
    exports([ndjson(lichessGames(10))])
    expect(await run()).toMatchObject({ problem: null, unfinished: false, rating: 1540 })
    expect(sent()).toEqual([[10, false], [0, true], [0, true]])
  })

  // Repairs an earlier run that saved its games but never finished.
  it('finishes when every game was known, and reports the Elo', async () => {
    const games = lichessGames(12)
    exports([ndjson(games)])
    const outcome = await run(games.map((game) => game.id))
    expect(sent()).toEqual([[0, true]])
    expect(outcome).toMatchObject({ rating: 1540, uploadAttempted: false, problem: null })
  })

  it.each([
    ['the export is empty', () => exports([])],
    ['Lichess limits requests', () => (exportAnswer = () => json({}, 429))],
  ])('finishes when there are imports and %s', async (_, arrange) => {
    arrange()
    await run(['abcd0001'])
    expect(sent()).toEqual([[0, true]])
  })

  it('sends nothing when there are no games and no earlier imports', async () => {
    expect(await run()).toMatchObject({ problem: null, counts: { found: 0 } })
    expect(posts).toEqual([])
  })
})

describe('accounts', () => {
  const changes: [string, () => void][] = [
    ['another user signs in', () => signInAs(2)],
    ['the user signs out', () => localStorage.removeItem(AUTH_STORAGE_KEYS.token)],
  ]

  it.each(changes)('sends nothing more after %s during an upload', async (_, change) => {
    const token = signInAs(1)
    postAnswer = (body) => {
      change()
      return json(allImported(body))
    }
    exports([ndjson(lichessGames(30))], { hang: true })
    const outcome = await run()
    expect(outcome).toMatchObject({ problem: 'account_changed', counts: { imported: 0 } })
    expect(posts.map((post) => post.token)).toEqual([token])
    expect(exportSignal!.aborted).toBe(true)
  })

  it.each(changes)('sends nothing more after %s between uploads', async (_, change) => {
    const token = signInAs(1)
    const [first, second] = [lichessGames(10, 'aaaa'), lichessGames(10, 'bbbb')]
    exportAnswer = () => {
      const parts = [ndjson(first), ndjson(second)]
      let part = 0
      return new Response(
        new ReadableStream({
          pull(controller) {
            if (part === 1) change()
            controller.enqueue(new TextEncoder().encode(parts[part]))
            part += 1
          },
        }, { highWaterMark: 0 }),
      )
    }
    expect(await run()).toMatchObject({
      problem: 'account_changed',
      counts: { imported: 10 },
    })
    expect(posts.map((post) => post.token)).toEqual([token])
    expect(exportSignal!.aborted).toBe(true)
  })

  it('goes on with its own token when the same user gets a new one', async () => {
    const token = signInAs(1)
    postAnswer = (body) => {
      signInAs(1, 'claimed')
      return json(allImported(body))
    }
    exports([ndjson(lichessGames(15))])
    expect(await run()).toMatchObject({ problem: null, counts: { imported: 15 } })
    expect(posts.map((post) => post.token)).toEqual([token, token])
  })

  it('stops at a 401 without another request', async () => {
    localStorage.setItem(
      AUTH_STORAGE_KEYS.credentials,
      JSON.stringify({ username: 'user_1', password: 'secret' }),
    )
    postAnswer = () => json({ detail: 'Invalid token' }, 401)
    exports([ndjson(lichessGames(15))])
    expect(await run()).toMatchObject({ problem: 'signed_out' })
    expect(sent()).toEqual([[10, false]])
  })

  it('does not start for a user who is no longer signed in', async () => {
    signInAs(2)
    await expect(captureImportAccount(1)).rejects.toMatchObject({
      problem: 'account_changed',
    })
  })
})

describe('removing imported games', () => {
  const removal = { removed_games: 2, removed_targets: 1, kept_targets: 0, rating: null }

  it('asks once, with the token of the account that confirmed it', async () => {
    const token = signInAs(1)
    fetchMock.mockReset().mockImplementation(async () => {
      signInAs(1, 'renewed')
      return json(removal)
    })
    expect(await removeLichessImports(1, 'Player_1')).toEqual(removal)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toMatch(/\/api\/imports\/lichess\/Player_1$/)
    expect(init?.method).toBe('DELETE')
    expect(new Headers(init?.headers).get('Authorization')).toBe(`Bearer ${token}`)
  })

  it('sends nothing for an account that is no longer signed in', async () => {
    signInAs(2)
    fetchMock.mockReset()
    await expect(removeLichessImports(1, 'Player_1')).rejects.toMatchObject({
      problem: 'account_changed',
    })
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('does not report to an account that signed in meanwhile', async () => {
    signInAs(1)
    fetchMock.mockReset().mockImplementation(async () => {
      signInAs(2)
      return json(removal)
    })
    await expect(removeLichessImports(1, 'Player_1')).rejects.toMatchObject({
      problem: 'account_changed',
    })
  })
})

describe('looking up the account', () => {
  const signal = new AbortController().signal
  const answer = (body: unknown, status = 200) =>
    fetchMock.mockReset().mockResolvedValue(json(body, status))

  it('trims the name and returns the spelling of Lichess', async () => {
    answer({
      username: 'Player_1',
      perfs: { blitz: { rating: 1650 } },
      count: { all: 321 },
      createdAt: Date.UTC(2019, 5, 1),
    })
    expect(await lookUpLichessAccount(' player_1 ', signal)).toEqual({
      username: 'Player_1',
      url: 'https://lichess.org/@/Player_1',
      blitz: 1650,
      rapid: null,
      games: 321,
      joinedYear: 2019,
    })
    expect(fetchMock.mock.calls[0][0]).toBe('https://lichess.org/api/user/player_1')
  })

  it.each(['', 'x', 'two words', '../account', 'a'.repeat(31)])(
    'does not ask Lichess about %j',
    async (name) => {
      await expect(lookUpLichessAccount(name, signal)).rejects.toMatchObject({
        problem: 'invalid_username',
      })
      expect(fetchMock).not.toHaveBeenCalled()
    },
  )

  it.each([
    [404, {}, 'unknown_account'],
    [200, { username: 'Player_1', disabled: true }, 'closed_account'],
    [429, {}, 'rate_limited'],
    [503, {}, 'lichess_unavailable'],
  ])('reports status %i with %j', async (status, body, problem) => {
    answer(body, status)
    await expect(lookUpLichessAccount('player_1', signal)).rejects.toMatchObject({
      problem,
    })
  })
})
