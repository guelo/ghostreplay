import { hasNoStoredAuthIdentity } from '../contexts/authStorage'

/**
 * First-touch acquisition source: the `utm_source` of the link that brought a
 * new visitor here, held until anonymous registration stores it on the user row.
 *
 * Deliberately independent of PostHog, which misses Do Not Track visitors. The
 * referrer is not read. Any site can add `utm_source` to a link, so a value is
 * not proof that the link was one of ours.
 */
const SOURCE_PARAM = 'utm_source'
const STORAGE_KEY = 'ghost_replay_first_touch_source'
/**
 * Stored once this browser has had an account. It has to outlive the account's
 * credentials: with no key at all, a returning visitor looks like a new one.
 */
const SETTLED = ''

/**
 * Remember the landing URL's source. Must run before the app renders, because a
 * route change can drop the query string. The first source wins, and a browser
 * that has or had an account never records one.
 */
export function captureFirstTouchSource(): void {
  try {
    if (!hasNoStoredAuthIdentity()) {
      settleFirstTouchSource()
      return
    }
    const source = new URLSearchParams(window.location.search).get(SOURCE_PARAM)?.trim()
    if (source && localStorage.getItem(STORAGE_KEY) === null) {
      localStorage.setItem(STORAGE_KEY, source)
    }
  } catch {
    // Attribution must never stop the app from starting.
  }
}

/** The source still waiting for this browser's first account, if any. */
export function getFirstTouchSource(): string | null {
  return localStorage.getItem(STORAGE_KEY) || null
}

/** Call once this browser has an account, so no later account gets a source. */
export function settleFirstTouchSource(): void {
  localStorage.setItem(STORAGE_KEY, SETTLED)
}
