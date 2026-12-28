import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../analytics/posthog', () => ({
  captureEvent: vi.fn(),
}))

import { captureEvent } from '../analytics/posthog'
import { AUTH_STORAGE_KEYS } from '../contexts/authStorage'
import {
  __resetAuthRenewalForTests,
  ApiError,
  fetchHistory,
  getNextOpponentMove,
  getStatsActivity,
  getStatsAchievements,
  renewAccessToken,
  uploadSessionMoves,
} from './api'

const SECOND = 1_000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR
const CREDENTIALS = JSON.stringify({ username: 'ghost_a', password: 'secret' })
const SESSION_ID = '7f3e4d2a-1b2c-4d5e-8f90-abcdef123456'

let store: Record<string, string> = {}
Object.defineProperty(window, 'localStorage', {
  value: {
    getItem: (key: string) => store[key] ?? null,
    setItem: (key: string, value: string) => {
      store[key] = value
    },
    removeItem: (key: string) => {
      delete store[key]
    },
  },
  writable: true,
})

let tokenSeq = 0
/** A distinct unsigned JWT per call. */
const makeToken = (expiresInMs: number, sub = '1'): string => {
  const payload = {
    sub,
    username: `user_${sub}`,
    is_anonymous: true,
    exp: Math.round((Date.now() + expiresInMs) / 1000),
    jti: tokenSeq++,
  }
  return `h.${btoa(JSON.stringify(payload))}.s`
}

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status })

const loggedIn = (token: string, userId = 1): Response =>
  json({ token, user_id: userId, username: `user_${userId}` })

const deferred = <T,>() => {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((r) => {
    resolve = r
  })
  return { promise, resolve }
}

type Handler = (init: RequestInit) => Response | Promise<Response>

/** Server doubles: every login, and every other API route. */
const login = vi.fn<Handler>()
const api = vi.fn<Handler>()

const never = (): Promise<Response> => new Promise(() => {})
const offline = (): Promise<Response> =>
  Promise.reject(new TypeError('Failed to fetch'))

/** Like the real fetch, reject with the signal's reason when it aborts. */
const fetchStub = (url: string, init: RequestInit): Promise<Response> =>
  new Promise((resolve, reject) => {
    const { signal } = init
    if (signal?.aborted) {
      reject(signal.reason)
      return
    }
    signal?.addEventListener('abort', () => reject(signal.reason))
    const handler = url.endsWith('/api/auth/login') ? login : api
    Promise.resolve(handler(init)).then(resolve, reject)
  })

const headersOf = (call: number): Record<string, string> =>
  api.mock.calls[call][0].headers as Record<string, string>
const bearerOf = (call: number): string =>
  headersOf(call).Authorization.replace('Bearer ', '')

const setToken = (token: string) => {
  store[AUTH_STORAGE_KEYS.token] = token
}
const storedToken = () => store[AUTH_STORAGE_KEYS.token]

/** Client events for the requests themselves, leaving out the logins. */
const requestEvents = () =>
  vi
    .mocked(captureEvent)
    .mock.calls.map(([, props]) => props as Record<string, unknown>)
    .filter((props) => props.route !== '/api/auth/login')
const loginEvents = () =>
  vi
    .mocked(captureEvent)
    .mock.calls.map(([, props]) => props as Record<string, unknown>)
    .filter((props) => props.route === '/api/auth/login')

const settle = (ms = 0) => vi.advanceTimersByTimeAsync(ms)
const outcomeOf = <T,>(promise: Promise<T>) =>
  promise.then(
    (value) => ({ value, error: undefined }),
    (error: unknown) => ({ value: undefined, error }),
  )

const expectUnavailable = (error: unknown) => {
  expect(error).toBeInstanceOf(ApiError)
  expect(error).toMatchObject({
    status: 0,
    code: 'auth_renewal_unavailable',
    retryable: true,
  })
}

beforeEach(() => {
  vi.useFakeTimers()
  // Fake timers do not drive AbortSignal.timeout; route it through setTimeout.
  vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms) => {
    const controller = new AbortController()
    setTimeout(
      () => controller.abort(new DOMException('timed out', 'TimeoutError')),
      ms,
    )
    return controller.signal
  })
  vi.stubGlobal('fetch', vi.fn(fetchStub))
  __resetAuthRenewalForTests()
  store = { [AUTH_STORAGE_KEYS.credentials]: CREDENTIALS }
  vi.mocked(captureEvent).mockClear()
  login.mockReset()
  api.mockReset().mockImplementation(() => json({ games: [] }))
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('a token that needs no renewal', () => {
  it.each([
    ['more than 24 h left', () => setToken(makeToken(DAY + MINUTE))],
    ['no token', () => {}],
    ['an undecodable token', () => setToken('not-a-jwt')],
  ])('sends the request as before with %s', async (_label, arrange) => {
    arrange()
    const before = storedToken()

    const request = fetchHistory()
    // Synchronously: no await was added in front of the fetch.
    expect(api).toHaveBeenCalledTimes(1)
    await request

    expect(headersOf(0).Authorization).toBe(before && `Bearer ${before}`)
    expect(login).not.toHaveBeenCalled()
  })
})

describe('a token in its last 24 h', () => {
  it.each([
    ['23 h', 23 * HOUR],
    ['61 s', 61 * SECOND],
  ])('with %s left, renews without holding up the request', async (_l, left) => {
    const oldToken = makeToken(left)
    const newToken = makeToken(7 * DAY)
    setToken(oldToken)
    const pending = deferred<Response>()
    login.mockReturnValue(pending.promise)

    await fetchHistory()
    expect(bearerOf(0)).toBe(oldToken)

    pending.resolve(loggedIn(newToken))
    await settle()
    expect(storedToken()).toBe(newToken)

    await fetchHistory()
    expect(bearerOf(1)).toBe(newToken)
    expect(login).toHaveBeenCalledTimes(1)
  })

  it('keeps sending requests while login is down, retrying it after 10 s', async () => {
    setToken(makeToken(HOUR))
    login.mockImplementation(offline)

    await fetchHistory()
    await settle(9 * SECOND)
    await fetchHistory()
    expect(login).toHaveBeenCalledTimes(1)

    await settle(2 * SECOND)
    await fetchHistory()
    expect(login).toHaveBeenCalledTimes(2)
    expect(api).toHaveBeenCalledTimes(3)
  })
})

describe('an expired token', () => {
  it.each([
    ['expired', -HOUR],
    ['59 s left', 59 * SECOND],
  ])('renews first, then sends the request intact (%s)', async (_l, left) => {
    setToken(makeToken(left))
    const newToken = makeToken(7 * DAY)
    login.mockImplementation(() => {
      expect(api).not.toHaveBeenCalled()
      return loggedIn(newToken)
    })

    await uploadSessionMoves(SESSION_ID, [], { uploadKind: 'revert' })

    expect(login).toHaveBeenCalledTimes(1)
    expect(api).toHaveBeenCalledTimes(1)
    expect(bearerOf(0)).toBe(newToken)
    expect(JSON.parse(api.mock.calls[0][0].body as string).moves).toEqual([])
    const [event] = requestEvents()
    expect(event.client_request_id).toEqual(expect.any(String))
    expect(headersOf(0)['X-Client-Request-ID']).toBe(event.client_request_id)
  })

  it('shares one login between concurrent requests', async () => {
    setToken(makeToken(-HOUR))
    const newToken = makeToken(7 * DAY)
    login.mockImplementation(() => loggedIn(newToken))

    await Promise.all([fetchHistory(), fetchHistory(), getStatsAchievements()])

    expect(login).toHaveBeenCalledTimes(1)
    expect([0, 1, 2].map(bearerOf)).toEqual([newToken, newToken, newToken])
  })

  it('sends the old token when login is refused, without a login per request', async () => {
    const oldToken = makeToken(-HOUR)
    setToken(oldToken)
    login.mockImplementation(() => json({ detail: 'Invalid credentials' }, 401))
    api.mockImplementation(() => json({ detail: 'Token has expired.' }, 401))

    const first = await outcomeOf(fetchHistory())
    await settle(4 * MINUTE)
    const second = await outcomeOf(fetchHistory())

    expect(first.error).toMatchObject({ status: 401 })
    expect(second.error).toMatchObject({ status: 401 })
    expect(bearerOf(0)).toBe(oldToken)
    expect(login).toHaveBeenCalledTimes(1)
    // Neither registers nor touches what is stored.
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(store[AUTH_STORAGE_KEYS.credentials]).toBe(CREDENTIALS)
    expect(storedToken()).toBe(oldToken)
  })

  it('does not store a token for a different account than the old one', async () => {
    const oldToken = makeToken(-HOUR, '1')
    setToken(oldToken)
    login.mockImplementation(() => loggedIn(makeToken(7 * DAY, '2'), 2))

    await fetchHistory()

    expect(storedToken()).toBe(oldToken)
    expect(bearerOf(0)).toBe(oldToken)
  })
})

describe('an expired token while login is unavailable', () => {
  it.each([
    ['a network error', offline],
    ['a 503', () => json({}, 503)],
    ['an unparseable body', () => new Response('<html>')],
  ])('fails retryably on %s, and recovers at once', async (_label, failure) => {
    setToken(makeToken(-HOUR))
    login.mockImplementationOnce(failure)

    const { error } = await outcomeOf(fetchHistory())

    expectUnavailable(error)
    expect(api).not.toHaveBeenCalled()
    expect(store[AUTH_STORAGE_KEYS.credentials]).toBe(CREDENTIALS)
    expect(requestEvents()).toEqual([
      expect.objectContaining({
        status: 0,
        ok: false,
        attempts: 1,
        error_kind: 'network',
      }),
    ])

    const newToken = makeToken(7 * DAY)
    login.mockImplementation(() => loggedIn(newToken))
    await fetchHistory()
    expect(bearerOf(0)).toBe(newToken)
  })

  it("uses the request's own retries", async () => {
    setToken(makeToken(-HOUR))
    const newToken = makeToken(7 * DAY)
    login.mockImplementationOnce(offline).mockImplementation(() => loggedIn(newToken))
    api.mockImplementation(() => json({ mode: 'engine' }))

    const move = getNextOpponentMove(SESSION_ID, 'fen')
    await settle(SECOND)

    await expect(move).resolves.toEqual({ mode: 'engine' })
    expect(login).toHaveBeenCalledTimes(2)
    expect(bearerOf(0)).toBe(newToken)
  })

  it('reports one event once those retries run out', async () => {
    setToken(makeToken(-HOUR))
    login.mockImplementation(offline)

    const move = outcomeOf(getNextOpponentMove(SESSION_ID, 'fen'))
    await settle(SECOND)

    expectUnavailable((await move).error)
    expect(login).toHaveBeenCalledTimes(3)
    expect(api).not.toHaveBeenCalled()
    expect(requestEvents()).toEqual([
      expect.objectContaining({ attempts: 3, error_kind: 'network' }),
    ])
  })

  it.each([
    ['uses a token renewed elsewhere during the backoff', '1', true],
    ["never uses another account's token on a retry", '2', false],
  ])('%s', async (_label, sub, usesStored) => {
    const oldToken = makeToken(-HOUR, '1')
    setToken(oldToken)
    login.mockImplementationOnce(offline)

    const move = getNextOpponentMove(SESSION_ID, 'fen')
    await settle(100)
    const otherToken = makeToken(7 * DAY, sub)
    setToken(otherToken)
    await settle(SECOND)
    await move

    expect(login).toHaveBeenCalledTimes(1)
    expect(bearerOf(0)).toBe(usesStored ? otherToken : oldToken)
  })

  it.each([
    ['never answers', never],
    [
      'stalls in the body',
      (init: RequestInit) =>
        new Response(
          new ReadableStream({
            start: (stream) =>
              init.signal!.addEventListener('abort', () =>
                stream.error(init.signal!.reason),
              ),
          }),
        ),
    ],
  ])('gives up after one login that %s', async (_label, hang) => {
    setToken(makeToken(-HOUR))
    login.mockImplementation(hang)

    const move = outcomeOf(getNextOpponentMove(SESSION_ID, 'fen'))
    await settle(14 * SECOND)
    expect(requestEvents()).toEqual([])
    await settle(2 * SECOND)

    expectUnavailable((await move).error)
    expect(login).toHaveBeenCalledTimes(1)
    expect(loginEvents()).toEqual([
      expect.objectContaining({ error_kind: 'timeout' }),
    ])
    expect(requestEvents()).toEqual([
      expect.objectContaining({ attempts: 1, error_kind: 'timeout' }),
    ])
  })
})

describe('credentials that change while login is pending', () => {
  it.each([
    ['a logout', null, null, false],
    ['a login as another user', '{"username":"b"}', '2', false],
    ['a claim of the same account', '{"username":"claimed"}', '1', true],
  ])('stores nothing after %s', async (_label, credentials, sub, usesStored) => {
    const oldToken = makeToken(-HOUR, '1')
    setToken(oldToken)
    const pending = deferred<Response>()
    login.mockReturnValue(pending.promise)

    const request = fetchHistory()
    delete store[AUTH_STORAGE_KEYS.credentials]
    delete store[AUTH_STORAGE_KEYS.token]
    if (credentials) store[AUTH_STORAGE_KEYS.credentials] = credentials
    if (sub) setToken(makeToken(7 * DAY, sub))
    const tokenAfterChange = storedToken()
    pending.resolve(loggedIn(makeToken(7 * DAY)))
    await request

    expect(storedToken()).toBe(tokenAfterChange)
    expect(bearerOf(0)).toBe(usesStored ? tokenAfterChange : oldToken)
  })
})

describe('a token replaced under the same credentials while login is pending', () => {
  it.each([
    ['fails', offline],
    ['is refused', () => json({ detail: 'Invalid credentials' }, 401)],
  ])('is used by the request when that login %s', async (_label, failure) => {
    setToken(makeToken(-HOUR))
    const pending = deferred<void>()
    login.mockImplementation(() => pending.promise.then(failure))

    const request = fetchHistory()
    const otherToken = makeToken(7 * DAY)
    setToken(otherToken)
    pending.resolve()
    await request

    expect(bearerOf(0)).toBe(otherToken)
    expect(storedToken()).toBe(otherToken)
    expect(login).toHaveBeenCalledTimes(1)
  })
})

describe("the request's own signal", () => {
  it('counts the wait against a deadline and reports a timeout', async () => {
    setToken(makeToken(-HOUR))
    login.mockImplementation(never)

    const request = outcomeOf(getStatsActivity())
    await settle(5 * SECOND)

    expect((await request).error).toMatchObject({ name: 'TimeoutError' })
    expect(api).not.toHaveBeenCalled()
    expect(requestEvents()).toEqual([
      expect.objectContaining({ error_kind: 'timeout' }),
    ])
  })

  it('stops waiting on a cancellation and reports nothing', async () => {
    setToken(makeToken(-HOUR))
    login.mockImplementation(never)
    const controller = new AbortController()

    const request = outcomeOf(
      uploadSessionMoves(SESSION_ID, [], {
        uploadKind: 'incremental',
        signal: controller.signal,
      }),
    )
    await settle()
    controller.abort()

    expect((await request).error).toMatchObject({ name: 'AbortError' })
    expect(api).not.toHaveBeenCalled()
    expect(requestEvents()).toEqual([])
  })
})

describe('a wrong local clock', () => {
  it('logs in once per 5 min when new tokens look expired, until the clock is fixed', async () => {
    // The clock is days fast, so even a token just issued looks expired.
    const issued = makeToken(-DAY)
    setToken(makeToken(-2 * DAY))
    login.mockImplementation(() => loggedIn(issued))

    await fetchHistory()
    await fetchHistory()
    await settle(4 * MINUTE)
    await fetchHistory()
    expect(login).toHaveBeenCalledTimes(1)
    expect([0, 1, 2].map(bearerOf)).toEqual([issued, issued, issued])

    await settle(2 * MINUTE)
    await fetchHistory()
    expect(login).toHaveBeenCalledTimes(2)

    // Set back: the same token now has about 12 h left, and the time saved with
    // the last login lies in the future.
    vi.setSystemTime(Date.now() - 1.5 * DAY)
    await fetchHistory()
    expect(login).toHaveBeenCalledTimes(3)
  })
})

describe('renewAccessToken', () => {
  it('ignores the throttle that requests observe', async () => {
    setToken(makeToken(-HOUR))
    login.mockImplementation(() => json({}, 401))
    await fetchHistory()

    await expect(renewAccessToken()).resolves.toEqual({ status: 'rejected' })
    expect(login).toHaveBeenCalledTimes(2)
  })
})
