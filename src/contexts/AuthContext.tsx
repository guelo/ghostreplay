import {
  useEffect,
  useRef,
  useState,
  useCallback,
  type ReactNode,
} from 'react'
import { AuthContext, type AuthState, type User } from './authContextShared'
import {
  AuthError,
  apiLogin,
  ensureFreshToken,
  onNextTokenRenewal,
  renewAccessToken,
  replaceRefusedToken,
  requestAuth,
  resolveApiEndpointBaseUrl,
  type AuthResponse,
} from '../utils/api'
import { identifyUser, resetAnalytics } from '../analytics/posthog'
import { getFirstTouchSource, settleFirstTouchSource } from '../utils/firstTouchSource'
import {
  AUTH_STORAGE_KEYS,
  decodeToken,
  getStoredCredentials,
  readTokenPayload,
  storeCredentials,
  type Credentials,
} from './authStorage'

const API_BASE_URL = resolveApiEndpointBaseUrl(import.meta.env.VITE_API_URL)

/**
 * Generate a random string for anonymous credentials
 */
const generateRandomString = (length: number): string => {
  const chars = 'abcdefghijklmnopqrstuvwxyz0123456789'
  const array = new Uint8Array(length)
  crypto.getRandomValues(array)
  return Array.from(array, (byte) => chars[byte % chars.length]).join('')
}

/**
 * Generate anonymous credentials for auto-registration
 */
const generateCredentials = (): Credentials => ({
  username: `ghost_${generateRandomString(8)}`,
  password: generateRandomString(24),
})

/**
 * Call the claim API to upgrade an anonymous account
 */
const apiClaim = async (
  token: string,
  newUsername: string,
  newPassword: string,
): Promise<AuthResponse> => {
  const result = await requestAuth(`${API_BASE_URL}/api/auth/claim`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({ new_username: newUsername, new_password: newPassword }),
  })

  if (!result.ok) {
    throw new AuthError(result.errorBody.detail || 'Account claim failed', result.status)
  }

  return result.data
}

/**
 * Call the register API
 */
const apiRegister = async (
  username: string,
  password: string,
  firstTouchSource: string | null = null,
): Promise<AuthResponse> => {
  const result = await requestAuth(`${API_BASE_URL}/api/auth/register`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      username,
      password,
      first_touch_source: firstTouchSource ?? undefined,
    }),
  })

  if (!result.ok) {
    throw new Error(result.errorBody.detail || 'Registration failed')
  }

  return result.data
}

/**
 * The user a stored-credentials login signed in. The anonymous flag exists only
 * in the token, and is read without an expiry check: on a fast clock a brand-new
 * token already looks expired, and a claimed account must not show as a ghost.
 */
const userFromLogin = (response: AuthResponse): User => ({
  id: response.user_id,
  username: response.username,
  isAnonymous: readTokenPayload(response.token)?.is_anonymous ?? true,
})

/**
 * The stored token, provided it still belongs to `userId`: another tab may have
 * signed in as someone else, and a claim must not rename that account.
 */
const readTokenOf = (userId: number): string => {
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  const payload = token ? readTokenPayload(token) : null
  if (!token || !payload || Number(payload.sub) !== userId) {
    throw new Error(
      'This browser is now signed in to a different account. ' +
        'Reload the page before registering.',
    )
  }
  return token
}

/** Claim, once more with a new token if the server refuses the stored one. */
const claimAs = async (
  userId: number,
  newUsername: string,
  newPassword: string,
): Promise<AuthResponse> => {
  const token = readTokenOf(userId)
  try {
    return await apiClaim(token, newUsername, newPassword)
  } catch (err) {
    if (!(err instanceof AuthError) || err.status !== 401) throw err
    const renewal = await replaceRefusedToken(token)
    if (renewal?.status === 'unavailable') throw renewal.error
    const newToken = readTokenOf(userId)
    if (newToken === token) throw err
    return apiClaim(newToken, newUsername, newPassword)
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({
    user: null,
    isLoading: true,
    error: null,
  })

  /**
   * Initialize auth on mount:
   * 1. Restore the user from an unexpired stored token
   * 2. Otherwise renew the token with the stored credentials
   * 3. Without usable credentials, register a new anonymous account
   */
  const initStarted = useRef(false)
  useEffect(() => {
    if (initStarted.current) return
    initStarted.current = true

    const showUser = (user: User) => {
      setState({ user, isLoading: false, error: null })
      identifyUser(String(user.id), {
        username: user.username,
        is_anonymous: user.isAnonymous,
      })
    }

    // Fast path: restore session from a valid stored JWT — no API call needed
    const restoreFromToken = (): boolean => {
      const storedToken = localStorage.getItem(AUTH_STORAGE_KEYS.token)
      const payload = storedToken ? decodeToken(storedToken) : null
      if (!payload) return false
      showUser({
        id: Number(payload.sub),
        username: payload.username,
        isAnonymous: payload.is_anonymous,
      })
      return true
    }

    const initAuth = async () => {
      if (restoreFromToken()) return

      if (getStoredCredentials()) {
        const renewal = await renewAccessToken()
        switch (renewal.status) {
          case 'mismatch':
            // On a page load the credentials decide the account.
            localStorage.setItem(AUTH_STORAGE_KEYS.token, renewal.response.token)
            showUser(userFromLogin(renewal.response))
            return
          case 'renewed':
            showUser(userFromLogin(renewal.response))
            return
          case 'unavailable':
            // Transient error (network, server down, etc.) — keep credentials
            // and the expired token, so a later request can still renew it. The
            // UI has to follow: without a user, its "Log out" would delete an
            // anonymous account's only credentials.
            setState({
              user: null,
              isLoading: false,
              error:
                renewal.error instanceof Error
                  ? renewal.error.message
                  : 'Authentication failed',
            })
            onNextTokenRenewal((response) => showUser(userFromLogin(response)))
            return
          case 'superseded':
            // A login, logout, claim or another tab's renewal changed what is
            // stored meanwhile, and that decides the account now.
            if (!restoreFromToken()) {
              setState((prev) => ({ ...prev, isLoading: false }))
            }
            return
          case 'rejected':
            // Credentials are genuinely invalid — clear them
            localStorage.removeItem(AUTH_STORAGE_KEYS.credentials)
        }
      }
      localStorage.removeItem(AUTH_STORAGE_KEYS.token)

      // No valid credentials, register new anonymous account
      const newCredentials = generateCredentials()
      try {
        const response = await apiRegister(
          newCredentials.username,
          newCredentials.password,
          getFirstTouchSource(),
        )
        storeCredentials(newCredentials)
        settleFirstTouchSource()
        localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
        setState({
          user: {
            id: response.user_id,
            username: response.username,
            isAnonymous: true,
          },
          isLoading: false,
          error: null,
        })
        identifyUser(String(response.user_id), {
          username: response.username,
          is_anonymous: true,
        })
      } catch (err) {
        setState({
          user: null,
          isLoading: false,
          error: err instanceof Error ? err.message : 'Authentication failed',
        })
      }
    }

    initAuth()
  }, [])

  const login = useCallback(async (username: string, password: string) => {
    setState((prev) => ({ ...prev, isLoading: true, error: null }))
    try {
      const response = await apiLogin(username, password)
      storeCredentials({ username, password })
      onNextTokenRenewal(null)
      settleFirstTouchSource()
      localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
      setState({
        user: {
          id: response.user_id,
          username: response.username,
          isAnonymous: false,
        },
        isLoading: false,
        error: null,
      })
      identifyUser(String(response.user_id), {
        username: response.username,
        is_anonymous: false,
      })
    } catch (err) {
      setState((prev) => ({
        ...prev,
        isLoading: false,
        error: err instanceof Error ? err.message : 'Login failed',
      }))
      throw err
    }
  }, [])

  const logout = useCallback(() => {
    onNextTokenRenewal(null)
    localStorage.removeItem(AUTH_STORAGE_KEYS.credentials)
    localStorage.removeItem(AUTH_STORAGE_KEYS.token)
    // Generate new anonymous credentials. A source is pending only when no
    // account exists yet (the first registration failed); otherwise this is the
    // same visitor on another account, not a new acquisition.
    const newCredentials = generateCredentials()
    apiRegister(
      newCredentials.username,
      newCredentials.password,
      getFirstTouchSource(),
    )
      .then((response) => {
        storeCredentials(newCredentials)
        settleFirstTouchSource()
        localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
        setState({
          user: {
            id: response.user_id,
            username: response.username,
            isAnonymous: true,
          },
          isLoading: false,
          error: null,
        })
        // Logout creates a NEW anonymous user: reset the old identity, then
        // re-identify so client/server events keep joining on the new user_id.
        resetAnalytics()
        identifyUser(String(response.user_id), {
          username: response.username,
          is_anonymous: true,
        })
      })
      .catch(() => {
        setState({
          user: null,
          isLoading: false,
          error: null,
        })
        resetAnalytics()
      })
  }, [])

  const userId = state.user?.id
  const claimAccount = useCallback(
    async (newUsername: string, newPassword: string) => {
      if (userId === undefined) {
        throw new Error('Must be logged in to claim account')
      }
      setState((prev) => ({ ...prev, isLoading: true, error: null }))
      try {
        const renewal = await ensureFreshToken()
        if (renewal?.status === 'unavailable') throw renewal.error
        const response = await claimAs(userId, newUsername, newPassword)
        storeCredentials({ username: newUsername, password: newPassword })
        onNextTokenRenewal(null)
        localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
        setState({
          user: {
            id: response.user_id,
            username: response.username,
            isAnonymous: false,
          },
          isLoading: false,
          error: null,
        })
        // Claim upgrades the SAME user row (id stable), so we re-identify with
        // updated properties rather than aliasing.
        identifyUser(String(response.user_id), {
          username: response.username,
          is_anonymous: false,
        })
      } catch (err) {
        setState((prev) => ({
          ...prev,
          isLoading: false,
          error: err instanceof Error ? err.message : 'Account claim failed',
        }))
        throw err
      }
    },
    [userId]
  )

  return (
    <AuthContext.Provider value={{ ...state, login, logout, claimAccount }}>
      {children}
    </AuthContext.Provider>
  )
}
