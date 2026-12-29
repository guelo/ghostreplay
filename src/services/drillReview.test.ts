import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const getDrillReplyTreeMock = vi.fn()
vi.mock('../utils/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../utils/api')>()),
  getDrillReplyTree: (...args: unknown[]) => getDrillReplyTreeMock(...args),
}))

import { PARTIAL_REVIEW_WARNING } from '../components/chess-game/domain/sessionUpload'
import type { AnalysisResult } from '../hooks/useMoveAnalysis'
import { AUTH_STORAGE_KEYS } from '../contexts/authStorage'
import { gameAnalysisStore } from '../stores/createAnalysisStore'
import { useDrillAnalysisStore } from '../stores/drillAnalysisStore'
import { ownsDrillReview, useDrillReviewStore } from '../stores/drillReviewStore'
import { useGameStore } from '../stores/useGameStore'
import { makeReplyTree } from '../test/replyTreeFixture'
import { loadReplyTree, publishFinishedDrill, stageDrillDeparture } from './drillReview'

const FEN_AFTER_E4 = 'rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1'
const review = () => useDrillReviewStore.getState().review
const signIn = (sub: string) =>
  localStorage.setItem(AUTH_STORAGE_KEYS.token, `h.${btoa(JSON.stringify({ sub }))}.s`)
const deferred = () => {
  let resolve!: (value: unknown) => void
  let reject!: (error: unknown) => void
  const promise = new Promise((onResolve, onReject) => {
    resolve = onResolve
    reject = onReject
  })
  return { promise, resolve, reject }
}
const flush = () => new Promise((resolve) => setTimeout(resolve, 0))

beforeEach(() => {
  signIn('player')
  vi.spyOn(console, 'error').mockImplementation(() => {})
  getDrillReplyTreeMock.mockReset()
  useDrillReviewStore.getState().clear()
  useDrillAnalysisStore.setState({ snapshot: null })
  gameAnalysisStore.getState().clearAll()
  useGameStore.setState(useGameStore.getInitialState(), true)
})
afterEach(() => {
  localStorage.removeItem(AUTH_STORAGE_KEYS.token)
  vi.restoreAllMocks()
})

describe('reading the replies', () => {
  it('asks once, however often the drill is shown', async () => {
    getDrillReplyTreeMock.mockResolvedValue(makeReplyTree())
    loadReplyTree('s')
    loadReplyTree('s')
    await flush()
    loadReplyTree('s')
    expect(getDrillReplyTreeMock).toHaveBeenCalledExactlyOnceWith('s')
    expect(review()?.tree.status).toBe('ready')
  })

  it('keeps what it has while a refresh runs, and when it fails', async () => {
    const tree = makeReplyTree()
    getDrillReplyTreeMock.mockResolvedValueOnce(tree)
    loadReplyTree('s')
    await flush()
    getDrillReplyTreeMock.mockRejectedValueOnce(new Error('offline'))
    loadReplyTree('s', { refresh: true })
    expect(review()?.tree).toEqual({ status: 'loading', data: tree })
    await flush()
    expect(review()?.tree).toEqual({ status: 'error', data: tree })
  })

  it('does not retry by itself after a failure', async () => {
    getDrillReplyTreeMock.mockRejectedValue(new Error('offline'))
    loadReplyTree('s')
    await flush()
    loadReplyTree('s')
    expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(1)
    loadReplyTree('s', { refresh: true })
    expect(getDrillReplyTreeMock).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['another drill', () => useDrillReviewStore.getState().open('next')],
    ['a cleared record', () => useDrillReviewStore.getState().clear()],
    ['another account', () => signIn('somebody-else')],
  ])('ignores a response that arrives after %s', async (_name, replace) => {
    const request = deferred()
    getDrillReplyTreeMock.mockReturnValueOnce(request.promise)
    loadReplyTree('s')
    replace()
    request.resolve(makeReplyTree())
    await flush()
    const current = review()
    expect(current?.tree.data ?? null).toBeNull()
  })

  it('hides the record from another account', () => {
    useDrillReviewStore.getState().open('s')
    expect(ownsDrillReview(review(), 's')).toBe(true)
    signIn('somebody-else')
    expect(ownsDrillReview(review(), 's')).toBe(false)
  })
})

describe('keeping the result of a drill that was left', () => {
  const play = (state: Record<string, unknown>) =>
    useGameStore.setState({
      sessionId: 's',
      playerColor: 'white',
      drillOpeningKey: 'opening',
      moveHistory: [{ san: 'e4', uci: 'e2e4', fen: FEN_AFTER_E4 }],
      ...state,
    })
  const evaluated = {
    id: 'a',
    move: 'e2e4',
    bestMove: 'd2d4',
    bestEval: 30,
    playedEval: -40,
    currentPositionEval: -40,
    playedEvalMate: null,
    currentPositionEvalMate: null,
    moveIndex: 0,
    delta: 70,
    classification: 'inaccuracy',
    blunder: false,
    recordable: false,
  } as unknown as AnalysisResult
  const leave = (failedMoveIndex: number | null = null) =>
    publishFinishedDrill(stageDrillDeparture({ correction: null, failedMoveIndex })!)
  const snapshot = () => useDrillAnalysisStore.getState().snapshot

  it('keeps the miss, and warns when its evaluation never came', () => {
    play({ drillState: 'failed', drillTerminalReason: 'accuracy' })
    leave(0)
    expect(review()?.finished?.terminalReason).toBe('accuracy')
    expect(snapshot()).toMatchObject({
      sourceSessionId: 's',
      warning: PARTIAL_REVIEW_WARNING,
      moves: [{ move_san: 'e4' }],
    })
  })

  it('has no warning when the evaluation is there', () => {
    play({ drillState: 'failed', drillTerminalReason: 'accuracy' })
    gameAnalysisStore.getState().resolveAnalysis(0, evaluated)
    leave(0)
    expect(snapshot()?.warning).toBeNull()
    expect(snapshot()?.moves[0].eval_cp).not.toBeNull()
  })

  it('reuses the review the player has already opened', () => {
    play({ drillState: 'failed', drillTerminalReason: 'accuracy' })
    leave(0)
    const first = snapshot()
    useDrillReviewStore.getState().clear()
    leave(0)
    expect(snapshot()).toBe(first)
    expect(review()?.finished).not.toBeNull()
  })

  it('keeps a saved clear without calling it a miss', () => {
    play({ drillState: 'root_reached', drillClearStatus: 'saved' })
    leave()
    expect(review()?.finished).toEqual({ terminalReason: null, correction: null })
    expect(snapshot()?.warning).toBeNull()
  })

  it.each(['none', 'saving', 'failed'])(
    'keeps nothing for a drill left with its clear at "%s"',
    (drillClearStatus) => {
      play({ drillState: 'root_reached', drillClearStatus })
      leave()
      expect(review()).toBeNull()
      expect(snapshot()).toBeNull()
    },
  )

  it('keeps nothing once another drill or account is current', () => {
    play({ drillState: 'failed', drillTerminalReason: 'accuracy' })
    const staged = stageDrillDeparture({ correction: null, failedMoveIndex: 0 })!
    signIn('somebody-else')
    publishFinishedDrill(staged)
    signIn('player')
    useGameStore.setState({ sessionId: 'next' })
    publishFinishedDrill(staged)
    expect(review()).toBeNull()
  })
})
