const OLD_HOSTNAME = 'ghostreplay.vercel.app'
const CANONICAL_ORIGIN = 'https://chessghosts.com'

type RedirectLocation = Pick<
  Location,
  'hostname' | 'pathname' | 'search' | 'hash' | 'replace'
>

/**
 * Send visitors on the app's old address to the same page on the current one.
 * Returns true when the page is leaving, so the app must not start.
 *
 * This is not a redirect in vercel.json because the service worker installed on
 * the old address (public/coi-serviceworker.js) rebuilds every response, and
 * that throws for a redirected navigation: returning visitors would only get a
 * browser error page.
 */
export const redirectFromOldHost = (
  location: RedirectLocation = window.location,
): boolean => {
  if (location.hostname !== OLD_HOSTNAME) return false
  location.replace(
    `${CANONICAL_ORIGIN}${location.pathname}${location.search}${location.hash}`,
  )
  return true
}
