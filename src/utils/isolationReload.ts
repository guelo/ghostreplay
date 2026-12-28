declare global {
  interface Window {
    /** Set by public/coi-serviceworker.js when it may reload this page. */
    isolationReloadRuledOut?: Promise<void>
  }
}

/** Longest wait, so a stuck service worker cannot leave a visitor without an account. */
const MAX_WAIT_MS = 10_000

/**
 * Wait until the service worker will not reload this page. On a first visit it
 * reloads as soon as it activates, which discards the answers to requests in
 * flight; then this never resolves, and the reloaded page does the work.
 */
export const waitForIsolationReload = async (): Promise<void> => {
  const ruledOut = window.isolationReloadRuledOut
  if (!ruledOut) return
  let timer: ReturnType<typeof setTimeout> | undefined
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, MAX_WAIT_MS)
  })
  await Promise.race([ruledOut, timeout])
  clearTimeout(timer)
}
