import { ApiError, clearDrill, type DrillClearRequest } from '../utils/api'
import { useGameStore } from '../stores/useGameStore'

/**
 * How long a terminal action waits for an unsaved clear, per attempt. There are at
 * most two attempts, so the wait stays inside the 4s final-upload budget it runs
 * alongside.
 */
export const DRILL_CLEAR_SETTLE_MS = 2000

type PendingClear = {
  sessionId: string
  request: DrillClearRequest
  /** Never rejects: true once the server has saved the clear. */
  attempt: Promise<boolean>
  canRetry: boolean
  saved: boolean
}

// Module-local rather than in the store: a promise is not state, and it has to
// survive ChessGame unmounting while the request is in flight.
let pending: PendingClear | null = null

const publish = (clear: PendingClear, status: 'saved' | 'failed') => {
  const store = useGameStore.getState()
  if (store.sessionId === clear.sessionId) store.setDrillClearStatus(status)
}

const send = (clear: PendingClear): Promise<boolean> =>
  clearDrill(clear.sessionId, clear.request).then(
    () => {
      clear.saved = true
      publish(clear, 'saved')
      return true
    },
    (error: unknown) => {
      // A refusal (including the 404 of a server without this endpoint) will not
      // change on a second try. Network failures and server errors might.
      if (error instanceof ApiError && !error.retryable) clear.canRetry = false
      if (clear.saved) return true
      console.error('[Drill] Could not save the clear:', error)
      publish(clear, 'failed')
      return false
    },
  )

const settledWithin = (attempt: Promise<boolean>): Promise<boolean> => {
  let timer: ReturnType<typeof setTimeout>
  const timeout = new Promise<boolean>((resolve) => {
    timer = setTimeout(() => resolve(false), DRILL_CLEAR_SETTLE_MS)
  })
  return Promise.race([attempt, timeout]).finally(() => clearTimeout(timer))
}

/** Save the finish without holding up play. Resolves true once it is saved. */
export const saveDrillClear = (
  sessionId: string,
  request: DrillClearRequest,
): Promise<boolean> => {
  const clear: PendingClear = {
    sessionId,
    request,
    attempt: Promise.resolve(false),
    canRetry: true,
    saved: false,
  }
  pending = clear
  useGameStore.getState().setDrillClearStatus('saving')
  clear.attempt = send(clear)
  return clear.attempt
}

/**
 * Give an unsaved clear a bounded chance to land before its drill ends, retrying it
 * once. Never throws and never blocks past its bound: a clear must not be able to
 * stop a drill from ending.
 */
export const settleDrillClear = async (sessionId: string): Promise<void> => {
  const clear = pending
  if (!clear || clear.sessionId !== sessionId || clear.saved) return
  if (await settledWithin(clear.attempt)) return
  if (clear.canRetry) {
    clear.canRetry = false
    clear.attempt = send(clear)
    if (await settledWithin(clear.attempt)) return
  }
  // Still in flight counts as unsaved until the server says otherwise.
  if (!clear.saved) publish(clear, 'failed')
}
