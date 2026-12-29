/**
 * Imports a player's analysed Lichess games.
 *
 * The browser reads the games from Lichess and uploads them in small chunks. A run can
 * end early for many reasons, and importing again always completes it: the server knows
 * which games it has.
 *
 * Imported games can also be removed again, one Lichess account at a time.
 */
import { AUTH_STORAGE_KEYS, readTokenPayload } from '../contexts/authStorage'
import {
  ApiError,
  deleteLichessImports,
  ensureFreshToken,
  postLichessImport,
  type LichessImportResult,
  type LichessRemoval,
  type LichessSkipReason,
} from '../utils/api'

const LICHESS_URL = 'https://lichess.org'
const CHUNK_SIZE = 10
const USERNAME = /^[A-Za-z0-9_-]{2,30}$/

export type LichessImportPeriod = 'year' | 'all'

export type LichessImportProblem =
  | 'invalid_username'
  | 'unknown_account'
  | 'closed_account'
  /** Lichess answers 404 to any client it takes for a crawler. */
  | 'export_refused'
  | 'rate_limited'
  | 'lichess_unavailable'
  /** The export broke off; the games before that were imported. */
  | 'connection_lost'
  | 'server_unavailable'
  | 'signed_out'
  | 'account_changed'
  | 'stopped'

export class LichessImportError extends Error {
  readonly problem: LichessImportProblem

  constructor(problem: LichessImportProblem) {
    super(problem)
    this.name = 'LichessImportError'
    this.problem = problem
  }
}

export const problemOf = (error: unknown): LichessImportProblem => {
  if (error instanceof LichessImportError) return error.problem
  console.error('Lichess import failed', error)
  return 'server_unavailable'
}

/** The Ghost Replay account an import writes to, from start to end. */
export interface ImportAccount {
  userId: number
  token: string
}

/** Compares users, not tokens: a claim or renewal gives the same user a new token. */
const readTokenOf = (userId: number): string => {
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  const payload = token ? readTokenPayload(token) : null
  if (!token || Number(payload?.sub) !== userId) {
    throw new LichessImportError('account_changed')
  }
  return token
}

/** Binds an import to `userId`, who must be the one signed in. */
export const captureImportAccount = async (userId: number): Promise<ImportAccount> => {
  const renewal = await ensureFreshToken()
  if (renewal?.status === 'unavailable') {
    throw new LichessImportError('server_unavailable')
  }
  return { userId, token: readTokenOf(userId) }
}

/** Runs an import request, unless or until another account is signed in. */
export const asImportAccount = async <T>(
  account: ImportAccount,
  request: (token: string) => Promise<T>,
): Promise<T> => {
  readTokenOf(account.userId)
  try {
    return await request(account.token)
  } catch (error) {
    throw new LichessImportError(
      error instanceof ApiError && error.status === 401
        ? 'signed_out'
        : 'server_unavailable',
    )
  } finally {
    // Whatever the answer was, it is not for the account signed in now.
    readTokenOf(account.userId)
  }
}

/** Removes the games of one Lichess account from `userId`, who must be signed in. */
export const removeLichessImports = async (
  userId: number,
  username: string,
): Promise<LichessRemoval> =>
  asImportAccount(await captureImportAccount(userId), (token) =>
    deleteLichessImports(token, username),
  )

const fetchLichess = async (
  path: string,
  notFound: LichessImportProblem,
  init: RequestInit,
): Promise<Response> => {
  let response: Response
  try {
    response = await fetch(`${LICHESS_URL}${path}`, init)
  } catch {
    throw new LichessImportError(
      init.signal?.aborted ? 'stopped' : 'lichess_unavailable',
    )
  }
  if (response.ok) return response
  if (response.status === 404) throw new LichessImportError(notFound)
  throw new LichessImportError(
    response.status === 429 ? 'rate_limited' : 'lichess_unavailable',
  )
}

export interface LichessAccount {
  /** In Lichess's own spelling. */
  username: string
  url: string
  blitz: number | null
  rapid: number | null
  games: number | null
  joinedYear: number | null
}

type LichessUserWire = {
  username?: string
  disabled?: boolean
  createdAt?: number
  count?: { all?: number }
  perfs?: { blitz?: { rating?: number }; rapid?: { rating?: number } }
}

export const lookUpLichessAccount = async (
  typedName: string,
  signal: AbortSignal,
): Promise<LichessAccount> => {
  const name = typedName.trim()
  if (!USERNAME.test(name)) throw new LichessImportError('invalid_username')
  const response = await fetchLichess(
    `/api/user/${encodeURIComponent(name)}`,
    'unknown_account',
    { signal },
  )
  let user: LichessUserWire
  try {
    user = (await response.json()) as LichessUserWire
  } catch {
    throw new LichessImportError(signal.aborted ? 'stopped' : 'lichess_unavailable')
  }
  if (user.disabled) throw new LichessImportError('closed_account')
  const username = user.username ?? name
  return {
    username,
    url: `${LICHESS_URL}/@/${encodeURIComponent(username)}`,
    blitz: user.perfs?.blitz?.rating ?? null,
    rapid: user.perfs?.rapid?.rating ?? null,
    games: user.count?.all ?? null,
    joinedYear:
      user.createdAt === undefined ? null : new Date(user.createdAt).getFullYear(),
  }
}

/** The analysed games, newest first, read no faster than the caller takes them. */
async function* exportGames(
  username: string,
  period: LichessImportPeriod,
  signal: AbortSignal,
): AsyncGenerator<unknown> {
  let query =
    'analysed=true&evals=true&tags=false&perfType=blitz,rapid,classical,correspondence'
  if (period === 'year') {
    const since = new Date()
    since.setFullYear(since.getFullYear() - 1)
    query += `&since=${since.getTime()}`
  }
  const response = await fetchLichess(
    `/api/games/user/${encodeURIComponent(username)}?${query}`,
    'export_refused',
    { headers: { Accept: 'application/x-ndjson' }, signal },
  )
  if (!response.body) return
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let unfinishedLine = ''
  for (;;) {
    let part: ReadableStreamReadResult<Uint8Array>
    try {
      part = await reader.read()
    } catch {
      throw new LichessImportError(signal.aborted ? 'stopped' : 'connection_lost')
    }
    const lines = (
      unfinishedLine + decoder.decode(part.value, { stream: !part.done })
    ).split('\n')
    unfinishedLine = part.done ? '' : (lines.pop() ?? '')
    for (const line of lines) {
      if (line.trim() === '') continue
      let game: unknown
      try {
        game = JSON.parse(line)
      } catch {
        // A dropped connection can also look like a normal end, inside a line.
        throw new LichessImportError('connection_lost')
      }
      yield game
    }
    if (part.done) return
  }
}

export interface LichessImportCounts {
  /** Games Lichess sent so far; the total is not known in advance. */
  found: number
  imported: number
  alreadyImported: number
  skipped: number
  failed: number
  newTargets: number
}

export interface LichessImportOutcome {
  counts: LichessImportCounts
  skipReasons: Partial<Record<LichessSkipReason, number>>
  /** Why the run ended early; null when it read every game. */
  problem: LichessImportProblem | null
  /** Games were sent, so there may be new ones even if no answer came. */
  uploadAttempted: boolean
  /** An upload got no usable answer, so some of its games may be saved. */
  uploadUnconfirmed: boolean
  /** The last request failed: the Elo and opening scores may lack games until the next import. */
  unfinished: boolean
  /** The Elo after the import, when the server reported one. */
  rating: number | null
}

export interface LichessImportRun {
  /** Ends the run early. An upload on its way still finishes. */
  stop: () => void
  /** Never rejects; a failure is the outcome's `problem`. */
  outcome: Promise<LichessImportOutcome>
}

export const startLichessImport = (options: {
  account: ImportAccount
  username: string
  period: LichessImportPeriod
  /** Ids of the games this user already imported. */
  knownIds: readonly string[]
  onProgress: (counts: LichessImportCounts) => void
}): LichessImportRun => {
  const controller = new AbortController()
  return {
    stop: () => controller.abort(),
    outcome: runImport({ ...options, controller }),
  }
}

const idOf = (game: unknown): unknown => (game as { id?: unknown } | null)?.id

const runImport = async ({
  account,
  username,
  period,
  knownIds,
  onProgress,
  controller,
}: Parameters<typeof startLichessImport>[0] & {
  controller: AbortController
}): Promise<LichessImportOutcome> => {
  const { signal } = controller
  const known = new Set<unknown>(knownIds)
  const counts: LichessImportCounts = {
    found: 0,
    imported: 0,
    alreadyImported: 0,
    skipped: 0,
    failed: 0,
    newTargets: 0,
  }
  const outcome: LichessImportOutcome = {
    counts,
    skipReasons: {},
    problem: null,
    uploadAttempted: false,
    uploadUnconfirmed: false,
    unfinished: false,
    rating: null,
  }
  const report = () => onProgress({ ...counts })

  const tally = (result: LichessImportResult) => {
    switch (result.status) {
      case 'imported':
        counts.imported += 1
        if (result.target === 'new') counts.newTargets += 1
        break
      case 'duplicate':
        counts.alreadyImported += 1
        break
      case 'failed':
        counts.failed += 1
        break
      case 'skipped':
        counts.skipped += 1
        if (result.reason) {
          outcome.skipReasons[result.reason] =
            (outcome.skipReasons[result.reason] ?? 0) + 1
        }
        break
    }
  }

  const upload = async (games: unknown[], final: boolean) => {
    const response = await asImportAccount(account, async (token) => {
      if (games.length > 0) outcome.uploadAttempted = true
      try {
        return await postLichessImport(token, { username, games, final })
      } catch (error) {
        if (games.length > 0) outcome.uploadUnconfirmed = true
        throw error
      }
    })
    response.results.forEach(tally)
    if (final) outcome.rating = response.rating?.rating ?? null
    report()
  }

  let chunk: unknown[] = []
  try {
    readTokenOf(account.userId)
    for await (const game of exportGames(username, period, signal)) {
      const isKnown = known.has(idOf(game))
      counts.found += 1
      if (isKnown) counts.alreadyImported += 1
      report()
      if (isKnown) continue
      chunk.push(game)
      if (chunk.length < CHUNK_SIZE) continue
      const games = chunk
      chunk = []
      await upload(games, false)
      if (signal.aborted) throw new LichessImportError('stopped')
    }
  } catch (error) {
    outcome.problem = problemOf(error)
    // Only a broken export leaves games that are still worth sending.
    if (outcome.problem !== 'connection_lost') chunk = []
  }
  controller.abort()

  // Finishing rates the games and updates the opening scores. Do it even if every game
  // was known: an earlier run may have saved them and then failed to finish.
  if (chunk.length > 0 || outcome.uploadAttempted || known.size > 0) {
    outcome.unfinished = true
    let lastProblem: LichessImportProblem | null = null
    // If an attempt fails, finish without the games. After that, the next import does it.
    for (const games of [chunk, []]) {
      if (isSignInProblem(outcome.problem)) break
      try {
        await upload(games, true)
        outcome.unfinished = false
        break
      } catch (error) {
        lastProblem = problemOf(error)
        if (isSignInProblem(lastProblem)) outcome.problem = lastProblem
        else if (games.length > 0) outcome.problem ??= lastProblem
      }
    }
    if (outcome.unfinished) outcome.problem ??= lastProblem
  }
  try {
    readTokenOf(account.userId)
  } catch (error) {
    outcome.problem = problemOf(error)
  }
  return outcome
}

const isSignInProblem = (problem: LichessImportProblem | null): boolean =>
  problem === 'signed_out' || problem === 'account_changed'
