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
