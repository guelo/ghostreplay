import {
  useEffect,
  useRef,
  useState,
  useCallback,
  type ReactNode,
} from 'react'
import { AuthContext, type AuthState } from './authContextShared'
import {
  resolveApiEndpointBaseUrl,
  reportApiRequest,
  classifyNetworkError,
  readRequestId,
} from '../utils/api'
import { identifyUser, resetAnalytics } from '../analytics/posthog'
import { getFirstTouchSource, settleFirstTouchSource } from '../utils/firstTouchSource'
import { AUTH_STORAGE_KEYS } from './authStorage'

const API_BASE_URL = resolveApiEndpointBaseUrl(import.meta.env.VITE_API_URL)

interface Credentials {
  username: string
  password: string
}

interface AuthResponse {
  token: string
  user_id: number
  username: string
}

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
 * Get stored credentials from localStorage
 */
const getStoredCredentials = (): Credentials | null => {
  const stored = localStorage.getItem(AUTH_STORAGE_KEYS.credentials)
  if (!stored) return null
  try {
    return JSON.parse(stored) as Credentials
  } catch {
    return null
  }
}

interface TokenPayload {
  sub: string
  username: string
  is_anonymous: boolean
  exp: number
}

/**
 * Decode a JWT payload without verifying the signature.
 * Returns null if the token is malformed or expired.
 */
const decodeToken = (token: string): TokenPayload | null => {
  try {
    const parts = token.split('.')
    if (parts.length !== 3) return null
    const payload = JSON.parse(atob(parts[1])) as TokenPayload
    if (payload.exp * 1000 <= Date.now()) return null
    return payload
  } catch {
    return null
  }
}

/**
 * Store credentials in localStorage
 */
const storeCredentials = (credentials: Credentials): void => {
  localStorage.setItem(
    AUTH_STORAGE_KEYS.credentials,
    JSON.stringify(credentials),
  )
}

class AuthError extends Error {
  status: number

  constructor(
    message: string,
    status: number,
  ) {
    super(message)
    this.status = status
  }
}

type AuthFetchResult =
  | { ok: true; data: AuthResponse }
  | { ok: false; status: number; errorBody: { detail?: string } }

/**
 * The auth fetches bypass `requestJson` (they raise `AuthError` with a status
 * the init flow branches on, and never retry), so this thin wrapper adds the
 * SAME `api_request_client` timing capture without duplicating retry semantics.
 * It returns a discriminated result so each caller keeps its own error
 * type/message; exactly one event is emitted per call (success only after the
 * body parses — a parse failure is reported as `parse`, not a success).
 */
const requestAuth = async (
  url: string,
  init: RequestInit,
): Promise<AuthFetchResult> => {
  const method = init.method ?? 'GET'
  const start = performance.now()

  let response: Response
  try {
    response = await fetch(url, init)
  } catch (error) {
    reportApiRequest({
      url,
      method,
      status: 0,
      ok: false,
      durationMs: performance.now() - start,
      attempts: 1,
      errorKind: classifyNetworkError(error),
    })
    throw error
  }

  if (!response.ok) {
    const errorBody = (await response.json().catch(() => ({}))) as { detail?: string }
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: false,
      durationMs: performance.now() - start,
      attempts: 1,
      errorKind: 'http',
      requestId: readRequestId(response),
    })
    return { ok: false, status: response.status, errorBody }
  }

  try {
    const data = (await response.json()) as AuthResponse
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: true,
      durationMs: performance.now() - start,
      attempts: 1,
      requestId: readRequestId(response),
    })
    return { ok: true, data }
  } catch (error) {
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: false,
      durationMs: performance.now() - start,
      attempts: 1,
      errorKind: 'parse',
      requestId: readRequestId(response),
    })
    throw error
  }
}

/**
 * Call the login API
 */
const apiLogin = async (
  username: string,
  password: string
): Promise<AuthResponse> => {
  const result = await requestAuth(`${API_BASE_URL}/api/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })

  if (!result.ok) {
    throw new AuthError(result.errorBody.detail || 'Login failed', result.status)
  }

  return result.data
}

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

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({
    user: null,
    token: null,
    isLoading: true,
    error: null,
  })

  /**
   * Initialize auth on mount:
   * 1. Check localStorage for credentials
   * 2. If found, login with them
   * 3. If not found, generate new credentials and register
   */
  const initStarted = useRef(false)
  useEffect(() => {
    if (initStarted.current) return
    initStarted.current = true

    const initAuth = async () => {
      // Fast path: restore session from a valid stored JWT — no API call needed
      const storedToken = localStorage.getItem(AUTH_STORAGE_KEYS.token)
      if (storedToken) {
        const payload = decodeToken(storedToken)
        if (payload) {
          setState({
            user: {
              id: Number(payload.sub),
              username: payload.username,
              isAnonymous: payload.is_anonymous,
            },
            token: storedToken,
            isLoading: false,
            error: null,
          })
          identifyUser(String(Number(payload.sub)), {
            username: payload.username,
            is_anonymous: payload.is_anonymous,
          })
          return
        }
        // Token expired or malformed — clear it and fall through
        localStorage.removeItem(AUTH_STORAGE_KEYS.token)
      }

      const storedCredentials = getStoredCredentials()

      if (storedCredentials) {
        // Token missing/expired but we have credentials — re-login
        try {
          const response = await apiLogin(
            storedCredentials.username,
            storedCredentials.password
          )
          localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
          const refreshedPayload = decodeToken(response.token)
          const isAnonymous = refreshedPayload?.is_anonymous ?? true
          setState({
            user: {
              id: response.user_id,
              username: response.username,
              isAnonymous,
            },
            token: response.token,
            isLoading: false,
            error: null,
          })
          identifyUser(String(response.user_id), {
            username: response.username,
            is_anonymous: isAnonymous,
          })
          return
        } catch (err) {
          if (err instanceof AuthError && err.status === 401) {
            // Credentials are genuinely invalid — clear them
            localStorage.removeItem(AUTH_STORAGE_KEYS.credentials)
          } else {
            // Transient error (network, server down, etc.) — keep credentials
            setState({
              user: null,
              token: null,
              isLoading: false,
              error: err instanceof Error ? err.message : 'Authentication failed',
            })
            return
          }
        }
      }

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
          token: response.token,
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
          token: null,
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
      settleFirstTouchSource()
      localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
      setState({
        user: {
          id: response.user_id,
          username: response.username,
          isAnonymous: false,
        },
        token: response.token,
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
          token: response.token,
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
          token: null,
          isLoading: false,
          error: null,
        })
        resetAnalytics()
      })
  }, [])

  const claimAccount = useCallback(
    async (newUsername: string, newPassword: string) => {
      if (!state.token) {
        throw new Error('Must be logged in to claim account')
      }
      setState((prev) => ({ ...prev, isLoading: true, error: null }))
      try {
        const response = await apiClaim(state.token, newUsername, newPassword)
        storeCredentials({ username: newUsername, password: newPassword })
        localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
        setState({
          user: {
            id: response.user_id,
            username: response.username,
            isAnonymous: false,
          },
          token: response.token,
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
    [state.token]
  )

  return (
    <AuthContext.Provider value={{ ...state, login, logout, claimAccount }}>
      {children}
    </AuthContext.Provider>
  )
}
