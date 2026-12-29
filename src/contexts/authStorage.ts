export const AUTH_STORAGE_KEYS = {
  credentials: 'ghost_replay_credentials',
  // Renamed when the production signing key was rotated (g-api-jwt-secret).
  // Tokens under the old key no longer verify, and ignoring them makes the
  // browser log in again with its stored credentials.
  token: 'ghost_replay_token_v2',
} as const

export const hasNoStoredAuthIdentity = (): boolean => {
  if (typeof window === 'undefined') {
    return false
  }

  try {
    return (
      window.localStorage.getItem(AUTH_STORAGE_KEYS.token) === null &&
      window.localStorage.getItem(AUTH_STORAGE_KEYS.credentials) === null
    )
  } catch {
    // Storage can be unavailable in hardened browser contexts. Without a
    // reliable absence signal, keep the returning-user classification path.
    return false
  }
}

export interface Credentials {
  username: string
  password: string
}

export interface TokenPayload {
  sub: string
  username: string
  is_anonymous: boolean
  exp: number
}

export const getStoredCredentials = (): Credentials | null => {
  const stored = localStorage.getItem(AUTH_STORAGE_KEYS.credentials)
  if (!stored) return null
  try {
    return JSON.parse(stored) as Credentials
  } catch {
    return null
  }
}

export const storeCredentials = (credentials: Credentials): void => {
  localStorage.setItem(
    AUTH_STORAGE_KEYS.credentials,
    JSON.stringify(credentials),
  )
}

/**
 * Read a JWT payload without verifying the signature or checking expiry.
 * Returns null if the token is malformed.
 */
export const readTokenPayload = (token: string): TokenPayload | null => {
  try {
    const parts = token.split('.')
    if (parts.length !== 3) return null
    // JWTs are base64url; atob accepts only the standard alphabet.
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/')
    const payload = JSON.parse(atob(base64)) as TokenPayload | null
    return payload !== null && typeof payload === 'object' ? payload : null
  } catch {
    return null
  }
}

/** Like `readTokenPayload`, but also null when the local clock says expired. */
export const decodeToken = (token: string): TokenPayload | null => {
  const payload = readTokenPayload(token)
  if (!payload || payload.exp * 1000 <= Date.now()) return null
  return payload
}

/** The account requests are sent as. Null before there is one. */
export const getStoredUserId = (): string | null => {
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  return (token && readTokenPayload(token)?.sub) || null
}
