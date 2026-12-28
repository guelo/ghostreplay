import { useEffect } from 'react'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, act, cleanup } from '@testing-library/react'
import { renderHook } from '@testing-library/react'
import { AuthProvider } from './AuthContext'
import { useAuth } from './useAuth'
import { captureFirstTouchSource } from '../utils/firstTouchSource'
import { identifyUser, resetAnalytics } from '../analytics/posthog'
import { __resetAuthRenewalForTests, fetchHistory } from '../utils/api'

// Mock the analytics module so identity transitions are observable and never
// touch the real PostHog singleton / network.
vi.mock('../analytics/posthog', () => ({
  initAnalytics: vi.fn(),
  identifyUser: vi.fn(),
  resetAnalytics: vi.fn(),
  // The real api.ts (loaded for resolveApiEndpointBaseUrl/reportApiRequest)
  // imports captureEvent, so the mock must provide it or the auth fetch
  // wrapper throws on undefined.
  captureEvent: vi.fn(),
  isAnalyticsEnabled: vi.fn(() => false),
  posthog: { identify: vi.fn(), reset: vi.fn(), capture: vi.fn() },
}))

/**
 * Build a fake JWT with the given payload (no real signature).
 */
function makeJwt(payload: Record<string, unknown>): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }))
  const body = btoa(JSON.stringify(payload))
  return `${header}.${body}.fake-signature`
}

const mockAuthResponse = {
  token: 'mock-jwt-token',
  user_id: 123,
  username: 'ghost_abc12345',
}

// Persistent mock storage that survives test lifecycle
let mockLocalStorage: Record<string, string> = {}

const localStorageMock = {
  getItem: (key: string) => mockLocalStorage[key] ?? null,
  setItem: (key: string, value: string) => {
    mockLocalStorage[key] = value
  },
  removeItem: (key: string) => {
    delete mockLocalStorage[key]
  },
  clear: () => {
    mockLocalStorage = {}
  },
  length: 0,
  key: () => null,
}

Object.defineProperty(window, 'localStorage', {
  value: localStorageMock,
  writable: true,
})

describe('AuthContext', () => {
  let mockFetch: ReturnType<typeof vi.fn>

  beforeEach(() => {
    mockLocalStorage = {}
    __resetAuthRenewalForTests()
    mockFetch = vi.fn()
    globalThis.fetch = mockFetch as unknown as typeof fetch
  })

  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  describe('auto-registration', () => {
    it('registers new anonymous user when no credentials exist', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      expect(screen.getByTestId('loading')).toHaveTextContent('true')

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/auth/register'),
        expect.objectContaining({
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
        })
      )

      expect(screen.getByTestId('user-id')).toHaveTextContent('123')
      expect(screen.getByTestId('is-anonymous')).toHaveTextContent('true')
      expect(mockLocalStorage['ghost_replay_credentials']).toBeDefined()
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe('mock-jwt-token')
    })

    describe('while the service worker may still reload the page', () => {
      beforeEach(() => {
        vi.useFakeTimers()
        mockFetch.mockResolvedValue({
          ok: true,
          json: () => Promise.resolve(mockAuthResponse),
        })
      })

      afterEach(() => {
        vi.useRealTimers()
        delete window.isolationReloadRuledOut
      })

      it('registers only once the reload is ruled out', async () => {
        let ruleOut = () => {}
        window.isolationReloadRuledOut = new Promise((resolve) => {
          ruleOut = resolve
        })
        const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

        await act(() => vi.advanceTimersByTimeAsync(5_000))
        expect(mockFetch).not.toHaveBeenCalled()

        ruleOut()
        await act(() => vi.advanceTimersByTimeAsync(0))
        expect(mockFetch).toHaveBeenCalledTimes(1)
        expect(result.current.user?.id).toBe(123)
      })

      it('registers no account when the user logs in during the wait', async () => {
        window.isolationReloadRuledOut = new Promise(() => {})
        const token = makeJwt({
          sub: '456',
          username: 'player',
          is_anonymous: false,
          exp: Math.floor(Date.now() / 1000) + 3600,
        })
        mockFetch.mockResolvedValue({
          ok: true,
          json: () => Promise.resolve({ token, user_id: 456, username: 'player' }),
        })
        const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

        await act(() => result.current.login('player', 'secret-pass'))
        await act(() => vi.advanceTimersByTimeAsync(10_000))

        expect(mockFetch.mock.calls.map(([url]) => String(url))).toEqual([
          expect.stringContaining('/api/auth/login'),
        ])
        expect(result.current.user).toEqual({
          id: 456,
          username: 'player',
          isAnonymous: false,
        })
        expect(result.current.isLoading).toBe(false)
      })

      it('registers after 10 s if the service worker never decides', async () => {
        window.isolationReloadRuledOut = new Promise(() => {})
        const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

        await act(() => vi.advanceTimersByTimeAsync(10_000))
        expect(mockFetch).toHaveBeenCalledTimes(1)
        expect(result.current.user?.id).toBe(123)
      })
    })
  })

  describe('first-touch source', () => {
    const registerBodies = () =>
      mockFetch.mock.calls
        .filter(([url]) => String(url).includes('/api/auth/register'))
        .map(([, init]) => JSON.parse(init.body as string))

    const boot = async () => {
      captureFirstTouchSource()
      const view = renderHook(() => useAuth(), { wrapper: AuthProvider })
      await waitFor(() => expect(view.result.current.isLoading).toBe(false))
      return view
    }

    const registerSucceeds = () =>
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

    afterEach(() => window.history.replaceState(null, '', '/'))

    it('sends the landing link source once, not for the account made on logout', async () => {
      window.history.replaceState(null, '', '/?utm_source=club')
      registerSucceeds()

      const { result } = await boot()
      act(() => result.current.logout())
      await waitFor(() => expect(registerBodies()).toHaveLength(2))

      expect(registerBodies()[0].first_touch_source).toBe('club')
      expect(registerBodies()[1]).not.toHaveProperty('first_touch_source')
    })

    it('sends no source for an untracked visit', async () => {
      registerSucceeds()
      await boot()
      expect(registerBodies()).toHaveLength(1)
      expect(registerBodies()[0]).not.toHaveProperty('first_touch_source')
    })

    it('keeps the first source when registration fails and a later link differs', async () => {
      window.history.replaceState(null, '', '/?utm_source=club')
      mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      const first = await boot()
      first.unmount()

      window.history.replaceState(null, '', '/?utm_source=creator')
      registerSucceeds()
      await boot()

      expect(registerBodies()[1].first_touch_source).toBe('club')
    })

    it('does not credit a link to the account that replaces a logged-out one', async () => {
      registerSucceeds()
      const first = await boot()
      mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      act(() => first.result.current.logout())
      await waitFor(() => expect(first.result.current.user).toBeNull())
      first.unmount()

      window.history.replaceState(null, '', '/?utm_source=club')
      await boot()

      expect(registerBodies()).toHaveLength(3)
      expect(registerBodies()[2]).not.toHaveProperty('first_touch_source')
    })

    it('sends a pending source when logout creates the first account', async () => {
      window.history.replaceState(null, '', '/?utm_source=club')
      mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      const { result } = await boot()

      registerSucceeds()
      act(() => result.current.logout())
      await waitFor(() => expect(result.current.user).not.toBeNull())
      act(() => result.current.logout())
      await waitFor(() => expect(registerBodies()).toHaveLength(3))

      expect(registerBodies()[1].first_touch_source).toBe('club')
      expect(registerBodies()[2]).not.toHaveProperty('first_touch_source')
    })

    it('does not credit a link to a returning player whose credentials were rejected', async () => {
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_invalid',
        password: 'invalid-password-12345678',
      })
      mockFetch
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
          json: () => Promise.resolve({ detail: 'Invalid credentials' }),
        })
        .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      const first = await boot()
      first.unmount()

      window.history.replaceState(null, '', '/?utm_source=club')
      registerSucceeds()
      await boot()

      expect(registerBodies()).toHaveLength(2)
      expect(registerBodies()[1]).not.toHaveProperty('first_touch_source')
    })

    it('ignores a link opened by a browser that already has an identity', async () => {
      window.history.replaceState(null, '', '/?utm_source=club')
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_invalid',
        password: 'invalid-password-12345678',
      })
      mockFetch
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
          json: () => Promise.resolve({ detail: 'Invalid credentials' }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: () => Promise.resolve(mockAuthResponse),
        })

      await boot()

      expect(registerBodies()).toHaveLength(1)
      expect(registerBodies()[0]).not.toHaveProperty('first_touch_source')
    })
  })

  describe('auto-login', () => {
    it('logs in with stored credentials on mount', async () => {
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_existing',
        password: 'existing-password-12345678',
      })

      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/auth/login'),
        expect.objectContaining({ method: 'POST' })
      )

      expect(screen.getByTestId('user-id')).toHaveTextContent('123')
    })

    it('ignores a token under the pre-rotation key and logs in again', async () => {
      const newToken = makeJwt({
        sub: '42',
        username: 'ghost_existing',
        is_anonymous: true,
        exp: Math.floor(Date.now() / 1000) + 3600,
      })
      mockLocalStorage['ghost_replay_token'] = makeJwt({
        sub: '42',
        username: 'ghost_existing',
        is_anonymous: true,
        exp: Math.floor(Date.now() / 1000) + 7200,
      })
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_existing',
        password: 'existing-password-12345678',
      })

      mockFetch.mockResolvedValue({
        ok: true,
        json: () =>
          Promise.resolve({ token: newToken, user_id: 42, username: 'ghost_existing' }),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      // One call, to login: a register would have made a new account.
      expect(mockFetch).toHaveBeenCalledTimes(1)
      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/auth/login'),
        expect.objectContaining({ method: 'POST' })
      )
      expect(screen.getByTestId('user-id')).toHaveTextContent('42')
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe(newToken)
    })

    it('keeps credentials on transient server error', async () => {
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_existing',
        password: 'existing-password-12345678',
      })

      mockFetch.mockResolvedValueOnce({
        ok: false,
        status: 500,
        json: () => Promise.resolve({ detail: 'Internal server error' }),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      // Should NOT have called register — credentials are preserved
      expect(mockFetch).toHaveBeenCalledTimes(1)
      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/auth/login'),
        expect.any(Object)
      )
      // Credentials should still be in localStorage
      expect(mockLocalStorage['ghost_replay_credentials']).toBeDefined()
      expect(screen.getByTestId('error')).toHaveTextContent('Internal server error')
    })

    it('keeps credentials on network error', async () => {
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_existing',
        password: 'existing-password-12345678',
      })

      mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).toHaveBeenCalledTimes(1)
      expect(mockLocalStorage['ghost_replay_credentials']).toBeDefined()
      expect(screen.getByTestId('error')).toHaveTextContent('Failed to fetch')
    })

    it('re-registers when stored credentials are invalid', async () => {
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'ghost_invalid',
        password: 'invalid-password-12345678',
      })

      mockFetch
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
          json: () => Promise.resolve({ detail: 'Invalid credentials' }),
        })
        .mockResolvedValueOnce({
          ok: true,
          json: () => Promise.resolve(mockAuthResponse),
        })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).toHaveBeenCalledTimes(2)
      expect(mockFetch).toHaveBeenNthCalledWith(
        1,
        expect.stringContaining('/api/auth/login'),
        expect.any(Object)
      )
      expect(mockFetch).toHaveBeenNthCalledWith(
        2,
        expect.stringContaining('/api/auth/register'),
        expect.any(Object)
      )
    })

    it.each([
      ['empty', ''],
      ['broken JSON', '{"username":'],
      ['null', 'null'],
    ])(
      'replaces unreadable stored credentials (%s) with a new account',
      async (_name, stored) => {
        mockLocalStorage['ghost_replay_credentials'] = stored
        mockFetch.mockResolvedValue({
          ok: true,
          json: () => Promise.resolve(mockAuthResponse),
        })

        const { result } = renderHook(() => useAuth(), {
          wrapper: AuthProvider,
        })
        await waitFor(() => expect(result.current.isLoading).toBe(false))

        expect(result.current.user?.id).toBe(123)
        expect(mockLocalStorage['ghost_replay_token_v2']).toBe('mock-jwt-token')
        expect(
          JSON.parse(mockLocalStorage['ghost_replay_credentials']),
        ).toMatchObject({ username: expect.any(String) })
      },
    )
  })

  describe('token restoration', () => {
    it('restores claimed user from stored JWT without API call', async () => {
      const token = makeJwt({
        sub: '456',
        username: 'claimed_user',
        is_anonymous: false,
        exp: Math.floor(Date.now() / 1000) + 3600,
      })
      mockLocalStorage['ghost_replay_token_v2'] = token

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).not.toHaveBeenCalled()
      expect(screen.getByTestId('user-id')).toHaveTextContent('456')
      expect(screen.getByTestId('username')).toHaveTextContent('claimed_user')
      expect(screen.getByTestId('is-anonymous')).toHaveTextContent('false')
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe(token)
    })

    it('restores anonymous user from stored JWT without API call', async () => {
      const token = makeJwt({
        sub: '123',
        username: 'ghost_abc12345',
        is_anonymous: true,
        exp: Math.floor(Date.now() / 1000) + 3600,
      })
      mockLocalStorage['ghost_replay_token_v2'] = token

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(mockFetch).not.toHaveBeenCalled()
      expect(screen.getByTestId('user-id')).toHaveTextContent('123')
      expect(screen.getByTestId('is-anonymous')).toHaveTextContent('true')
    })

    it('falls through to credentials when token is expired', async () => {
      const expiredToken = makeJwt({
        sub: '456',
        username: 'claimed_user',
        is_anonymous: false,
        exp: Math.floor(Date.now() / 1000) - 60,
      })
      mockLocalStorage['ghost_replay_token_v2'] = expiredToken
      mockLocalStorage['ghost_replay_credentials'] = JSON.stringify({
        username: 'claimed_user',
        password: 'my-secure-password-123',
      })

      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      // Should have fallen through to credential-based login
      expect(mockFetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/auth/login'),
        expect.objectContaining({ method: 'POST' })
      )
      // Expired token should have been cleared
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe('mock-jwt-token')
    })
  })

  describe('token renewal', () => {
    const TOKEN = 'ghost_replay_token_v2'
    const CREDENTIALS = 'ghost_replay_credentials'
    const HOUR = 3600
    const WEEK = 7 * 24 * HOUR

    /** `expiresIn` is in seconds, against the local clock. */
    const tokenFor = (id: number, expiresIn: number, isAnonymous = true) =>
      makeJwt({
        sub: String(id),
        username: `user_${id}`,
        is_anonymous: isAnonymous,
        exp: Math.floor(Date.now() / 1000) + expiresIn,
      })

    const respond = (body: unknown, status = 200) =>
      Promise.resolve(new Response(JSON.stringify(body), { status }))
    const loggedIn = (id: number, token: string) =>
      respond({ token, user_id: id, username: `user_${id}` })

    const login = vi.fn<() => Promise<Response>>()
    const claim = vi.fn<(init: RequestInit) => Promise<Response>>()
    const register = vi.fn<() => Promise<Response>>()

    const storeSession = (token: string) => {
      mockLocalStorage[TOKEN] = token
      mockLocalStorage[CREDENTIALS] = JSON.stringify({
        username: 'user_1',
        password: 'secret-1',
      })
    }

    const mount = () => renderHook(() => useAuth(), { wrapper: AuthProvider })
    const boot = async () => {
      const view = mount()
      await waitFor(() => expect(view.result.current.isLoading).toBe(false))
      return view
    }
    /** Any request a page makes. */
    const request = () => act(async () => void (await fetchHistory()))

    beforeEach(() => {
      login.mockReset()
      claim.mockReset()
      register.mockReset()
      mockFetch.mockImplementation((url: string, init: RequestInit) => {
        if (url.endsWith('/api/auth/login')) return login()
        if (url.endsWith('/api/auth/claim')) return claim(init)
        if (url.endsWith('/api/auth/register')) return register()
        return respond({ games: [] })
      })
    })

    // A claimed account and a ghost, on a right and a days-fast clock. The
    // response itself never says which kind of account it is.
    it.each([
      ['a ghost', true, WEEK],
      ['a claimed account', false, WEEK],
      ['a ghost on a fast clock', true, -HOUR],
      ['a claimed account on a fast clock', false, -HOUR],
    ])(
      'shows %s once a later request renews the token login could not',
      async (_label, isAnonymous, newExpiry) => {
        storeSession(tokenFor(1, -2 * HOUR, isAnonymous))
        login.mockRejectedValueOnce(new TypeError('Failed to fetch'))
        const { result } = await boot()
        expect(result.current.user).toBeNull()
        expect(result.current.error).toBe('Failed to fetch')

        login.mockImplementation(() =>
          loggedIn(1, tokenFor(1, newExpiry, isAnonymous)),
        )
        await request()

        expect(result.current.user).toEqual({
          id: 1,
          username: 'user_1',
          isAnonymous,
        })
        expect(result.current.error).toBeNull()
        expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('1', {
          username: 'user_1',
          is_anonymous: isAnonymous,
        })
      },
    )

    it('shows a claimed account as claimed when its new token looks expired', async () => {
      storeSession(tokenFor(1, -2 * HOUR, false))
      login.mockImplementation(() => loggedIn(1, tokenFor(1, -HOUR, false)))

      const { result } = await boot()

      expect(result.current.user?.isAnonymous).toBe(false)
    })

    describe('after login was unavailable on load', () => {
      const bootWithoutLogin = async () => {
        storeSession(tokenFor(1, -HOUR))
        login.mockRejectedValueOnce(new TypeError('Failed to fetch'))
        return boot()
      }
      /** Expire what is stored, so that the next request renews it. */
      const renewStoredTokenAs = async (id: number) => {
        mockLocalStorage[TOKEN] = tokenFor(id, -HOUR)
        login.mockImplementation(() => loggedIn(id, tokenFor(id, WEEK)))
        await request()
      }

      it('a renewal does not replace the user a login set', async () => {
        const { result } = await bootWithoutLogin()
        login.mockImplementation(() => loggedIn(2, tokenFor(2, WEEK, false)))
        await act(() => result.current.login('user_2', 'secret-2'))
        const user = result.current.user
        expect(user?.id).toBe(2)

        await renewStoredTokenAs(2)

        expect(result.current.user).toBe(user)
      })

      it('a renewal does not replace the user a logout set', async () => {
        const { result } = await bootWithoutLogin()
        register.mockImplementation(() => loggedIn(3, tokenFor(3, WEEK)))
        act(() => result.current.logout())
        await waitFor(() => expect(result.current.user?.id).toBe(3))
        const user = result.current.user

        await renewStoredTokenAs(3)

        expect(result.current.user).toBe(user)
      })

      it('a failed login still lets a renewal restore the user', async () => {
        const { result } = await bootWithoutLogin()
        login.mockImplementationOnce(() => respond({ detail: 'Nope' }, 401))
        await act(async () => {
          await result.current.login('user_2', 'wrong').catch(() => {})
        })
        expect(result.current.user).toBeNull()

        await renewStoredTokenAs(1)

        expect(result.current.user?.id).toBe(1)
      })
    })

    it('shares one login between a child request and the page load', async () => {
      storeSession(tokenFor(1, -HOUR))
      login.mockImplementation(() => loggedIn(1, tokenFor(1, WEEK)))
      const Child = () => {
        useEffect(() => void fetchHistory(), [])
        return <TestConsumer />
      }

      render(
        <AuthProvider>
          <Child />
        </AuthProvider>,
      )

      await waitFor(() =>
        expect(screen.getByTestId('user-id')).toHaveTextContent('1'),
      )
      expect(login).toHaveBeenCalledTimes(1)
    })

    it('restores the account another tab signed in to during the page load', async () => {
      storeSession(tokenFor(1, -HOUR))
      let finishLogin!: (response: Response) => void
      login.mockReturnValue(
        new Promise((resolve) => {
          finishLogin = resolve
        }),
      )
      const { result } = mount()
      const otherToken = tokenFor(2, WEEK, false)
      mockLocalStorage[TOKEN] = otherToken
      mockLocalStorage[CREDENTIALS] = JSON.stringify({ username: 'user_2' })

      finishLogin(await loggedIn(1, tokenFor(1, WEEK)))
      await waitFor(() => expect(result.current.isLoading).toBe(false))

      expect(result.current.user).toEqual({
        id: 2,
        username: 'user_2',
        isAnonymous: false,
      })
      expect(mockLocalStorage[TOKEN]).toBe(otherToken)
      expect(register).not.toHaveBeenCalled()
    })

    describe('when the page-load login fails after the token was replaced', () => {
      const failures: [string, () => Promise<Response>][] = [
        ['fails', () => Promise.reject(new TypeError('Failed to fetch'))],
        ['is refused', () => respond({ detail: 'Invalid credentials' }, 401)],
      ]
      /** Mount with a login that stays pending until `failLogin()`. */
      const mountWithPendingLogin = (failure: () => Promise<Response>) => {
        storeSession(tokenFor(1, -HOUR))
        let failLogin!: () => void
        const pending = new Promise<void>((resolve) => {
          failLogin = resolve
        })
        login.mockImplementationOnce(() => pending.then(failure))
        return { ...mount(), failLogin }
      }

      it.each(failures)(
        'shows the user another tab renewed the token for (login %s)',
        async (_label, failure) => {
          const { result, failLogin } = mountWithPendingLogin(failure)
          mockLocalStorage[TOKEN] = tokenFor(1, WEEK)
          const stored = { ...mockLocalStorage }

          failLogin()
          await waitFor(() => expect(result.current.isLoading).toBe(false))

          expect(result.current.user?.id).toBe(1)
          expect(result.current.error).toBeNull()
          expect(mockLocalStorage).toEqual(stored)
          expect(register).not.toHaveBeenCalled()
        },
      )

      it.each(failures)(
        'keeps the user who signed in by hand meanwhile (login %s)',
        async (_label, failure) => {
          const { result, failLogin } = mountWithPendingLogin(failure)
          login.mockImplementation(() => loggedIn(1, tokenFor(1, WEEK, false)))
          await act(() => result.current.login('user_1', 'secret-1'))
          const stored = { ...mockLocalStorage }

          await act(async () => {
            failLogin()
            await new Promise((resolve) => setTimeout(resolve))
          })

          expect(result.current.user).toEqual({
            id: 1,
            username: 'user_1',
            isAnonymous: false,
          })
          expect(result.current.error).toBeNull()
          expect(mockLocalStorage).toEqual(stored)
          expect(register).not.toHaveBeenCalled()
        },
      )
    })

    it("adopts the credentials' account when the expired token has another", async () => {
      storeSession(tokenFor(2, -HOUR))
      const token = tokenFor(1, WEEK)
      login.mockImplementation(() => loggedIn(1, token))

      const { result } = await boot()

      expect(result.current.user?.id).toBe(1)
      expect(mockLocalStorage[TOKEN]).toBe(token)
    })

    it('restores a token whose base64url payload contains "-"', async () => {
      const payload = {
        sub: '1',
        username: '\u00e9~x',
        is_anonymous: false,
        exp: Math.floor(Date.now() / 1000) + WEEK,
      }
      // As PyJWT writes it: ASCII-escaped, compact, unpadded base64url.
      const body = btoa(JSON.stringify(payload).replace('\u00e9', '\\u00e9'))
        .replace(/\+/g, '-')
        .replace(/\//g, '_')
        .replace(/=/g, '')
      expect(body).toContain('-')
      storeSession(`h.${body}.s`)

      const { result } = await boot()

      expect(result.current.user?.username).toBe('\u00e9~x')
      expect(mockFetch).not.toHaveBeenCalled()
    })

    it('renews an expired token before claiming', async () => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      mockLocalStorage[TOKEN] = tokenFor(1, -HOUR)
      const newToken = tokenFor(1, WEEK)
      login.mockImplementation(() => loggedIn(1, newToken))
      claim.mockImplementation(() => loggedIn(1, tokenFor(1, WEEK, false)))

      await act(() => result.current.claimAccount('claimed', 'secret-2'))

      expect(claim.mock.calls[0][0].headers).toMatchObject({
        Authorization: `Bearer ${newToken}`,
      })
      expect(result.current.user?.isAnonymous).toBe(false)
    })

    it('does not claim while the expired token cannot be renewed', async () => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      mockLocalStorage[TOKEN] = tokenFor(1, -HOUR)
      login.mockRejectedValue(new TypeError('Failed to fetch'))

      await act(async () => {
        await expect(
          result.current.claimAccount('claimed', 'secret-2'),
        ).rejects.toThrow('Failed to fetch')
      })

      expect(claim).not.toHaveBeenCalled()
      expect(result.current.error).toBe('Failed to fetch')
      expect(result.current.isLoading).toBe(false)
    })

    it('claims with a new token when the server refuses the stored one', async () => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      const newToken = tokenFor(1, 2 * WEEK)
      login.mockImplementation(() => loggedIn(1, newToken))
      claim
        .mockImplementationOnce(() => respond({ detail: 'Invalid or expired token' }, 401))
        .mockImplementation(() => loggedIn(1, tokenFor(1, WEEK, false)))

      await act(() => result.current.claimAccount('claimed', 'secret-2'))

      expect(claim).toHaveBeenCalledTimes(2)
      expect(claim.mock.calls[1][0].headers).toMatchObject({
        Authorization: `Bearer ${newToken}`,
      })
      expect(result.current.user?.isAnonymous).toBe(false)
    })

    it.each([
      ['is refused', () => respond({ detail: 'Nope' }, 401), 'Invalid or expired token'],
      ['is unavailable', () => Promise.reject(new TypeError('Failed to fetch')), 'Failed to fetch'],
    ])('claims once and keeps the account when that login %s', async (_l, answer, message) => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      const before = { ...mockLocalStorage }
      login.mockImplementation(answer)
      claim.mockImplementation(() => respond({ detail: 'Invalid or expired token' }, 401))

      await act(async () => {
        await expect(
          result.current.claimAccount('claimed', 'secret-2'),
        ).rejects.toThrow(message)
      })

      expect(claim).toHaveBeenCalledTimes(1)
      expect(mockLocalStorage).toEqual(before)
      expect(result.current.user?.id).toBe(1)
    })

    it('does not claim again after another tab switched accounts', async () => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      claim.mockImplementation(() => {
        storeSession(tokenFor(2, WEEK))
        return respond({ detail: 'Invalid or expired token' }, 401)
      })

      await act(async () => {
        await expect(
          result.current.claimAccount('claimed', 'secret-2'),
        ).rejects.toThrow(/different account/)
      })

      expect(claim).toHaveBeenCalledTimes(1)
      expect(login).not.toHaveBeenCalled()
    })

    it("refuses to claim another tab's account", async () => {
      storeSession(tokenFor(1, WEEK))
      const { result } = await boot()
      storeSession(tokenFor(2, WEEK))
      const before = { ...mockLocalStorage }

      await act(async () => {
        await expect(
          result.current.claimAccount('claimed', 'secret-2'),
        ).rejects.toThrow(/different account/)
      })

      expect(claim).not.toHaveBeenCalled()
      expect(result.current.error).toMatch(/different account/)
      expect(mockLocalStorage).toEqual(before)
    })

    describe('account changes', () => {
      /** What this tab gets when another one has written to storage. */
      const storageEvent = (key: string | null) =>
        act(() => {
          window.dispatchEvent(new StorageEvent('storage', { key }))
        })
      /** Same order as `logout`: the old token outlives the first event. */
      const logOutElsewhere = () => {
        delete mockLocalStorage[CREDENTIALS]
        storageEvent(CREDENTIALS)
        delete mockLocalStorage[TOKEN]
        storageEvent(TOKEN)
      }
      const signInElsewhere = (id: number) => {
        mockLocalStorage[CREDENTIALS] = JSON.stringify({
          username: `user_${id}`,
          password: `secret-${id}`,
        })
        storageEvent(CREDENTIALS)
        mockLocalStorage[TOKEN] = tokenFor(id, WEEK)
        storageEvent(TOKEN)
      }
      const bootAs1 = async () => {
        storeSession(tokenFor(1, WEEK))
        const view = await boot()
        vi.mocked(identifyUser).mockClear()
        vi.mocked(resetAnalytics).mockClear()
        return view
      }
      const deferred = <T,>() => {
        let resolve!: (value: T) => void
        let reject!: (error: unknown) => void
        const promise = new Promise<T>((res, rej) => {
          resolve = res
          reject = rej
        })
        return { promise, resolve, reject }
      }

      afterEach(() => vi.useRealTimers())

      it('logout clears the user before the registration answers', async () => {
        const { result } = await bootAs1()
        const registration = deferred<Response>()
        register.mockReturnValue(registration.promise)

        act(() => result.current.logout())

        expect(result.current.user).toBeNull()
        expect(result.current.isLoading).toBe(true)

        registration.resolve(await loggedIn(2, tokenFor(2, WEEK)))
        await waitFor(() => expect(result.current.user?.id).toBe(2))
        expect(result.current.isLoading).toBe(false)
      })

      it('logout leaves no user when the registration fails', async () => {
        const { result } = await bootAs1()
        register.mockRejectedValue(new TypeError('Failed to fetch'))

        act(() => result.current.logout())
        await waitFor(() => expect(result.current.isLoading).toBe(false))

        expect(result.current.user).toBeNull()
        expect(mockLocalStorage).not.toHaveProperty(TOKEN)
      })

      it.each([
        ['answers', () => loggedIn(3, tokenFor(3, WEEK))],
        ['fails', () => Promise.reject(new TypeError('Failed to fetch'))],
      ])('keeps a login made before the replacement registration %s', async (_l, answer) => {
        const { result } = await bootAs1()
        const registration = deferred<void>()
        register.mockImplementation(() => registration.promise.then(answer))
        login.mockImplementation(() => loggedIn(2, tokenFor(2, WEEK, false)))

        act(() => result.current.logout())
        await act(() => result.current.login('user_2', 'secret-2'))
        const stored = { ...mockLocalStorage }
        await act(async () => registration.resolve())

        expect(result.current.user?.id).toBe(2)
        expect(result.current.isLoading).toBe(false)
        expect(mockLocalStorage).toEqual(stored)
      })

      it('follows a logout in another tab to its replacement account', async () => {
        const { result } = await bootAs1()

        logOutElsewhere()
        expect(result.current.user).toBeNull()
        expect(result.current.isLoading).toBe(true)
        expect(vi.mocked(resetAnalytics)).toHaveBeenCalledTimes(1)

        signInElsewhere(2)
        expect(result.current.user?.id).toBe(2)
        expect(result.current.isLoading).toBe(false)
        expect(vi.mocked(resetAnalytics)).toHaveBeenCalledTimes(1)
        expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('2', {
          username: 'user_2',
          is_anonymous: true,
        })
        expect(register).not.toHaveBeenCalled()
      })

      it('stops waiting after 10 s but still takes over a later account', async () => {
        const { result } = await bootAs1()
        vi.useFakeTimers()

        logOutElsewhere()
        act(() => void vi.advanceTimersByTime(9_900))
        expect(result.current.isLoading).toBe(true)
        act(() => void vi.advanceTimersByTime(200))
        expect(result.current.isLoading).toBe(false)
        expect(result.current.user).toBeNull()

        signInElsewhere(2)
        expect(result.current.user?.id).toBe(2)
        expect(register).not.toHaveBeenCalled()
      })

      it('takes over an account another tab signed in to', async () => {
        const { result } = await bootAs1()

        signInElsewhere(2)

        expect(result.current.user?.id).toBe(2)
        expect(vi.mocked(resetAnalytics)).toHaveBeenCalledTimes(1)
        expect(vi.mocked(identifyUser)).toHaveBeenCalledTimes(1)
      })

      it('takes over an account when this tab has none', async () => {
        storeSession(tokenFor(1, -HOUR))
        login.mockRejectedValue(new TypeError('Failed to fetch'))
        const { result } = await boot()
        expect(result.current.user).toBeNull()

        // Another tab's login went through.
        mockLocalStorage[TOKEN] = tokenFor(1, WEEK)
        storageEvent(TOKEN)

        expect(result.current.user?.id).toBe(1)
        expect(result.current.error).toBeNull()
      })

      it('catches up on a missed change when the user returns to the tab', async () => {
        const { result } = await bootAs1()
        mockLocalStorage[TOKEN] = tokenFor(2, WEEK)
        expect(result.current.user?.id).toBe(1)

        act(() => void window.dispatchEvent(new Event('focus')))

        expect(result.current.user?.id).toBe(2)
      })

      it.each([
        ['the token goes but the credentials stay', () => delete mockLocalStorage[TOKEN]],
        ['the same user gets a new token', () => {
          mockLocalStorage[TOKEN] = tokenFor(1, 2 * WEEK, false)
        }],
      ])('changes nothing when %s', async (_label, change) => {
        const { result } = await bootAs1()
        const user = result.current.user

        change()
        storageEvent(TOKEN)

        expect(result.current.user).toBe(user)
        expect(result.current.isLoading).toBe(false)
        expect(vi.mocked(resetAnalytics)).not.toHaveBeenCalled()
        expect(vi.mocked(identifyUser)).not.toHaveBeenCalled()
      })
    })
  })

  describe('login', () => {
    it('updates state and stores credentials on successful login', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      const { result } = renderHook(() => useAuth(), {
        wrapper: AuthProvider,
      })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })

      const loginResponse = {
        token: 'new-token',
        user_id: 456,
        username: 'claimed_user',
      }
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(loginResponse),
      })

      await act(async () => {
        await result.current.login('claimed_user', 'my-secure-password')
      })

      expect(result.current.user?.id).toBe(456)
      expect(result.current.user?.isAnonymous).toBe(false)
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe('new-token')
    })

    it('throws on failed login', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      const { result } = renderHook(() => useAuth(), {
        wrapper: AuthProvider,
      })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })

      mockFetch.mockResolvedValue({
        ok: false,
        json: () => Promise.resolve({ detail: 'Invalid credentials' }),
      })

      await expect(
        act(async () => {
          await result.current.login('bad_user', 'bad-password-12345')
        })
      ).rejects.toThrow('Invalid credentials')
    })
  })

  describe('logout', () => {
    it('clears credentials and registers new anonymous user', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      const { result } = renderHook(() => useAuth(), {
        wrapper: AuthProvider,
      })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })

      const newAnonResponse = {
        token: 'new-anon-token',
        user_id: 789,
        username: 'ghost_newanon',
      }
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(newAnonResponse),
      })

      act(() => {
        result.current.logout()
      })

      await waitFor(() => {
        expect(result.current.user?.id).toBe(789)
      })

      expect(result.current.user?.isAnonymous).toBe(true)
      expect(mockLocalStorage['ghost_replay_token_v2']).toBe('new-anon-token')
    })
  })

  describe('useAuth hook', () => {
    it('throws when used outside AuthProvider', () => {
      expect(() => {
        renderHook(() => useAuth())
      }).toThrow('useAuth must be used within an AuthProvider')
    })
  })

  describe('analytics identity', () => {
    it('identifies the user after anonymous auto-registration', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('123', {
        username: 'ghost_abc12345',
        is_anonymous: true,
      })
    })

    it('identifies the user when restoring from a stored JWT', async () => {
      const token = makeJwt({
        sub: '456',
        username: 'claimed_user',
        is_anonymous: false,
        exp: Math.floor(Date.now() / 1000) + 3600,
      })
      mockLocalStorage['ghost_replay_token_v2'] = token

      render(
        <AuthProvider>
          <TestConsumer />
        </AuthProvider>
      )

      await waitFor(() => {
        expect(screen.getByTestId('loading')).toHaveTextContent('false')
      })

      expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('456', {
        username: 'claimed_user',
        is_anonymous: false,
      })
    })

    it('identifies the user on explicit login', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })
      vi.mocked(identifyUser).mockClear()

      const loginResponse = {
        token: 'new-token',
        user_id: 456,
        username: 'claimed_user',
      }
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(loginResponse),
      })

      await act(async () => {
        await result.current.login('claimed_user', 'my-secure-password')
      })

      expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('456', {
        username: 'claimed_user',
        is_anonymous: false,
      })
    })

    it('resets then re-identifies the new anonymous user on logout', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(mockAuthResponse),
      })

      const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })
      vi.mocked(identifyUser).mockClear()
      vi.mocked(resetAnalytics).mockClear()

      const newAnonResponse = {
        token: 'new-anon-token',
        user_id: 789,
        username: 'ghost_newanon',
      }
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(newAnonResponse),
      })

      act(() => {
        result.current.logout()
      })

      await waitFor(() => {
        expect(result.current.user?.id).toBe(789)
      })

      expect(vi.mocked(resetAnalytics)).toHaveBeenCalled()
      expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('789', {
        username: 'ghost_newanon',
        is_anonymous: true,
      })
    })

    it('identifies the user on account claim', async () => {
      const token = makeJwt({
        sub: '123',
        username: 'ghost_abc12345',
        is_anonymous: true,
        exp: Math.floor(Date.now() / 1000) + 3600,
      })
      mockLocalStorage['ghost_replay_token_v2'] = token

      const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider })

      await waitFor(() => {
        expect(result.current.isLoading).toBe(false)
      })
      vi.mocked(identifyUser).mockClear()

      const claimResponse = {
        token: 'claimed-token',
        user_id: 123,
        username: 'claimed_user',
      }
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(claimResponse),
      })

      await act(async () => {
        await result.current.claimAccount('claimed_user', 'my-secure-password')
      })

      expect(vi.mocked(identifyUser)).toHaveBeenCalledWith('123', {
        username: 'claimed_user',
        is_anonymous: false,
      })
    })
  })
})

function TestConsumer() {
  const { user, isLoading, error } = useAuth()

  return (
    <div>
      <span data-testid="loading">{String(isLoading)}</span>
      <span data-testid="user-id">{user?.id ?? 'null'}</span>
      <span data-testid="username">{user?.username ?? 'null'}</span>
      <span data-testid="is-anonymous">{String(user?.isAnonymous ?? 'null')}</span>
      <span data-testid="error">{error ?? 'null'}</span>
    </div>
  )
}
