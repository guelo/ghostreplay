import {
  buildDrillAnalysisSnapshot,
  PARTIAL_REVIEW_WARNING,
} from '../components/chess-game/domain/sessionUpload'
import type { DrillStopCorrection } from '../components/chess-game/domain/status'
import { STARTING_FEN } from '../components/chess-game/config'
import { getStoredUserId } from '../contexts/authStorage'
import { gameAnalysisStore } from '../stores/createAnalysisStore'
import { useDrillAnalysisStore } from '../stores/drillAnalysisStore'
import {
  useDrillReviewStore,
  type DrillReviewTab,
  type FinishedDrill,
} from '../stores/drillReviewStore'
import { useGameStore } from '../stores/useGameStore'
import { getDrillReplyTree } from '../utils/api'

/**
 * Read the replies once for a drill that is over. Every later caller gets the same
 * snapshot, or shares the read still in flight. Only `refresh` asks the server again.
 */
export const loadReplyTree = (
  sessionId: string,
  { refresh = false }: { refresh?: boolean } = {},
): void => {
  const { open, update } = useDrillReviewStore.getState()
  const { status, data } = open(sessionId).tree
  if (status === 'loading' || (status !== 'idle' && !refresh)) return
  const request = { status: 'loading' as const, data }
  update(sessionId, { tree: request })
  // The object is the request's token: a record made since then holds another one.
  const isCurrent = () => useDrillReviewStore.getState().review?.tree === request
  getDrillReplyTree(sessionId).then(
    (tree) => {
      if (isCurrent()) update(sessionId, { tree: { status: 'ready', data: tree } })
    },
    (error: unknown) => {
      console.error('[Drill] Could not load the replies:', error)
      if (isCurrent()) update(sessionId, { tree: { status: 'error', data } })
    },
  )
}

/** What only the page knows about a drill it is about to leave. */
export type DrillDeparture = {
  correction: DrillStopCorrection | null
  failedMoveIndex: number | null
}

export type StagedDrill = DrillDeparture & {
  owner: string | null
  sessionId: string
  /** Stopped by a miss or a wrong move, as opposed to left while still playing. */
  isStopped: boolean
  terminalReason: FinishedDrill['terminalReason']
}

/** Copy it before leaving: the page forgets a correction as soon as the drill is over. */
export const stageDrillDeparture = (departure: DrillDeparture): StagedDrill | null => {
  const game = useGameStore.getState()
  if (!game.sessionId) return null
  const isStopped = game.drillState === 'failed'
  return {
    ...departure,
    owner: getStoredUserId(),
    sessionId: game.sessionId,
    isStopped,
    terminalReason: isStopped ? game.drillTerminalReason : null,
  }
}

/**
 * Keep the screen of a drill the server has just ended, along with its analysis. Call it
 * while the live analysis is still there, and before the drill is marked abandoned.
 *
 * A drill left without a miss or a clear has no result to keep, so it gets the ordinary
 * banner.
 */
export const publishFinishedDrill = (
  staged: StagedDrill,
  { tab }: { tab?: DrillReviewTab } = {},
): void => {
  const { sessionId, isStopped, terminalReason, correction, failedMoveIndex } = staged
  const game = useGameStore.getState()
  if (game.sessionId !== sessionId || staged.owner !== getStoredUserId()) return
  // Read now, not when staging: leaving is what gives an unsaved clear its last chance.
  if (!isStopped && game.drillClearStatus !== 'saved') return

  const analysis = useDrillAnalysisStore.getState()
  if (!isStopped || analysis.snapshot?.sourceSessionId !== sessionId) {
    const { analysisMap } = gameAnalysisStore.getState()
    analysis.setSnapshot({
      ...buildDrillAnalysisSnapshot(
        game.moveHistory,
        analysisMap,
        STARTING_FEN,
        game.playerColor,
        failedMoveIndex,
        sessionId,
      ),
      // Never waited for. The next drill matters more than one number.
      warning:
        failedMoveIndex !== null && !analysisMap.has(failedMoveIndex)
          ? PARTIAL_REVIEW_WARNING
          : null,
    })
  }
  const { open, update } = useDrillReviewStore.getState()
  open(sessionId)
  update(sessionId, {
    finished: { terminalReason, correction },
    error: null,
    ...(tab && { tab }),
  })
}

let scroll: { sessionId: string; positions: Map<string, [number, number]> } | null = null

/** Scroll positions by element name. Not in the store, because nothing renders them. */
export const drillReviewScroll = (sessionId: string): Map<string, [number, number]> => {
  if (scroll?.sessionId !== sessionId) scroll = { sessionId, positions: new Map() }
  return scroll.positions
}
