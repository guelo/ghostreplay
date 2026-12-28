import {
  ApiError,
  clearDrill,
  type DrillClearRequest,
  type DrillClearResponse,
} from '../utils/api'
import { useDrillTallyStore } from '../stores/drillTallyStore'
import { useGameStore } from '../stores/useGameStore'

/**
 * How long a terminal action waits for unsaved clears, per attempt. There are at most
 * two attempts, so the wait stays inside the 4s final-upload budget it runs alongside.
 */
export const DRILL_CLEAR_SETTLE_MS = 2000

type PendingClear = {
  sessionId: string
  request: DrillClearRequest
  /** The save that finishes the line. Only it decides what the drill may claim. */
  isFinish: boolean
  /** Never rejects: the server's answer once it has saved the clear, else null. */
  attempt: Promise<DrillClearResponse | null>
  canRetry: boolean
  saved: boolean
}

// Module-local rather than in the store: a promise is not state, and it has to
// survive ChessGame unmounting while the request is in flight.
let unsaved: PendingClear[] = []

const publish = (clear: PendingClear, response: DrillClearResponse | null) => {
  const { finish, variation } = response ?? {}
  // The move that finishes the line also clears a book reply. That is one clear.
  const counted = variation ?? finish
  if (counted) {
    useDrillTallyStore
      .getState()
      .count(clear.sessionId, counted.position_fen, counted.kind === 'first')
  }
  const store = useGameStore.getState()
  if (store.sessionId !== clear.sessionId) return
  if (response) {
    // Any saved clear proves the finish, because the server records it first.
    store.setDrillClearStatus('saved')
    store.recordDrillClears([finish, variation].filter((outcome) => outcome != null))
  } else if (clear.isFinish && store.drillClearStatus !== 'saved') {
    store.setDrillClearStatus('failed')
  }
}

const send = (clear: PendingClear): Promise<DrillClearResponse | null> =>
  clearDrill(clear.sessionId, clear.request).then(
    (response) => {
      clear.saved = true
      unsaved = unsaved.filter((other) => other !== clear)
      publish(clear, response)
      return response
    },
    (error: unknown) => {
      // A refusal (including the 404 of a server without this endpoint) will not
      // change on a second try. Network failures and server errors might.
      if (error instanceof ApiError && !error.retryable) clear.canRetry = false
      if (clear.saved) return null
      console.error('[Drill] Could not save the clear:', error)
      publish(clear, null)
      return null
    },
  )

const settledWithin = (attempt: Promise<DrillClearResponse | null>): Promise<boolean> => {
  let timer: ReturnType<typeof setTimeout>
  const timeout = new Promise<boolean>((resolve) => {
    timer = setTimeout(() => resolve(false), DRILL_CLEAR_SETTLE_MS)
  })
  return Promise.race([attempt.then((response) => response !== null), timeout]).finally(
    () => clearTimeout(timer),
  )
}

/**
 * Save a clear without holding up play: the finish, or a later move that clears the next
 * reply. Resolves to the server's answer once it is saved, or null if this try failed.
 */
export const saveDrillClear = (
  sessionId: string,
  request: DrillClearRequest,
  { isFinish }: { isFinish: boolean },
): Promise<DrillClearResponse | null> => {
  const clear: PendingClear = {
    sessionId,
    request,
    isFinish,
    attempt: Promise.resolve(null),
    canRetry: true,
    saved: false,
  }
  unsaved = [...unsaved.filter((other) => other.sessionId === sessionId), clear]
  const store = useGameStore.getState()
  if (isFinish && store.drillClearStatus !== 'saved') store.setDrillClearStatus('saving')
  clear.attempt = send(clear)
  return clear.attempt
}

const settle = async (clear: PendingClear): Promise<void> => {
  if (await settledWithin(clear.attempt)) return
  if (clear.canRetry) {
    clear.canRetry = false
    clear.attempt = send(clear)
    if (await settledWithin(clear.attempt)) return
  }
  // Still in flight counts as unsaved until the server says otherwise.
  if (!clear.saved) publish(clear, null)
}

/**
 * Give unsaved clears a bounded chance to land before their drill ends, retrying each
 * once. Never throws and never blocks past its bound: a clear must not be able to stop a
 * drill from ending. The server then adds any that are still missing from the saved line.
 */
export const settleDrillClear = async (sessionId: string): Promise<void> => {
  await Promise.all(
    unsaved.filter((clear) => clear.sessionId === sessionId).map(settle),
  )
}
