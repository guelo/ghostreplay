import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { Chess } from 'chess.js'
import { useGameStore } from '../stores/useGameStore'
import { gameAnalysisStore } from '../stores/createAnalysisStore'
import type { MoveRecord } from '../components/chess-game/domain/movePresentation'
import { sessionAnalysisDepth } from '../workers/deviceAnalysisTier'
import { buildBrowserProvenance } from '../workers/browserProvenance'
import { withLookupSurfaces } from '../test/cacheLookupFixture'

const lookupAnalysisCacheMock = vi.fn()
const uploadSessionMovesMock = vi.fn()
const truncateSessionMovesMock = vi.fn()
const proveOpeningBoundaryMock = vi.fn()

vi.mock('../utils/api', () => ({
  // Fixtures describe a lookup entry in its pre-g-v21l shorthand (the generic
  // read fields); `withLookupSurfaces` derives the canonical-parity drill and
  // publication surfaces the backend would emit alongside them. A fixture that
  // states any of those surfaces explicitly wins.
  lookupAnalysisCache: (...args: unknown[]) =>
    Promise.resolve(lookupAnalysisCacheMock(...args)).then(withLookupSurfaces),
  uploadSessionMoves: (...args: unknown[]) => uploadSessionMovesMock(...args),
  truncateSessionMoves: (...args: unknown[]) => truncateSessionMovesMock(...args),
  proveOpeningBoundary: (...args: unknown[]) => proveOpeningBoundaryMock(...args),
}))

// Stub Worker so the coordinator can instantiate without a real WASM runtime.
// Tests that exercise worker message handling call handleWorkerMessage directly.
class MockWorker {
  addEventListener = vi.fn()
  removeEventListener = vi.fn()
  postMessage = vi.fn()
  terminate = vi.fn()
}
vi.stubGlobal('Worker', MockWorker)

// Must import AFTER mocks are installed
const { GameAnalysisCoordinator } = await import('./GameAnalysisCoordinator')

const initialStoreState = useGameStore.getInitialState()

const makeMoveHistory = (count: number): MoveRecord[] =>
  Array.from({ length: count }, (_, i) => ({
    san: `m${i}`,
    fen: `fen-${i}`,
    uci: `uci-${i}`,
  }))

const makeLegalMoveHistory = (sans: string[]): MoveRecord[] => {
  const chess = new Chess()
  return sans.map((san) => {
    const move = chess.move(san)
    if (!move) throw new Error(`Illegal test move: ${san}`)
    return {
      san: move.san,
      fen: chess.fen(),
      uci: `${move.from}${move.to}${move.promotion ?? ''}`,
    }
  })
}

let coordinator: InstanceType<typeof GameAnalysisCoordinator>

beforeEach(() => {
  vi.useFakeTimers()
  useGameStore.setState({ ...initialStoreState }, true)
  gameAnalysisStore.getState().clearAll()
  lookupAnalysisCacheMock.mockReset()
  uploadSessionMovesMock.mockReset()
  truncateSessionMovesMock.mockReset()
  proveOpeningBoundaryMock.mockReset()
  truncateSessionMovesMock.mockImplementation(
    (_sessionId: string, request: {
      line_revision: number
      after_ply: number
    }) =>
      Promise.resolve({
        line_revision: request.line_revision + 1,
      }),
  )
  proveOpeningBoundaryMock.mockResolvedValue({
    line_revision: 0,
    probe_ply: 1,
    opening_middle_candidate_ply: 1,
    exhausted: false,
    state: 'baseline_pending',
    proof_verdict: 'passed',
  })
  // Default: cache misses, so the worker fallback is released. Tests that
  // exercise a trusted cache hit override this with `mockReturnValueOnce`.
  lookupAnalysisCacheMock.mockResolvedValue(new Map())
  coordinator = new GameAnalysisCoordinator()
})

afterEach(() => {
  coordinator.destroy()
  vi.useRealTimers()
})

describe('GameAnalysisCoordinator', () => {
  // ---------------------------------------------------------------
  // Issue #1: stale cache lookups must not leak into the new session
  // ---------------------------------------------------------------
  describe('session generation guard on cache lookups', () => {
    it('drops cache results that resolve after a session switch', async () => {
      coordinator.startSession('session-A')

      // Set up a deferred cache lookup promise we control
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      // Trigger an analysis which schedules a cache lookup
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)

      // Flush the debounced cache lookup timer
      vi.advanceTimersByTime(200)

      // Switch to a new session BEFORE the cache promise resolves
      coordinator.startSession('session-B')

      // Now resolve the old cache lookup
      const cacheResults = new Map([
        ['fen-0::e2e4', {
          move_san: 'e4',
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          played_eval: 25,
          best_eval: 25,
          eval_delta: 0,
          classification: 'best',
        }],
      ])
      resolveLookup(cacheResults)

      // Flush microtasks
      await vi.advanceTimersByTimeAsync(0)

      // Session-B's analysisMap should be empty — the stale result was dropped
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })
  })

  // ---------------------------------------------------------------
  // Issue #2: retries must use frozen payload, not current state
  // ---------------------------------------------------------------
  describe('incremental upload retry uses frozen payload', () => {
    it('retries with the original payload after session switch', async () => {
      coordinator.startSession('session-old')

      // Populate state for session-old
      const oldHistory = makeMoveHistory(2)
      useGameStore.setState({ moveHistory: oldHistory })
      gameAnalysisStore.getState().resolveAnalysis(0, {
        id: 'a0', move: 'uci-0', bestMove: 'uci-0',
        bestEval: 10, playedEval: 10, currentPositionEval: 10, playedEvalMate: null, currentPositionEvalMate: null,
        moveIndex: 0, delta: 0, classification: 'best',
        blunder: false, recordable: false,
      })

      // Mark index 0 dirty and trigger flush
      // Access private uploadState via the coordinator's flushPendingUploads path:
      // Resolve an analysis result which marks dirty + may trigger flush
      // Instead, directly call flushPendingUploads after manually dirtying

      // Simulate: coordinator resolved analysis and marked dirty during gameplay.
      // We need to trigger the incremental timer.
      // The coordinator's resolveAnalysisResult marks dirty, but we can't call it
      // directly. Instead, let the interval timer fire.
      // First, let's populate the upload state by doing an analyzeMove that resolves.
      // Easier approach: use the interval timer + upload failure + retry.

      // Make the first upload fail so we get a retry
      uploadSessionMovesMock.mockRejectedValueOnce(new Error('network'))

      // Advance the incremental upload timer (3s)
      // But first we need dirty indices. Let's manually trigger via the
      // public flushPendingUploads which calls flushIncrementalUpload.
      // The coordinator tracks dirty indices internally. We can't access them
      // without going through analysis resolution. Let's use a simpler approach:
      // call analyzeMove, fake the worker response, then test retry.

      // Actually, let's just test the core logic more directly by verifying
      // the upload mock receives the correct sessionId and payload on retry.

      // Reset and take a different approach: use the incremental upload timer
      coordinator.startSession('session-old')
      useGameStore.setState({ moveHistory: makeMoveHistory(2) })

      // Resolve analysis for index 0 — this marks it dirty in uploadState
      // We need to go through the coordinator's resolution path. The simplest
      // way is to trigger it via a cache hit.
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      vi.advanceTimersByTime(200) // flush cache debounce

      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0', 'reply-0'],
          played_eval: 10, best_eval: 10, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0) // resolve cache promise

      // index 0 should now be resolved and dirty
      expect(coordinator.store.getState().analysisMap.size).toBe(1)

      // Make upload fail
      uploadSessionMovesMock.mockRejectedValueOnce(new Error('network'))

      // Fire the 3-second incremental upload timer
      vi.advanceTimersByTime(3000)
      await vi.advanceTimersByTimeAsync(0) // flush upload promise rejection

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(uploadSessionMovesMock).toHaveBeenCalledWith(
        'session-old',
        expect.any(Array),
        expect.objectContaining({ signal: expect.any(Object) }),
      )

      // Capture the payload that was sent
      const firstPayload = uploadSessionMovesMock.mock.calls[0][1]

      // Now switch to a new session with DIFFERENT move history
      coordinator.startSession('session-new')
      useGameStore.setState({ moveHistory: makeMoveHistory(5) })
      gameAnalysisStore.getState().resolveAnalysis(0, {
        id: 'new-a0', move: 'DIFFERENT', bestMove: 'DIFFERENT',
        bestEval: 99, playedEval: 99, currentPositionEval: 99, playedEvalMate: null, currentPositionEvalMate: null,
        moveIndex: 0, delta: 0, classification: 'best',
        blunder: false, recordable: false,
      })

      // The retry for session-old should fire with exponential backoff (1s)
      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })
      vi.advanceTimersByTime(1500)
      await vi.advanceTimersByTimeAsync(0)

      // The retry should have been sent with the SAME payload as the first attempt
      // and to the OLD session ID, not the new one.
      const retryCalls = uploadSessionMovesMock.mock.calls.filter(
        (c) => c[0] === 'session-old',
      )
      expect(retryCalls.length).toBe(2) // original + retry
      expect(retryCalls[1][1]).toEqual(firstPayload) // same frozen payload
    })

    it('opts out of the opportunity recompute on incremental uploads (g-y90g)', async () => {
      coordinator.startSession('session-inc')
      useGameStore.setState({ moveHistory: makeMoveHistory(2) })

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      vi.advanceTimersByTime(200) // flush cache debounce
      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0', 'reply-0'],
          played_eval: 10, best_eval: 10, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0) // resolve cache promise

      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })

      // Fire the 3-second incremental upload timer
      vi.advanceTimersByTime(3000)
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      const options = uploadSessionMovesMock.mock.calls[0][2]
      // Tagged as an incremental upload (isolable from final_full/revert in
      // telemetry, g-upload-observe) and opts out of the opportunity recompute.
      expect(options).toEqual(
        expect.objectContaining({
          uploadKind: 'incremental',
          recomputeOpportunity: false,
        }),
      )
    })
  })

  describe('rewind replacement uploads', () => {
    it('re-uploads the kept moves at coordinates previously used by a discarded line (g-discard-branch-rows)', async () => {
      coordinator.startSession('session-rewind')
      uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 2 })

      const discardedHistory = makeLegalMoveHistory(['e4', 'e5', 'Nf3', 'Nc6'])
      useGameStore.setState({ moveHistory: discardedHistory })

      const settleWorkerMove = (
        requestId: string | undefined,
        move: string,
      ) => {
        expect(requestId).toBeTruthy()
        ;(coordinator as any).handleWorkerMessage({
          data: {
            type: 'analysis',
            id: requestId,
            move,
            bestMove: move,
            bestLine: null,
            bestEval: 10,
            playedEval: 10,
            playedEvalMate: null,
            delta: 0,
            classification: 'best',
          },
        })
      }

      const discardedWhiteId = coordinator.analyzeMove(
        discardedHistory[1].fen,
        discardedHistory[2].uci,
        'white',
        2,
        20,
      )
      const discardedBlackId = coordinator.analyzeMove(
        discardedHistory[2].fen,
        discardedHistory[3].uci,
        'black',
        3,
        20,
      )
      await vi.advanceTimersByTimeAsync(200)
      settleWorkerMove(discardedWhiteId, discardedHistory[2].uci)
      settleWorkerMove(discardedBlackId, discardedHistory[3].uci)

      await coordinator.flushPendingUploads()
      await vi.advanceTimersByTimeAsync(0)
      expect(uploadSessionMovesMock.mock.calls[0][1]).toEqual([
        expect.objectContaining({
          move_number: 2,
          color: 'white',
          move_san: 'Nf3',
        }),
        expect.objectContaining({
          move_number: 2,
          color: 'black',
          move_san: 'Nc6',
        }),
      ])

      coordinator.pruneFromMoveIndex(2)
      const keptHistory = makeLegalMoveHistory(['e4', 'e5', 'Bc4', 'Nf6'])
      useGameStore.setState({ moveHistory: keptHistory })

      const keptWhiteId = coordinator.analyzeMove(
        keptHistory[1].fen,
        keptHistory[2].uci,
        'white',
        2,
        20,
      )
      const keptBlackId = coordinator.analyzeMove(
        keptHistory[2].fen,
        keptHistory[3].uci,
        'black',
        3,
        20,
      )
      await vi.advanceTimersByTimeAsync(200)
      settleWorkerMove(keptWhiteId, keptHistory[2].uci)
      settleWorkerMove(keptBlackId, keptHistory[3].uci)

      await coordinator.flushPendingUploads()
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(uploadSessionMovesMock.mock.calls[1][1]).toEqual([
        expect.objectContaining({
          move_number: 2,
          color: 'white',
          move_san: 'Bc4',
          fen_before: keptHistory[1].fen,
          fen_after: keptHistory[2].fen,
        }),
        expect.objectContaining({
          move_number: 2,
          color: 'black',
          move_san: 'Nf6',
          fen_before: keptHistory[2].fen,
          fen_after: keptHistory[3].fen,
        }),
      ])
    })
  })

  describe('revision-fenced move-line transitions', () => {
    type PrivateUploadState = {
      uploadedIndices: Set<number>
      dirtyIndices: Set<number>
      uploadInFlight: boolean
      inFlightIndices: Set<number> | null
      abortController: AbortController | null
      uploadsEnabled: boolean
      lineSyncPaused: boolean
      lineRevision: number
      commitRevision: number
    }

    const uploadState = (): PrivateUploadState =>
      (coordinator as unknown as { uploadState: PrivateUploadState }).uploadState

    const resolve = (index: number, move: string) => {
      coordinator.store.getState().resolveAnalysis(index, {
        id: `analysis-${index}`,
        move,
        bestMove: move,
        bestEval: 10,
        playedEval: 10,
        currentPositionEval: 10,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: index,
        delta: 0,
        classification: 'best',
        blunder: false,
        recordable: false,
      })
    }

    it('publishes transition availability when a session starts', () => {
      const listener = vi.fn()
      coordinator.addLineSyncDiagnosticListener(listener)

      coordinator.startSession('session-line', 0)

      expect(coordinator.canTransitionMoveLine('session-line')).toBe(true)
      expect(listener).toHaveBeenCalledOnce()
    })

    it('publishes transition availability when terminal upload shutdown disables it', () => {
      coordinator.startSession('session-line', 0)
      const listener = vi.fn()
      coordinator.addLineSyncDiagnosticListener(listener)

      expect(coordinator.canTransitionMoveLine('session-line')).toBe(true)
      coordinator.stopSessionUploads()

      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)
      expect(listener).toHaveBeenCalledOnce()
    })

    it('saves moves and allows a takeback again once stopped uploads resume', async () => {
      coordinator.startSession('session-line', 5)
      const history = makeLegalMoveHistory(['e4', 'e5', 'Nf3'])
      useGameStore.setState({ moveHistory: history })
      resolve(0, history[0].uci)
      resolve(1, history[1].uci)
      uploadState().uploadedIndices.add(0)
      const stopped = uploadState()
      coordinator.stopSessionUploads()
      const listener = vi.fn()
      coordinator.addLineSyncDiagnosticListener(listener)
      uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 1, line_revision: 5 })

      coordinator.resumeSessionUploads('session-line')

      expect(coordinator.canTransitionMoveLine('session-line')).toBe(true)
      expect(listener).toHaveBeenCalledOnce()
      // Callbacks of the aborted uploads hold the old state, which stays stopped.
      expect(stopped.uploadsEnabled).toBe(false)
      expect(uploadState()).not.toBe(stopped)

      // Only the row that is not known to be saved goes out again.
      await coordinator.flushPendingUploads()
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      const [sessionId, moves, options] = uploadSessionMovesMock.mock.calls[0]
      expect(sessionId).toBe('session-line')
      expect(moves).toEqual([
        expect.objectContaining({ move_number: 1, color: 'black' }),
      ])
      expect(options).toMatchObject({ uploadKind: 'incremental', lineRevision: 5 })
    })

    it('does not resume another session or one stopped by a move-line conflict', () => {
      coordinator.startSession('session-line', 5)
      coordinator.stopSessionUploads()
      coordinator.resumeSessionUploads('someone-else')
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)

      uploadState().lineSyncPaused = true
      coordinator.resumeSessionUploads('session-line')
      expect(uploadState().uploadsEnabled).toBe(false)
    })

    it('aborts the old epoch, restores an analyzed in-flight survivor, then uploads it on the acknowledged revision', async () => {
      coordinator.startSession('session-line', 5)
      const history = makeLegalMoveHistory(['e4', 'e5'])
      useGameStore.setState({ moveHistory: history })
      resolve(1, history[1].uci)

      const old = uploadState()
      old.uploadedIndices.add(0)
      old.uploadInFlight = true
      old.inFlightIndices = new Set([1])
      old.abortController = new AbortController()
      const abort = vi.spyOn(old.abortController, 'abort')
      uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 1, line_revision: 6 })

      expect(coordinator.transitionMoveLine(2)).toBe(true)
      expect(abort).toHaveBeenCalledOnce()
      expect(uploadState()).not.toBe(old)
      expect(uploadState().uploadedIndices).toEqual(new Set([0]))
      expect(uploadState().dirtyIndices).toEqual(new Set([1]))
      expect(uploadState().lineSyncPaused).toBe(true)
      expect(truncateSessionMovesMock.mock.calls[0][1]).toEqual(
        expect.objectContaining({ line_revision: 5, after_ply: 2 }),
      )

      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.getLineRevision('session-line')).toBe(6)
      expect(uploadState().lineSyncPaused).toBe(false)
      expect(uploadSessionMovesMock).toHaveBeenCalledOnce()
      expect(uploadSessionMovesMock.mock.calls[0][2]).toEqual(
        expect.objectContaining({ lineRevision: 6 }),
      )
    })

    it('drops an old upload success before it can mutate the replacement epoch', async () => {
      coordinator.startSession('session-line', 0)
      const history = makeLegalMoveHistory(['e4'])
      useGameStore.setState({ moveHistory: history })
      resolve(0, history[0].uci)
      uploadState().dirtyIndices.add(0)

      let finishOld!: () => void
      uploadSessionMovesMock.mockReturnValueOnce(
        new Promise((resolveUpload) => {
          finishOld = () => resolveUpload({ moves_inserted: 1, line_revision: 0 })
        }),
      )
      truncateSessionMovesMock.mockReturnValueOnce(new Promise(() => {}))
      await coordinator.flushPendingUploads()
      const old = uploadState()
      expect(old.uploadInFlight).toBe(true)

      coordinator.transitionMoveLine(1)
      const replacement = uploadState()
      finishOld()
      await vi.advanceTimersByTimeAsync(0)

      expect(replacement.uploadedIndices).toEqual(new Set())
      expect(replacement.commitRevision).toBe(0)
      expect(replacement.lineSyncPaused).toBe(true)
    })

    it('fails a lost response closed without retrying or exposing a revision', async () => {
      coordinator.startSession('session-line', 2)
      truncateSessionMovesMock.mockRejectedValueOnce(new Error('offline'))

      expect(coordinator.transitionMoveLine(0)).toBe(true)
      await vi.advanceTimersByTimeAsync(0)
      await vi.advanceTimersByTimeAsync(60_000)

      expect(truncateSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(coordinator.getLineRevision('session-line')).toBeNull()
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)
      expect(coordinator.getLineSyncDiagnostic()).toBe('move_line_sync_failed')
      expect(uploadState().lineSyncPaused).toBe(true)
    })

    it('disables a second takeback until the single transition is acknowledged', async () => {
      coordinator.startSession('session-line', 0)
      let finish!: (value: { line_revision: number }) => void
      truncateSessionMovesMock.mockReturnValueOnce(
        new Promise((resolve) => { finish = resolve }),
      )

      expect(coordinator.transitionMoveLine(3)).toBe(true)
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)
      expect(coordinator.transitionMoveLine(1)).toBe(false)
      expect(truncateSessionMovesMock).toHaveBeenCalledTimes(1)

      finish({ line_revision: 1 })
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(true)
      expect(coordinator.getLineRevision('session-line')).toBe(1)

      expect(coordinator.transitionMoveLine(1)).toBe(true)
      await vi.advanceTimersByTimeAsync(0)
      expect(truncateSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(truncateSessionMovesMock.mock.calls[1][1]).toEqual({
        line_revision: 1,
        after_ply: 1,
      })
    })

    it('fails an inconsistent acknowledgement closed without adopting it', async () => {
      coordinator.startSession('session-line', 2)
      truncateSessionMovesMock.mockResolvedValueOnce({ line_revision: 4 })

      coordinator.transitionMoveLine(0)
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getLineRevision('session-line')).toBeNull()
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)
      expect(coordinator.getLineSyncDiagnostic()).toBe('move_line_sync_failed')
      expect(uploadState().lineRevision).toBe(2)
    })

    it('aborts and forgets the transition when a new session starts', async () => {
      coordinator.startSession('session-line', 0)
      let signal: AbortSignal | undefined
      truncateSessionMovesMock.mockImplementationOnce(
        (_sessionId: string, _request: unknown, options?: { signal?: AbortSignal }) => {
          signal = options?.signal
          return new Promise(() => {})
        },
      )

      coordinator.transitionMoveLine(0)
      coordinator.startSession('session-next', 7)

      expect(signal?.aborted).toBe(true)
      expect(coordinator.canTransitionMoveLine('session-line')).toBe(false)
      expect(coordinator.getLineRevision('session-next')).toBe(7)
      expect(coordinator.getLineSyncDiagnostic()).toBeNull()
    })
  })

  describe('incremental upload commit revision', () => {
    type TestUploadState = {
      dirtyIndices: Set<number>
    }

    const uploadState = (): TestUploadState =>
      (coordinator as unknown as { uploadState: TestUploadState }).uploadState

    const seedResolvedHistory = (count: number) => {
      useGameStore.setState({ moveHistory: makeMoveHistory(count) })
      for (let index = 0; index < count; index += 1) {
        coordinator.store.getState().resolveAnalysis(index, {
          id: `analysis-${index}`,
          move: `uci-${index}`,
          bestMove: `uci-${index}`,
          bestEval: 10,
          playedEval: 10,
          currentPositionEval: 10,
          playedEvalMate: null,
          currentPositionEvalMate: null,
          moveIndex: index,
          delta: 0,
          classification: 'best',
          blunder: false,
          recordable: false,
        })
      }
    }

    const flushIndices = (...indices: number[]) => {
      for (const index of indices) uploadState().dirtyIndices.add(index)
      return coordinator.flushPendingUploads()
    }

    it('publishes once after a current idempotent batch fulfills and resets for a new session', async () => {
      coordinator.startSession('session-commit')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      let resolveUpload!: (value: { moves_inserted: number }) => void
      uploadSessionMovesMock.mockReturnValueOnce(new Promise((resolve) => {
        resolveUpload = resolve
      }))

      await flushIndices(0)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(coordinator.getUploadCommitRevision('session-commit')).toBe(0)
      expect(listener).not.toHaveBeenCalled()

      // moves_inserted=0 is still a fulfilled durable upsert request.
      resolveUpload({ moves_inserted: 0 })
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.getUploadCommitRevision('session-commit')).toBe(1)
      expect(listener).toHaveBeenCalledTimes(1)

      coordinator.startSession('session-next')
      expect(coordinator.getUploadCommitRevision('session-commit')).toBe(0)
      expect(coordinator.getUploadCommitRevision('session-next')).toBe(0)
    })

    it('publishes only on the eventual success of a failed frozen-payload retry', async () => {
      coordinator.startSession('session-retry')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      uploadSessionMovesMock
        .mockRejectedValueOnce(new Error('network'))
        .mockResolvedValueOnce({ moves_inserted: 1 })

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.getUploadCommitRevision('session-retry')).toBe(0)
      expect(listener).not.toHaveBeenCalled()

      await vi.advanceTimersByTimeAsync(1000)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(coordinator.getUploadCommitRevision('session-retry')).toBe(1)
      expect(listener).toHaveBeenCalledTimes(1)
    })

    it('proves an echoed opening hint only after the full prefix is acknowledged', async () => {
      coordinator.startSession('session-boundary')
      seedResolvedHistory(3)
      uploadSessionMovesMock.mockResolvedValue({
        moves_inserted: 1,
        line_revision: 0,
        opening_phase_protocol_version: 1,
        opening_phase_probe_ply: 3,
        opening_phase_exhausted: false,
      })
      proveOpeningBoundaryMock.mockResolvedValueOnce({
        line_revision: 0,
        probe_ply: 3,
        opening_middle_candidate_ply: 3,
        exhausted: false,
        state: 'baseline_pending',
        proof_verdict: 'passed',
      })

      await flushIndices(2)
      await vi.advanceTimersByTimeAsync(0)
      expect(proveOpeningBoundaryMock).not.toHaveBeenCalled()

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)
      expect(proveOpeningBoundaryMock).not.toHaveBeenCalled()

      await flushIndices(1)
      await vi.advanceTimersByTimeAsync(0)
      expect(proveOpeningBoundaryMock).toHaveBeenCalledOnce()
      expect(proveOpeningBoundaryMock).toHaveBeenCalledWith(
        'session-boundary',
        { line_revision: 0, probe_ply: 3 },
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      )
    })

    it('publishes only a marker-plus-token echo to boundary subscribers', async () => {
      coordinator.startSession('session-boundary-live')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addOpeningBoundaryListener(listener)
      uploadSessionMovesMock.mockResolvedValueOnce({
        moves_inserted: 1,
        line_revision: 0,
        opening_phase_protocol_version: 1,
        opening_phase_probe_ply: 1,
        opening_middle_candidate_ply: 1,
        opening_middle_ply: 1,
        opening_delta_token: 'a'.repeat(64),
        opening_phase_exhausted: false,
      })

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getOpeningBoundarySnapshot('session-boundary-live')).toEqual({
        sessionId: 'session-boundary-live',
        openingMiddlePly: 1,
        reconciliationToken: 'a'.repeat(64),
        transitionRevision: expect.any(Number),
      })
      expect(listener).toHaveBeenCalled()

      coordinator.stopSessionUploads()
      expect(coordinator.getOpeningBoundarySnapshot('session-boundary-live')).toBeNull()
    })

    it('notifies once when a switch-off candidate clears proof state, not on every echo', () => {
      coordinator.startSession('session-boundary-shadow')
      const uploadState = (coordinator as any).uploadState
      ;(coordinator as any).openingBoundaryState = {
        sessionId: 'session-boundary-shadow',
        generation: uploadState.generation,
        lineEpoch: uploadState.lineEpoch,
        lineRevision: uploadState.lineRevision,
        probePly: 17,
        transitionRevision: 1,
        openingMiddlePly: null,
        reconciliationToken: null,
        exhausted: false,
        settled: true,
        inFlight: false,
        controller: null,
      }
      const listener = vi.fn()
      coordinator.addOpeningBoundaryListener(listener)
      const candidateEcho = {
        moves_inserted: 1,
        line_revision: 0,
        opening_phase_protocol_version: 1,
        opening_middle_candidate_ply: 17,
        opening_phase_exhausted: false,
      }

      ;(coordinator as any).observeOpeningBoundaryEcho(
        uploadState,
        candidateEcho,
      )
      expect(listener).toHaveBeenCalledOnce()
      expect((coordinator as any).openingBoundaryState).toBeNull()

      ;(coordinator as any).observeOpeningBoundaryEcho(
        uploadState,
        candidateEcho,
      )
      expect(listener).toHaveBeenCalledOnce()
    })

    it('aborts and fences an opening proof immediately on local takeback', async () => {
      coordinator.startSession('session-boundary-rewind')
      seedResolvedHistory(1)
      uploadSessionMovesMock.mockResolvedValueOnce({
        moves_inserted: 1,
        line_revision: 0,
        opening_phase_protocol_version: 1,
        opening_phase_probe_ply: 1,
        opening_phase_exhausted: false,
      })
      let proofSignal: AbortSignal | undefined
      let resolveProof!: (value: {
        line_revision: number
        exhausted: boolean
        state: 'baseline_pending'
      }) => void
      proveOpeningBoundaryMock.mockImplementationOnce(
        (_sessionId: string, _request: unknown, options?: { signal?: AbortSignal }) => {
          proofSignal = options?.signal
          return new Promise((resolve) => { resolveProof = resolve })
        },
      )

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)
      expect(proveOpeningBoundaryMock).toHaveBeenCalledOnce()

      expect(coordinator.transitionMoveLine(0)).toBe(true)
      expect(proofSignal?.aborted).toBe(true)
      resolveProof({
        line_revision: 0,
        exhausted: false,
        state: 'baseline_pending',
      })
      await vi.advanceTimersByTimeAsync(0)

      expect((coordinator as any).openingBoundaryState).toBeNull()
      expect(proveOpeningBoundaryMock).toHaveBeenCalledTimes(1)
    })

    it('stops a permanent identity conflict without retrying the unchanged payload', async () => {
      coordinator.startSession('session-identity')
      seedResolvedHistory(1)
      // A prior, non-pausing conflict may already have surfaced this diagnostic.
      // The later incremental conflict must still publish its pause-state change.
      ;(coordinator as any).setLineSyncDiagnostic('move_line_sync_failed')
      const lineSyncListener = vi.fn()
      coordinator.addLineSyncDiagnosticListener(lineSyncListener)
      uploadSessionMovesMock.mockRejectedValueOnce({
        status: 409,
        details: {
          error_code: 'MOVE_LINE_IDENTITY_CONFLICT',
          move_number: 1,
          color: 'white',
        },
      })

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.getLineSyncDiagnostic()).toBe(
        'move_line_sync_failed',
      )
      expect(coordinator.canTransitionMoveLine('session-identity')).toBe(false)
      expect(lineSyncListener).toHaveBeenCalledOnce()

      await vi.advanceTimersByTimeAsync(120_000)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(coordinator.getLineSyncDiagnostic()).toBe(
        'move_line_sync_failed',
      )
      expect(coordinator.getUploadCommitRevision('session-identity')).toBe(0)
    })

    it.each([401, 422])(
      'keeps retrying a generic %s response without raising a line-sync diagnostic',
      async (status) => {
        coordinator.startSession(`session-http-${status}`)
        seedResolvedHistory(1)
        uploadSessionMovesMock
          .mockRejectedValueOnce({ status })
          .mockResolvedValueOnce({ moves_inserted: 1 })

        await flushIndices(0)
        await vi.advanceTimersByTimeAsync(0)
        expect(coordinator.getLineSyncDiagnostic()).toBeNull()
        expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)

        await vi.advanceTimersByTimeAsync(1000)
        expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
        expect(
          coordinator.getUploadCommitRevision(`session-http-${status}`),
        ).toBe(1)
      },
    )

    it('does not publish a request that fulfills after uploads stop', async () => {
      coordinator.startSession('session-stopped')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      let resolveUpload!: (value: { moves_inserted: number }) => void
      uploadSessionMovesMock.mockReturnValueOnce(new Promise((resolve) => {
        resolveUpload = resolve
      }))

      await flushIndices(0)
      coordinator.stopSessionUploads()
      resolveUpload({ moves_inserted: 1 })
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getUploadCommitRevision('session-stopped')).toBe(0)
      expect(listener).not.toHaveBeenCalled()
    })

    it('does not publish an aborted request', async () => {
      coordinator.startSession('session-aborted')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      uploadSessionMovesMock.mockImplementationOnce(
        (_sessionId: string, _payload: unknown, options: { signal: AbortSignal }) =>
          new Promise((_resolve, reject) => {
            options.signal.addEventListener('abort', () => {
              reject(new DOMException('aborted', 'AbortError'))
            })
          }),
      )

      await flushIndices(0)
      coordinator.stopSessionUploads()
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getUploadCommitRevision('session-aborted')).toBe(0)
      expect(listener).not.toHaveBeenCalled()
    })

    it('does not publish when dirty indices build no payload', async () => {
      coordinator.startSession('session-empty')
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)

      await flushIndices(0)
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).not.toHaveBeenCalled()
      expect(coordinator.getUploadCommitRevision('session-empty')).toBe(0)
      expect(listener).not.toHaveBeenCalled()
    })

    it('advances monotonically for consecutive batches drained after an in-flight success', async () => {
      coordinator.startSession('session-drain-current')
      seedResolvedHistory(5)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      let resolveFirst!: (value: { moves_inserted: number }) => void
      uploadSessionMovesMock
        .mockReturnValueOnce(new Promise((resolve) => {
          resolveFirst = resolve
        }))
        .mockResolvedValueOnce({ moves_inserted: 4 })

      await flushIndices(0)
      // Four new dirty rows reach the threshold while batch one is in flight.
      for (const index of [1, 2, 3, 4]) uploadState().dirtyIndices.add(index)
      resolveFirst({ moves_inserted: 1 })
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(coordinator.getUploadCommitRevision('session-drain-current')).toBe(2)
      expect(listener).toHaveBeenCalledTimes(2)
    })

    it('ignores a late completion from a replaced different-id upload state', async () => {
      coordinator.startSession('session-old')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      let resolveUpload!: (value: { moves_inserted: number }) => void
      uploadSessionMovesMock.mockReturnValueOnce(new Promise((resolve) => {
        resolveUpload = resolve
      }))

      await flushIndices(0)
      coordinator.startSession('session-new')
      listener.mockClear() // Ignore lifecycle snapshot installation notices.
      resolveUpload({ moves_inserted: 1 })
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getUploadCommitRevision('session-old')).toBe(0)
      expect(coordinator.getUploadCommitRevision('session-new')).toBe(0)
      expect(listener).not.toHaveBeenCalled()
    })

    it('ignores a late completion from a replaced same-id upload state', async () => {
      coordinator.startSession('session-same')
      seedResolvedHistory(1)
      const listener = vi.fn()
      coordinator.addUploadCommitListener(listener)
      let resolveUpload!: (value: { moves_inserted: number }) => void
      uploadSessionMovesMock.mockReturnValueOnce(new Promise((resolve) => {
        resolveUpload = resolve
      }))

      await flushIndices(0)
      coordinator.startSession('session-same')
      listener.mockClear()
      resolveUpload({ moves_inserted: 1 })
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.getUploadCommitRevision('session-same')).toBe(0)
      expect(listener).not.toHaveBeenCalled()
    })

    it('removes an unsubscribed callback', () => {
      coordinator.startSession('session-unsubscribe')
      const listener = vi.fn()
      const unsubscribe = coordinator.addUploadCommitListener(listener)
      unsubscribe()

      coordinator.startSession('session-replacement')
      expect(listener).not.toHaveBeenCalled()
    })
  })

  describe('drill upload response handling', () => {
    it('does not mutate drill state from upload response failure metadata', async () => {
      coordinator.startSession('session-drill')
      useGameStore.setState({
        sessionId: 'session-drill',
        drillState: 'active',
        drillTerminalReason: null,
        moveHistory: makeMoveHistory(1),
      })

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'best-0', best_move_san: 'b0',
          best_line_uci: ['best-0', 'reply-0'],
          played_eval: 10, best_eval: 50, eval_delta: 40, classification: 'mistake',
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      uploadSessionMovesMock.mockResolvedValueOnce({
        moves_inserted: 1,
        drill_state: 'failed',
        drill_terminal_reason: 'accuracy',
      })
      vi.advanceTimersByTime(3000)
      await vi.advanceTimersByTimeAsync(0)

      expect(useGameStore.getState().drillState).toBe('active')
      expect(useGameStore.getState().drillTerminalReason).toBeNull()
    })
  })

  describe('waitForAnalysis', () => {
    it('resolves immediately from cached analysis', async () => {
      coordinator.startSession('session-wait')
      coordinator.store.getState().resolveAnalysis(0, {
        id: 'cached',
        move: 'e2e4',
        bestMove: 'e2e4',
        bestEval: 10,
        playedEval: 10,
        currentPositionEval: 10,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 0,
        classification: 'best',
        blunder: false,
        recordable: false,
      })

      await expect(coordinator.waitForAnalysis(0)).resolves.toMatchObject({ id: 'cached' })
    })

    it('resolves when the pending worker result arrives', async () => {
      coordinator.startSession('session-wait')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: 20,
          playedEval: 20,
          delta: 0,
          classification: 'best',
        },
      })

      // Worker result is buffered until the cache settles; flush the (missing)
      // cache lookup to release the buffered fallback.
      await vi.advanceTimersByTimeAsync(200)

      await expect(pending).resolves.toMatchObject({ id: requestId, move: 'e2e4' })
    })

    it('propagates a worker mate count into the resolved analysis', async () => {
      coordinator.startSession('session-mate')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: 10000,
          playedEval: 10000,
          playedEvalMate: 2,
          bestEvalMate: 2,
          delta: 0,
          classification: 'best',
        },
      })

      await vi.advanceTimersByTimeAsync(200)

      await expect(pending).resolves.toMatchObject({
        playedEvalMate: 2,
        currentPositionEvalMate: 2,
      })
    })

    it('flips a cached white-relative mate count to player-relative for black', async () => {
      lookupAnalysisCacheMock.mockReturnValueOnce(
        Promise.resolve(new Map([
          ['fen-1::d7d5', {
            move_san: 'd5',
            best_move_uci: 'd7d5',
            best_move_san: 'd5',
            best_line_uci: ['d7d5', 'g1f3'],
            played_eval: -9980,
            played_eval_mate: -2,
            best_eval: -9980,
            eval_delta: 0,
            classification: 'best',
            position_trusted: true,
          move_trusted: true,
          }],
        ])),
      )

      coordinator.startSession('session-cached-mate')
      // Black move at ply 1.
      coordinator.analyzeMove('fen-1', 'd7d5', 'black', 1, 20)
      const pending = coordinator.waitForAnalysis(1)

      // Flush the debounced cache lookup + its resolution microtask.
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      await expect(pending).resolves.toMatchObject({
        playedEvalMate: 2,
        currentPositionEvalMate: 2,
      })
    })

    it('rejects when analysis is unavailable or the session changes', async () => {
      coordinator.startSession('session-wait')
      await expect(coordinator.waitForAnalysis(4)).rejects.toThrow(/not scheduled/i)

      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)
      coordinator.startSession('session-next')

      await expect(pending).rejects.toThrow(/session changed/i)
    })
  })

  // ---------------------------------------------------------------
  // g-2nrn: bounded tail wait for the terminal full-history upload
  // ---------------------------------------------------------------
  describe('settleWithin (bounded tail wait)', () => {
    const waiterCount = (moveIndex: number) =>
      ((coordinator as any).analysisWaiters.get(moveIndex)?.size ?? 0) as number

    it('returns without arming a timer when every index is already resolved', async () => {
      coordinator.startSession('session-settled')
      coordinator.store.getState().resolveAnalysis(0, {
        id: 'cached', move: 'e2e4', bestMove: 'e2e4', bestEval: 10, playedEval: 10,
        currentPositionEval: 10, playedEvalMate: null, currentPositionEvalMate: null,
        moveIndex: 0, delta: 0, classification: 'best', blunder: false, recordable: false,
      })

      const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout')
      await coordinator.settleWithin([0], 300)

      // The common fully-settled tail must add zero latency.
      expect(setTimeoutSpy).not.toHaveBeenCalled()
      setTimeoutSpy.mockRestore()
    })

    it('returns as soon as the pending analysis settles, before the budget', async () => {
      coordinator.startSession('session-settle-fast')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      let done = false
      const wait = coordinator.settleWithin([0], 300).then(() => { done = true })

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id: requestId, move: 'e2e4', bestMove: 'e2e4',
          bestEval: 20, playedEval: 20, delta: 0, classification: 'best',
        },
      })
      await vi.advanceTimersByTimeAsync(200) // release the buffered fallback
      await wait

      expect(done).toBe(true)
      expect(waiterCount(0)).toBe(0)
    })

    it('gives up at the budget and deregisters its waiter', async () => {
      coordinator.startSession('session-settle-slow')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const wait = coordinator.settleWithin([0], 300)

      // Nothing settles within the budget.
      await vi.advanceTimersByTimeAsync(300)
      await expect(wait).resolves.toBeUndefined()

      // The whole point of putting the bound INSIDE the coordinator: a
      // Promise.race at the call site would strand this waiter for the rest of
      // the session.
      expect(waiterCount(0)).toBe(0)

      // A late resolution must still land in analysisMap and must not throw
      // into the abandoned waiter.
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id: requestId, move: 'e2e4', bestMove: 'e2e4',
          bestEval: 20, playedEval: 20, delta: 0, classification: 'best',
        },
      })
      await vi.advanceTimersByTimeAsync(200)
      expect(coordinator.store.getState().analysisMap.get(0)).toMatchObject({ id: requestId })
    })

    it('never rejects — a never-scheduled index returns immediately', async () => {
      coordinator.startSession('session-unscheduled')
      const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout')

      // waitForAnalysis would reject SYNCHRONOUSLY here; settleWithin must not,
      // and must not burn the budget waiting for something that will never come.
      await expect(coordinator.settleWithin([7], 300)).resolves.toBeUndefined()
      expect(setTimeoutSpy).not.toHaveBeenCalled()
      setTimeoutSpy.mockRestore()
    })

    it('never rejects when the analysis fails', async () => {
      coordinator.startSession('session-settle-fail')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const wait = coordinator.settleWithin([0], 300)

      ;(coordinator as any).handleWorkerMessage({
        data: { type: 'error', id: requestId, message: 'engine exploded' },
      })
      await vi.advanceTimersByTimeAsync(200)

      await expect(wait).resolves.toBeUndefined()
    })

    it('does not wait when the worker is already in an error state', async () => {
      coordinator.startSession('session-settle-dead')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      coordinator.store.getState().setStatus('error')

      const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout')
      await expect(coordinator.settleWithin([0], 300)).resolves.toBeUndefined()
      expect(setTimeoutSpy).not.toHaveBeenCalled()
      setTimeoutSpy.mockRestore()
    })
  })

  describe('late evaluation repair after final_full', () => {
    it('preserves a live request and reschedules a settled scoreless row', async () => {
      coordinator.startSession('session-repair')
      const firstRequestId = coordinator.analyzeMove(
        'fen-before-1',
        'e2e4',
        'white',
        1,
        20,
      )!
      const { generation } = coordinator.getEpoch()

      expect(
        coordinator.ensurePendingAnalysis(
          'session-repair',
          generation,
          1,
          'fen-before-1',
          'e2e4',
          'white',
          20,
        ),
      ).toBe(true)
      expect((coordinator as any).latestRequestIds.get(1)).toBe(firstRequestId)

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: firstRequestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: null,
          playedEval: null,
          playedEvalMate: null,
          delta: null,
          classification: null,
        },
      })
      await vi.advanceTimersByTimeAsync(200)
      expect(coordinator.store.getState().analysisMap.get(1)).toMatchObject({
        playedEval: null,
        playedEvalMate: null,
      })

      expect(
        coordinator.ensurePendingAnalysis(
          'session-repair',
          generation,
          1,
          'fen-before-1',
          'e2e4',
          'white',
          20,
        ),
      ).toBe(true)
      expect((coordinator as any).latestRequestIds.get(1)).not.toBe(firstRequestId)
      expect(coordinator.store.getState().analysisMap.has(1)).toBe(false)
    })

    it('tracks and releases multiple move-index repairs independently', async () => {
      uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 1 })
      coordinator.startSession('session-repair')
      const history = makeLegalMoveHistory(['e4', 'e5', 'Nf3'])
      useGameStore.setState({ moveHistory: history })
      const firstRequestId = coordinator.analyzeMove(
        new Chess().fen(),
        history[0].uci,
        'white',
        0,
        20,
      )!
      const secondRequestId = coordinator.analyzeMove(
        history[0].fen,
        history[1].uci,
        'black',
        1,
        20,
      )!
      coordinator.stopSessionUploads()
      const { generation } = coordinator.getEpoch()

      expect(
        coordinator.armLateEvaluationRepair(
          'session-repair', generation, 0, history, 'final-request-123',
        ),
      ).toBe(true)
      expect(
        coordinator.armLateEvaluationRepair(
          'session-repair', generation, 1, history, 'final-request-123',
        ),
      ).toBe(true)
      coordinator.releaseLateEvaluationRepair('session-repair', generation)

      for (const [id, move, bestEval, playedEval] of [
        [firstRequestId, history[0].uci, 24, 18],
        [secondRequestId, history[1].uci, 12, 8],
      ] as const) {
        ;(coordinator as any).handleWorkerMessage({
          data: {
            type: 'analysis',
            id,
            move,
            bestMove: move,
            bestEval,
            playedEval,
            playedEvalMate: null,
            delta: bestEval - playedEval,
            classification: 'excellent',
          },
        })
      }
      await vi.advanceTimersByTimeAsync(200)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(uploadSessionMovesMock.mock.calls.map((call) => call[1][0])).toEqual([
        expect.objectContaining({ move_number: 1, color: 'white', eval_cp: 18 }),
        expect.objectContaining({ move_number: 1, color: 'black', eval_cp: 8 }),
      ])
      expect(uploadSessionMovesMock.mock.calls.map((call) => call[2])).toEqual([
        expect.objectContaining({
          uploadKind: 'late_eval_repair',
          finalClientRequestId: 'final-request-123',
        }),
        expect.objectContaining({
          uploadKind: 'late_eval_repair',
          finalClientRequestId: 'final-request-123',
        }),
      ])
    })

    const prepareRepair = () => {
      coordinator.startSession('session-repair')
      const history = makeMoveHistory(3)
      useGameStore.setState({ moveHistory: history })
      const requestId = coordinator.analyzeMove(
        'fen-before-1',
        'e2e4',
        'white',
        1,
        20,
      )!
      coordinator.stopSessionUploads()
      const { generation } = coordinator.getEpoch()
      expect(
        coordinator.armLateEvaluationRepair(
          'session-repair',
          generation,
          1,
          history,
          'final-request-123',
        ),
      ).toBe(true)
      return { generation, history, requestId }
    }

    const resolveWorker = async (requestId: string) => {
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: 24,
          playedEval: 18,
          delta: 6,
          classification: 'excellent',
        },
      })
      await vi.advanceTimersByTimeAsync(200)
    }

    it('holds a late real result until the final upload barrier is released', async () => {
      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })
      const { generation, requestId } = prepareRepair()

      await resolveWorker(requestId)
      expect(uploadSessionMovesMock).not.toHaveBeenCalled()

      coordinator.releaseLateEvaluationRepair('session-repair', generation)
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(uploadSessionMovesMock).toHaveBeenCalledWith(
        'session-repair',
        [
          expect.objectContaining({
            move_number: 1,
            color: 'black',
            eval_cp: 18,
            eval_mate: null,
          }),
        ],
        expect.objectContaining({
          uploadKind: 'late_eval_repair',
          finalClientRequestId: 'final-request-123',
          recomputeOpportunity: false,
        }),
      )
    })

    it('uploads when the real result resolves after the barrier is released', async () => {
      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })
      const { generation, requestId } = prepareRepair()
      coordinator.releaseLateEvaluationRepair('session-repair', generation)

      await resolveWorker(requestId)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      expect(uploadSessionMovesMock.mock.calls[0][2]).toMatchObject({
        uploadKind: 'late_eval_repair',
      })
    })

    it('retries idempotently with the same frozen session and payload', async () => {
      uploadSessionMovesMock
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce({ moves_inserted: 1 })
      const { generation, requestId } = prepareRepair()
      coordinator.releaseLateEvaluationRepair('session-repair', generation)

      await resolveWorker(requestId)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      const firstPayload = uploadSessionMovesMock.mock.calls[0][1]

      // A mutable-store change after staging cannot alter the retry.
      useGameStore.setState({ moveHistory: makeMoveHistory(7) })
      await vi.advanceTimersByTimeAsync(1000)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(uploadSessionMovesMock.mock.calls[1][0]).toBe('session-repair')
      expect(uploadSessionMovesMock.mock.calls[1][1]).toEqual(firstPayload)
    })

    it('gives up after six failed attempts instead of retrying for the page lifetime', async () => {
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
      try {
        uploadSessionMovesMock.mockRejectedValue(
          Object.assign(new Error('receipt unavailable'), { status: 409 }),
        )
        const { generation, requestId } = prepareRepair()
        coordinator.releaseLateEvaluationRepair('session-repair', generation)

        await resolveWorker(requestId)
        await vi.advanceTimersByTimeAsync(120_000)

        expect(uploadSessionMovesMock).toHaveBeenCalledTimes(6)
        expect(consoleError).toHaveBeenCalledTimes(1)

        await vi.advanceTimersByTimeAsync(10 * 60_000)
        expect(uploadSessionMovesMock).toHaveBeenCalledTimes(6)
      } finally {
        consoleError.mockRestore()
      }
    })

    it('aborts an in-flight old-session repair on session replacement', async () => {
      uploadSessionMovesMock.mockReturnValueOnce(new Promise(() => {}))
      const { generation, requestId } = prepareRepair()
      coordinator.releaseLateEvaluationRepair('session-repair', generation)
      await resolveWorker(requestId)

      const signal = uploadSessionMovesMock.mock.calls[0][2]?.signal as AbortSignal
      expect(signal.aborted).toBe(false)

      coordinator.startSession('session-next')

      expect(signal.aborted).toBe(true)
      await vi.advanceTimersByTimeAsync(30_000)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
    })

    it('sends nothing when the armed analysis fails', async () => {
      const { generation, requestId } = prepareRepair()

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'error',
          id: requestId,
          message: 'engine exploded',
        },
      })
      coordinator.releaseLateEvaluationRepair('session-repair', generation)
      await vi.advanceTimersByTimeAsync(30_000)

      expect(uploadSessionMovesMock).not.toHaveBeenCalled()
    })

    it('does not dispatch twice when the same worker result is delivered twice', async () => {
      uploadSessionMovesMock.mockResolvedValue({ moves_inserted: 1 })
      const { generation, requestId } = prepareRepair()
      coordinator.releaseLateEvaluationRepair('session-repair', generation)

      await resolveWorker(requestId)
      await resolveWorker(requestId)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
    })

    it('aborts an in-flight repair when the coordinator is destroyed', async () => {
      uploadSessionMovesMock.mockReturnValueOnce(new Promise(() => {}))
      const { generation, requestId } = prepareRepair()
      coordinator.releaseLateEvaluationRepair('session-repair', generation)
      await resolveWorker(requestId)

      const signal = uploadSessionMovesMock.mock.calls[0][2]?.signal as AbortSignal
      expect(signal.aborted).toBe(false)

      coordinator.destroy()

      expect(signal.aborted).toBe(true)
      await vi.advanceTimersByTimeAsync(30_000)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
    })
  })

  // ---------------------------------------------------------------
  // g-position-analysis Phase 6: drill-truth side channel
  // ---------------------------------------------------------------
  describe('waitForDrillGrade (drill-truth side channel)', () => {
    const sendWorker = (
      requestId: string | undefined,
      over: Record<string, unknown> = {},
    ) => {
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: 0,
          playedEval: 0,
          delta: 0,
          classification: 'good',
          ...over,
        },
      })
    }

    it('strictness-0 position-only hit: passes the exact best move without publishing', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          move_san: null, best_move_uci: 'c2c4', best_move_san: 'c2c4',
          best_line_uci: null, best_eval: 25,
          played_eval: null, played_eval_mate: null, eval_delta: null,
          classification: null,
          position_trusted: true, move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      const outcomes: any[] = []
      coordinator.addAnalysisOutcomeListener((o) => outcomes.push(o))
      const requestId = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      const grade = coordinator.waitForDrillGrade(0, 'c2c4', 0)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      await expect(grade).resolves.toEqual({
        grade: 'pass', bestMove: 'c2c4', source: 'position', lossCp: null, evals: null,
      })
      // Pure side channel: no published result, no resolved outcome, worker not
      // cancelled, uploads never dirtied (analysisMap stays empty).
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
      expect(outcomes.some((o) => o.status === 'resolved')).toBe(false)
      expect(worker.postMessage).not.toHaveBeenCalledWith({
        type: 'cancel-analysis', id: requestId,
      })
    })

    it('strictness-0 position-only hit: fails when the played move is not the best move', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::g1f3', {
          best_move_uci: 'c2c4', position_trusted: true,
          move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'g1f3', 'white', 0, 20)

      const grade = coordinator.waitForDrillGrade(0, 'g1f3', 0)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      await expect(grade).resolves.toEqual({
        grade: 'fail', bestMove: 'c2c4', source: 'position', lossCp: null, evals: null,
      })
    })

    it('strictness-0 with no trusted position: falls back to the worker (truth settles null, no hang)', async () => {
      coordinator.startSession('s') // default cache mock = miss
      const requestId = coordinator.analyzeMove('fen-0', 'g1f3', 'white', 0, 20)

      const grade = coordinator.waitForDrillGrade(0, 'g1f3', 0)
      // Cache misses -> drill truth settles null -> worker fallback awaits waitForAnalysis.
      await vi.advanceTimersByTimeAsync(200)
      sendWorker(requestId, { move: 'g1f3', bestMove: 'g1f3', delta: 0 })
      await vi.advanceTimersByTimeAsync(0)

      await expect(grade).resolves.toEqual({
        grade: 'pass', bestMove: 'g1f3', source: 'worker', lossCp: 0, evals: { playedCp: 0, bestCp: 0 },
      })
    })

    it('strictness>0 grades from the backend loss WITHOUT awaiting the worker (finding #7)', async () => {
      // The published gate releases to the worker (no eval_delta), but drill truth
      // carries position_eval_loss_cp, so the drill grade resolves from cache.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          best_move_uci: 'd2d4', best_move_san: 'd4', best_line_uci: ['d2d4', 'g8f6'],
          best_eval: 50, played_eval: 20, played_eval_mate: null,
          eval_delta: null, classification: 'good',
          position_trusted: true, move_trusted: true, position_eval_loss_cp: 30,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)

      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      // loss 30 > strictness 20 -> fail, from the position channel, no worker msg.
      await expect(grade).resolves.toEqual({
        grade: 'fail', bestMove: 'd2d4', source: 'position', lossCp: 30, evals: { playedCp: 20, bestCp: 50 },
      })
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })

    it('strictness>0 with null backend loss: falls back to the worker delta', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          best_move_uci: 'd2d4', best_line_uci: ['d2d4', 'g8f6'], best_eval: 50,
          played_eval: 20, eval_delta: null, classification: 'good',
          position_trusted: true, move_trusted: true, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)

      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 20)
      await vi.advanceTimersByTimeAsync(200) // cache settles, truth loss null -> worker fallback
      sendWorker(requestId, { move: 'e2e4', bestMove: 'e2e4', delta: 10 })
      await vi.advanceTimersByTimeAsync(0)

      // Worker delta 10 <= strictness 20 -> pass, from the worker channel.
      await expect(grade).resolves.toEqual({
        grade: 'pass', bestMove: 'e2e4', source: 'worker', lossCp: 10, evals: { playedCp: 0, bestCp: 0 },
      })
    })

    it('fast settlement (finding #10): grades from settled drill truth called AFTER cache resolved', async () => {
      // Full-trust cache hit publishes AND records drill truth, tearing down
      // pending state. A waitForDrillGrade called afterwards must still grade.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4', best_move_uci: 'd2d4', best_move_san: 'd4',
          best_line_uci: ['d2d4', 'g8f6'], best_eval: 50, played_eval: -150,
          eval_delta: 200, classification: 'blunder',
          position_trusted: true, move_trusted: true, position_eval_loss_cp: 30,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      // Settled: published from cache, pending state torn down.
      expect(coordinator.store.getState().analysisMap.get(0)?.delta).toBe(200)

      const grade = await coordinator.waitForDrillGrade(0, 'e2e4', 20)
      expect(grade).toEqual({ grade: 'fail', bestMove: 'd2d4', source: 'position', lossCp: 30, evals: { playedCp: -150, bestCp: -120 } })
    })

    it('fast settlement worker source: grades from analysisMap when truth settled null', async () => {
      coordinator.startSession('s') // cache miss
      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200) // cache miss -> released, truth settles null
      sendWorker(requestId, { move: 'e2e4', bestMove: 'd2d4', delta: 80 })
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.has(0)).toBe(true)

      // Called AFTER settlement; truth record is null -> worker fallback reads the
      // settled analysisMap result, never rejecting "not pending".
      const grade = await coordinator.waitForDrillGrade(0, 'e2e4', 20)
      expect(grade).toEqual({ grade: 'fail', bestMove: 'd2d4', source: 'worker', lossCp: 80, evals: { playedCp: 0, bestCp: 0 } })
    })

    it('full-trust hit publishes the snapshot delta while drill grades from the backend loss', async () => {
      // eval_delta (snapshot, 200) and position_eval_loss_cp (drill, 30) are
      // independent: the published result keeps the snapshot; the drill uses 30.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4', best_move_uci: 'd2d4', best_move_san: 'd4',
          best_line_uci: ['d2d4', 'g8f6'], best_eval: 50, played_eval: -150,
          eval_delta: 200, classification: 'blunder',
          position_trusted: true, move_trusted: true, position_eval_loss_cp: 30,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)

      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      const published = coordinator.store.getState().analysisMap.get(0)
      expect(published?.delta).toBe(200)            // snapshot unchanged
      expect(published?.classification).toBe('blunder')
      expect(published?.bestMove).toBe('d2d4')      // honest position best, never `?? move`
      await expect(grade).resolves.toEqual({
        grade: 'fail', bestMove: 'd2d4', source: 'position', lossCp: 30, // graded from 30, not 200
        evals: { playedCp: -150, bestCp: -120 }, // the graded pair, not best_eval 50
      })
    })

    it.each([
      ['White', 0, 'white', 30, 50],
      ['Black', 1, 'black', 30, -10],
      // The graded loss is capped at 1000; the evals must not be.
      ['a loss over the cap', 0, 'white', 1500, 1520],
    ] as const)('rebuilds the best eval from the raw cache loss for %s', async (
      _name, moveIndex, color, loss, bestCp,
    ) => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          drill_best_move_uci: 'd2d4', best_move_uci: 'd2d4',
          best_eval: 777, played_eval: 20, position_eval_loss_cp: loss,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', color, moveIndex, 20)
      const grade = coordinator.waitForDrillGrade(moveIndex, 'e2e4', 20)
      await vi.advanceTimersByTimeAsync(200)

      expect((await grade).evals).toEqual({ playedCp: 20, bestCp })
    })

    it('shows worker evals from White\'s side when Black missed', async () => {
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'e7e5', 'black', 1, 20)
      const grade = coordinator.waitForDrillGrade(1, 'e7e5', 20)
      await vi.advanceTimersByTimeAsync(200)
      sendWorker(requestId, {
        move: 'e7e5', bestMove: 'c7c5', bestEval: -20, playedEval: -90, delta: 70,
      })

      await expect(grade).resolves.toMatchObject({
        grade: 'fail', evals: { playedCp: 90, bestCp: 20 },
      })
    })

    it('gives no evals when the worker scored the missed move above the best one', async () => {
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'g1f3', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'g1f3', 0)
      await vi.advanceTimersByTimeAsync(200)
      sendWorker(requestId, {
        move: 'g1f3', bestMove: 'c2c4', bestEval: 20, playedEval: 25, delta: -5,
      })

      await expect(grade).resolves.toMatchObject({ grade: 'fail', evals: null })
    })

    it('re-analyzing the same index rejects the awaiting drill-truth waiter', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 0)
      // Supersede before the cache lookup dispatches.
      coordinator.analyzeMove('fen-0b', 'd2d4', 'white', 0, 20)
      await expect(grade).rejects.toThrow(/superseded/i)
    })

    it('pruneFromMoveIndex rejects and clears the awaiting drill-truth waiter', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 0)
      coordinator.pruneFromMoveIndex(0)
      await expect(grade).rejects.toThrow(/reverted/i)
    })

    it('clearAnalysis drains the awaiting drill-truth waiter', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 0)
      coordinator.clearAnalysis()
      await expect(grade).rejects.toThrow(/cleared/i)
    })

    it('a session change rejects the awaiting drill-truth waiter', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'e2e4', 0)
      coordinator.startSession('s2')
      await expect(grade).rejects.toThrow(/session changed/i)
    })

    it('an unscheduled index resolves drill truth null and rejects via the worker fallback (no hang)', async () => {
      coordinator.startSession('s')
      // Index 9 was never analyzed: no record, no current request -> truth null ->
      // worker fallback delegates to waitForAnalysis, which rejects to recovery.
      await expect(coordinator.waitForDrillGrade(9, 'e2e4', 0)).rejects.toThrow(/not scheduled/i)
    })
  })

  // ---------------------------------------------------------------
  // g-move-best-icon: best-move star when the played move equals the
  // trusted position best move (even on the worker-fallback path).
  // ---------------------------------------------------------------
  describe('best-move promotion from trusted position truth (g-move-best-icon)', () => {
    const sendWorker = (
      requestId: string | undefined,
      over: Record<string, unknown> = {},
    ) => {
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'c2c4',
          bestMove: 'g1f3',
          bestLine: ['g1f3', 'd7d5'],
          bestEval: 35,
          playedEval: 42,
          playedEvalMate: null,
          delta: 7,
          classification: 'excellent',
          ...over,
        },
      })
    }

    it('promotes a worker-fallback result to best when the played move equals the trusted best move (the c4 case)', async () => {
      // position_trusted but move_untrusted -> published gate releases to the
      // worker, which under-rates c4 as 'excellent' with a different best move.
      // The trusted position grain (best = c2c4 = played) must promote it to best.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          move_san: 'c4', best_move_uci: 'c2c4', best_move_san: 'c4',
          best_line_uci: ['c2c4', 'g8f6'], best_eval: 35,
          played_eval: 42, played_eval_mate: null, eval_delta: 0,
          classification: 'excellent',
          position_trusted: true, move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      await vi.advanceTimersByTimeAsync(200) // cache settles: records drill truth, releases fallback
      sendWorker(requestId) // worker publishes 'excellent' with bestMove g1f3
      await vi.advanceTimersByTimeAsync(0)

      const result = coordinator.store.getState().analysisMap.get(0)
      expect(result?.classification).toBe('best')
      expect(result?.bestMove).toBe('c2c4')
      expect(result?.bestLine).toEqual(['c2c4'])
      expect(result?.delta).toBe(0)
      expect(result?.blunder).toBe(false)
    })

    it('leaves a non-best played move classification untouched (the Bf4 case)', async () => {
      // Trusted best is c2c4 but the played move is c1f4 (Bf4) — not the best move,
      // so the excellent icon must stay.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c1f4', {
          move_san: 'Bf4', best_move_uci: 'c2c4', best_move_san: 'c4',
          best_line_uci: ['c2c4', 'g8f6'], best_eval: 35,
          played_eval: 44, played_eval_mate: null, eval_delta: 0,
          classification: 'excellent',
          position_trusted: true, move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'c1f4', 'white', 0, 20)
      await vi.advanceTimersByTimeAsync(200)
      sendWorker(requestId, { move: 'c1f4', bestMove: 'c2c4', delta: 9 })
      await vi.advanceTimersByTimeAsync(0)

      const result = coordinator.store.getState().analysisMap.get(0)
      expect(result?.classification).toBe('excellent')
    })

    it("demotes a fallback that wrongly graded a non-best move 'best' (the d5 vs Nf6 case, g-jfdj)", async () => {
      // Trusted best is g8f6 (Nf6) but a browser-game-v1 fallback classified the
      // played move d7d5 as 'best'. The trusted position grain must demote it to
      // the 'excellent' floor and point bestMove/bestLine at the trusted best.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::d7d5', {
          move_san: 'd5', best_move_uci: 'g8f6', best_move_san: 'Nf6',
          best_line_uci: ['g8f6'], best_eval: 35,
          played_eval: 20, played_eval_mate: null, eval_delta: 0,
          classification: 'best',
          position_trusted: true, move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('s')
      const requestId = coordinator.analyzeMove('fen-0', 'd7d5', 'black', 0, 20)
      await vi.advanceTimersByTimeAsync(200)
      // The sendWorker default classification is 'excellent'; override to 'best' so
      // the demotion branch is exercised, and set a single-move bestLine so the test
      // proves it is replaced with the trusted best.
      sendWorker(requestId, {
        move: 'd7d5', bestMove: 'd7d5', bestLine: ['d7d5'],
        classification: 'best', delta: 0,
      })
      await vi.advanceTimersByTimeAsync(0)

      const result = coordinator.store.getState().analysisMap.get(0)
      expect(result?.classification).toBe('excellent')
      expect(result?.bestMove).toBe('g8f6')
      expect(result?.bestLine).toEqual(['g8f6'])
    })
    // The pure `reconcileTrustedBest` unit tests live with the helper in
    // src/workers/analysisUtils.test.ts (the helper moved there in g-49e2 so the
    // coordinator and useMoveAnalysis share a single source).
  })

  // ---------------------------------------------------------------
  // g-coord-noncanon-prov: this coordinator owns the GAME UPLOAD path, so its
  // provenance stamp becomes a persisted row's profile. It gates on the worker's
  // `evidenceEligible` discriminator — a completed-but-non-canonical tuple is as
  // unfit to carry a depth claim as a truncated one.
  // ---------------------------------------------------------------
  describe('worker provenance eligibility (g-coord-noncanon-prov)', () => {
    // A complete legacy tuple, shaped as the worker emits it. Each test states
    // the honesty fields it cares about.
    const sendWorker = (
      requestId: string | undefined,
      over: Record<string, unknown> = {},
    ) => {
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'uci-0',
          bestMove: 'd2d4',
          bestLine: ['d2d4'],
          bestEval: 40,
          playedEval: 10,
          bestEvalMate: null,
          playedEvalMate: null,
          delta: 30,
          classification: 'inaccuracy',
          canonical: true,
          capFired: false,
          stopReason: 'bestmove',
          reachedDepth: sessionAnalysisDepth(),
          evidenceEligible: true,
          protocol: 'legacy',
          ...over,
        },
      })
    }

    // Resolve move index 0 from the worker; the default cache miss releases the
    // buffered result.
    const resolveFromWorker = async (over: Record<string, unknown> = {}) => {
      coordinator.startSession('session-prov')
      useGameStore.setState({ moveHistory: makeMoveHistory(1) })
      const requestId = coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      sendWorker(requestId, over)
      await vi.advanceTimersByTimeAsync(200)
      return coordinator.store.getState().analysisMap.get(0)!
    }

    it('stamps this device\'s provenance on an evidence-eligible tuple', async () => {
      const resolved = await resolveFromWorker({ evidenceEligible: true })
      expect(resolved.provenance).toEqual(buildBrowserProvenance(sessionAnalysisDepth()))
    })

    it('withholds provenance from a completed NON-CANONICAL tuple', async () => {
      // No cap fired — the searches finished — but a missing post-move score sent
      // the grading through the legacy delta-band `classifyMove` fallback, so the
      // classification never came from `classifyMoveAdvanced`. Gating on
      // `capFired` alone stamped this tuple browser-game-v2 with a full depth
      // claim; that was the live data-integrity bug.
      const resolved = await resolveFromWorker({
        canonical: false,
        capFired: false,
        evidenceEligible: false,
      })
      expect(resolved.provenance ?? null).toBeNull()
    })

    it('withholds provenance from a truncated tuple', async () => {
      const resolved = await resolveFromWorker({
        capFired: true,
        stopReason: 'deadline',
        evidenceEligible: false,
      })
      expect(resolved.provenance ?? null).toBeNull()
    })

    it('withholds provenance from a cache-sourced result', async () => {
      // Someone else's search: this device must never re-stamp a row it read.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'c2c4', best_move_san: 'c4',
          best_line_uci: ['c2c4', 'e7e5'], best_eval: 40,
          played_eval: 10, played_eval_mate: null, eval_delta: 30,
          classification: 'inaccuracy',
          position_trusted: true, move_trusted: true, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('session-prov')
      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      await vi.advanceTimersByTimeAsync(200)

      const resolved = coordinator.store.getState().analysisMap.get(0)!
      expect(resolved.bestMove).toBe('c2c4')
      expect(resolved.provenance ?? null).toBeNull()
    })

    it('withholds provenance from a canonically reconciled tuple', async () => {
      // An ELIGIBLE worker tuple, promoted to 'best' by the trusted position
      // grain: the tuple is now part position truth, so `reconcileTrustedBest`
      // clears the claim it arrived with.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0'], best_eval: 35,
          played_eval: 42, played_eval_mate: null, eval_delta: 0,
          classification: 'excellent',
          position_trusted: true, move_trusted: false, position_eval_loss_cp: null,
        }],
      ]))
      coordinator.startSession('session-prov')
      const requestId = coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      await vi.advanceTimersByTimeAsync(200)
      sendWorker(requestId, { evidenceEligible: true })
      await vi.advanceTimersByTimeAsync(0)

      const resolved = coordinator.store.getState().analysisMap.get(0)!
      expect(resolved.classification).toBe('best')
      expect(resolved.provenance ?? null).toBeNull()
    })

    // The regression the bead exists to prevent, measured where it actually
    // matters: the uploaded row, not the in-memory result.
    const uploadedRow = async (over: Record<string, unknown>) => {
      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })
      await resolveFromWorker(over)
      await vi.advanceTimersByTimeAsync(3000) // incremental upload interval
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      return (uploadSessionMovesMock.mock.calls[0][1] as any[])[0]
    }

    it('uploads a completed NON-CANONICAL result as provenance-less browser-game-v1', async () => {
      // Provenance labels by OMISSION: the backend reads a null claim as
      // browser-game-v1 and a present one as browser-game-v2 with a depth claim.
      // A delta-band fallback tuple must arrive claimless — since v1 retired
      // (g-bgv1-cutover) the cache writer then refuses the row instead of storing
      // evidence at a strength it cannot support, while the move's own
      // session_moves row is written either way.
      const row = await uploadedRow({
        canonical: false,
        capFired: false,
        evidenceEligible: false,
      })
      expect(row.eval_cp).toBe(10) // the tuple's own numbers still upload
      expect(row.provenance).toBeNull()
    })

    it('uploads an evidence-eligible result as browser-game-v2 with this device\'s claim', async () => {
      const row = await uploadedRow({ evidenceEligible: true })
      expect(row.provenance).toEqual(buildBrowserProvenance(sessionAnalysisDepth()))
    })
  })

  // ---------------------------------------------------------------
  // Issue #3: startSession resets sticky error status
  // ---------------------------------------------------------------
  describe('startSession resets error status', () => {
    it('clears error status so analysis is not permanently disabled', () => {
      coordinator.startSession('session-A')

      // Simulate a worker error
      coordinator.store.getState().setStatus('error')
      coordinator.store.getState().setError('WASM init failed')

      // analyzeMove should bail out
      const id = coordinator.analyzeMove('fen', 'e2e4', 'white', 0)
      expect(id).toBeUndefined()

      // Start a new session — status should be reset
      coordinator.startSession('session-B')

      // Status should no longer be 'error'
      expect(coordinator.store.getState().status).not.toBe('error')
      expect(coordinator.store.getState().error).toBeNull()
    })
  })

  describe('restartAnalysisWorker', () => {
    it('clears worker error state so analysis can be scheduled again', () => {
      coordinator.startSession('session-A')
      coordinator.store.getState().setStatus('error')
      coordinator.store.getState().setError('WASM init failed')

      expect(coordinator.analyzeMove('fen', 'e2e4', 'white', 0)).toBeUndefined()

      coordinator.restartAnalysisWorker()
      const id = coordinator.analyzeMove('fen', 'e2e4', 'white', 0)

      expect(id).toBeTruthy()
      expect(coordinator.store.getState().status).toBe('booting')
      expect(coordinator.store.getState().error).toBeNull()
    })
  })

  describe('practice continuation upload gating', () => {
    it('stops uploading newly resolved moves after session uploads are disabled', async () => {
      coordinator.startSession('session-practice')
      useGameStore.setState({ moveHistory: makeMoveHistory(2) })

      coordinator.stopSessionUploads()

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0', 'reply-0'],
          played_eval: 10, best_eval: 10, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      vi.advanceTimersByTime(5000)
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).not.toHaveBeenCalled()
    })

    it('aborts an in-flight upload when session uploads are disabled', async () => {
      coordinator.startSession('session-practice')
      useGameStore.setState({ moveHistory: makeMoveHistory(1) })

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0', 'reply-0'],
          played_eval: 10, best_eval: 10, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      uploadSessionMovesMock.mockReturnValueOnce(new Promise(() => {}))
      vi.advanceTimersByTime(3000)
      await vi.advanceTimersByTimeAsync(0)

      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)
      const signal = uploadSessionMovesMock.mock.calls[0][2]?.signal as AbortSignal
      expect(signal.aborted).toBe(false)

      coordinator.stopSessionUploads()

      expect(signal.aborted).toBe(true)
    })
  })

  describe('latest request wins per move index', () => {
    it('ignores stale worker results for a replayed ply', async () => {
      coordinator.startSession('session-A')

      const firstId = coordinator.analyzeMove('fen-old', 'e2e4', 'white', 0, 20)
      const secondId = coordinator.analyzeMove('fen-new', 'd2d4', 'white', 0, 20)

      expect(firstId).toBeTruthy()
      expect(secondId).toBeTruthy()

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: firstId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestEval: 15,
          playedEval: 15,
          delta: 0,
          classification: 'best',
        },
      })

      expect(coordinator.store.getState().analysisMap.size).toBe(0)

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: secondId,
          move: 'd2d4',
          bestMove: 'd2d4',
          bestEval: 20,
          playedEval: 20,
          delta: 0,
          classification: 'best',
        },
      })

      // Second worker result is buffered until the cache misses and releases it.
      await vi.advanceTimersByTimeAsync(200)

      expect(coordinator.store.getState().analysisMap.get(0)?.id).toBe(secondId)
      expect(coordinator.store.getState().analysisMap.get(0)?.move).toBe('d2d4')
    })

    it('sends this device\'s session depth on every analyze-move', () => {
      // Both in-game callers must carry the depth, or an uploaded provenance
      // claim would name a search limit the worker never used (g-mk1d §1.4).
      coordinator.startSession('session-A')
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      coordinator.analyzeMove('fen-1', 'e2e4', 'white', 0, 20)
      coordinator.analyzeMove('fen-2', 'd7d5', 'black', 1, 20)

      const depths = worker.postMessage.mock.calls
        .map((call) => call[0] as { type: string; depth?: number })
        .filter((m) => m.type === 'analyze-move')
        .map((m) => m.depth)
      expect(depths).toHaveLength(2)
      // One fixed value for the whole session: per-slot coalescing must never be
      // able to pair one move's numbers with another move's depth claim.
      expect(new Set(depths)).toEqual(new Set([sessionAnalysisDepth()]))
    })

    it('cancels the older worker request when a move index is replayed', () => {
      coordinator.startSession('session-A')

      const firstId = coordinator.analyzeMove('fen-old', 'e2e4', 'white', 0, 20)
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      coordinator.analyzeMove('fen-new', 'd2d4', 'white', 0, 20)

      expect(worker.postMessage).toHaveBeenCalledWith({
        type: 'cancel-analysis',
        id: firstId,
      })
    })

    it('clears the previous analysisMap entry as soon as a replay starts for that ply', () => {
      coordinator.startSession('session-A')

      ;(coordinator.store.getState()).resolveAnalysis(0, {
        id: 'old-id',
        move: 'e2e4',
        bestMove: 'e2e4',
        bestEval: 10,
        playedEval: 10,
        currentPositionEval: 10,
        playedEvalMate: null,
        currentPositionEvalMate: null,
        moveIndex: 0,
        delta: 0,
        classification: 'best',
        blunder: false,
        recordable: false,
      })

      expect(coordinator.store.getState().analysisMap.has(0)).toBe(true)

      coordinator.analyzeMove('fen-new', 'd2d4', 'white', 0, 20)

      expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
    })
  })

  describe('cache hits cancel worker analysis', () => {
    it('stops the matching worker request after a cache hit resolves the move', async () => {
      coordinator.startSession('session-A')

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4',
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          best_line_uci: ['e2e4', 'e7e5'],
          played_eval: 25,
          best_eval: 25,
          eval_delta: 0,
          classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      expect(worker.postMessage).toHaveBeenCalledWith({
        type: 'cancel-analysis',
        id: requestId,
      })
    })

    it('clears analyzing state when a cache hit resolves the active request', async () => {
      coordinator.startSession('session-A')

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis-started',
          id: requestId,
          move: 'e2e4',
        },
      })

      expect(coordinator.store.getState().isAnalyzing).toBe(true)
      expect(coordinator.store.getState().analyzingMove).toBe('e2e4')

      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4',
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          best_line_uci: ['e2e4', 'e7e5'],
          played_eval: 25,
          best_eval: 25,
          eval_delta: 0,
          classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().isAnalyzing).toBe(false)
      expect(coordinator.store.getState().analyzingMove).toBeNull()
      expect(coordinator.store.getState().streamingEval).toBeNull()
    })

    it('threads best_line_uci from a cache hit into the resolved analysis bestLine', async () => {
      coordinator.startSession('session-A')

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4',
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          best_line_uci: ['e2e4', 'e7e5', 'g1f3'],
          played_eval: 25,
          best_eval: 25,
          eval_delta: 0,
          classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)).toEqual(
        expect.objectContaining({
          bestMove: 'e2e4',
          bestLine: ['e2e4', 'e7e5', 'g1f3'],
        }),
      )
    })

    it('ignores cache hits without a usable best line and lets the worker finish the analysis', async () => {
      coordinator.startSession('session-A')

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      const requestId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      vi.advanceTimersByTime(200)

      resolveLookup(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4',
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          played_eval: 25,
          best_eval: 25,
          eval_delta: 0,
          classification: 'best',
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.size).toBe(0)
      expect(worker.postMessage).not.toHaveBeenCalledWith({
        type: 'cancel-analysis',
        id: requestId,
      })

      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id: requestId,
          move: 'e2e4',
          bestMove: 'e2e4',
          bestLine: ['e2e4', 'e7e5'],
          bestEval: 25,
          playedEval: 25,
          delta: 0,
          classification: 'best',
        },
      })

      expect(coordinator.store.getState().analysisMap.get(0)).toEqual(
        expect.objectContaining({
          id: requestId,
          move: 'e2e4',
          delta: 0,
          classification: 'best',
        }),
      )
    })
  })

  // ---------------------------------------------------------------
  // In-flight upload handoff: dirty indices accumulated while an
  // upload is in flight must still be drained after session switch
  // ---------------------------------------------------------------
  describe('detached upload state drains remaining dirty indices', () => {
    it('flushes leftover dirty indices on success even below threshold', async () => {
      coordinator.startSession('session-drain')
      const commitListener = vi.fn()
      coordinator.addUploadCommitListener(commitListener)
      useGameStore.setState({ moveHistory: makeMoveHistory(4) })

      // Resolve two analyses via cache to mark indices 0 and 1 dirty
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'uci-0', 'white', 0, 20)
      coordinator.analyzeMove('fen-1', 'uci-1', 'black', 1, 20)
      vi.advanceTimersByTime(200) // flush cache debounce

      resolveLookup(new Map([
        ['fen-0::uci-0', {
          move_san: 'm0', best_move_uci: 'uci-0', best_move_san: 'm0',
          best_line_uci: ['uci-0', 'reply-0'],
          played_eval: 10, best_eval: 10, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
        ['fen-1::uci-1', {
          move_san: 'm1', best_move_uci: 'uci-1', best_move_san: 'm1',
          best_line_uci: ['uci-1', 'reply-1'],
          played_eval: 5, best_eval: 5, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.store.getState().analysisMap.size).toBe(2)

      // Start an upload for index 0 and 1. Make it hang via a deferred promise.
      let resolveUpload!: () => void
      uploadSessionMovesMock.mockReturnValueOnce(
        new Promise<{ moves_inserted: number }>((resolve) => {
          resolveUpload = () => resolve({ moves_inserted: 2 })
        }),
      )

      // Fire the 3-second incremental upload timer
      vi.advanceTimersByTime(3000)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(1)

      // While that upload is in flight, resolve index 2 (marks dirty)
      let resolveLookup2!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup2 = resolve }),
      )
      coordinator.analyzeMove('fen-2', 'uci-2', 'white', 2, 20)
      vi.advanceTimersByTime(200)
      resolveLookup2(new Map([
        ['fen-2::uci-2', {
          move_san: 'm2', best_move_uci: 'uci-2', best_move_san: 'm2',
          best_line_uci: ['uci-2', 'reply-2'],
          played_eval: 3, best_eval: 3, eval_delta: 0, classification: 'best',
          position_trusted: true,
          move_trusted: true,
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      // NOW switch sessions while upload is still in flight.
      // Index 2 is dirty with only 1 index — below the threshold of 4.
      coordinator.startSession('session-new')
      commitListener.mockClear()

      // Resolve the old in-flight upload
      uploadSessionMovesMock.mockResolvedValueOnce({ moves_inserted: 1 })
      resolveUpload()
      await vi.advanceTimersByTimeAsync(0)

      // The detached success handler should have flushed index 2
      // even though dirtyIndices.size (1) < INCREMENTAL_UPLOAD_BATCH_THRESHOLD (4)
      expect(uploadSessionMovesMock).toHaveBeenCalledTimes(2)
      expect(uploadSessionMovesMock.mock.calls[1][0]).toBe('session-drain')
      expect(coordinator.getUploadCommitRevision('session-new')).toBe(0)
      expect(commitListener).not.toHaveBeenCalled()
    })
  })

  // ---------------------------------------------------------------
  // clearSession bumps generation so stale cache lookups are dropped
  // ---------------------------------------------------------------
  describe('clearSession bumps session generation', () => {
    it('drops cache results that resolve after clearSession', async () => {
      coordinator.startSession('session-C')

      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(
        new Promise((resolve) => { resolveLookup = resolve }),
      )

      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200)

      // Clear the session (reset/abandon) before cache resolves
      coordinator.clearSession()

      resolveLookup(new Map([
        ['fen-0::e2e4', {
          move_san: 'e4', best_move_uci: 'e2e4', best_move_san: 'e4',
          best_line_uci: ['e2e4', 'e7e5'],
          played_eval: 25, best_eval: 25, eval_delta: 0, classification: 'best',
        }],
      ]))
      await vi.advanceTimersByTimeAsync(0)

      // Store should remain empty — stale result dropped
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })

    it('terminates the worker so stale searches do not keep running after reset', () => {
      coordinator.startSession('session-C')

      const worker = (coordinator as any).worker as MockWorker
      coordinator.clearSession()

      expect(worker.terminate).toHaveBeenCalled()
      expect((coordinator as any).worker).toBeNull()
    })
  })

  // ---------------------------------------------------------------
  // Cache-first authoritative resolution (g-cache-first-resolve)
  // ---------------------------------------------------------------
  describe('cache-first authoritative resolution', () => {
    const trustedRow = (move: string, overrides: Record<string, unknown> = {}) => ({
      move_san: move,
      best_move_uci: move,
      best_move_san: move,
      best_line_uci: [move, 'zzzz'],
      played_eval: 25,
      best_eval: 25,
      eval_delta: 0,
      classification: 'best' as const,
      played_eval_mate: null,
      best_eval_mate: null,
      position_trusted: true,
      move_trusted: true,
      analysis_profile_id: 'linux-sf18-d24',
      ...overrides,
    })

    const postWorker = (id: string, overrides: Record<string, unknown> = {}) => {
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis',
          id,
          move: 'e2e4',
          bestMove: 'worker-best',
          bestEval: 11,
          playedEval: 11,
          delta: 0,
          classification: 'best',
          ...overrides,
        },
      })
    }

    // The inactivity watchdog arms only once the engine is ready, so watchdog
    // tests post a `ready` after startSession (it also clears the boot backstop).
    const postReady = () => {
      ;(coordinator as any).handleWorkerMessage({ data: { type: 'ready' } })
    }
    const postStarted = (id: string, move = 'e2e4') => {
      ;(coordinator as any).handleWorkerMessage({ data: { type: 'analysis-started', id, move } })
    }
    const postProgress = (id: string) => {
      ;(coordinator as any).handleWorkerMessage({ data: { type: 'analysis-progress', id } })
    }

    it('publishes only the trusted cache result when the worker finishes first (AC1)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()

      // Worker finishes first — buffered, not published.
      postWorker(id)
      expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)

      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4')]]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('e2e4')
      expect(worker.postMessage).toHaveBeenCalledWith({ type: 'cancel-analysis', id })
    })

    it('publishes the worker result when the cache row is non-authoritative (AC3)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)

      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4', { position_trusted: false, move_trusted: false })]]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    // Phase 5 grain split: the cache row resolves the move only when ALL of
    // isTrustedPositionHit, isTrustedMoveHit, and hasCpEvalLoss hold. Each of the
    // three concerns failing alone must fall back to the worker.
    it('falls back to the worker when the position is trusted but the move is not (split case a)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)

      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4', { move_trusted: false })]]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('falls back to the worker when the move is trusted but the position is not (split case b)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)

      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4', { position_trusted: false })]]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('falls back to the worker for a move-trusted mate-only row with no CP delta (split case c)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)

      vi.advanceTimersByTime(200)
      // Both grains trusted, but eval_delta is null (mate-only) so the
      // transitional hasCpEvalLoss gate keeps it on the worker until Phase 6.
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4', {
        classification: 'blunder',
        played_eval: null,
        played_eval_mate: -2,
        eval_delta: null,
      })]]))
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('publishes the worker result on a cache miss (AC2)', async () => {
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)
      await vi.advanceTimersByTimeAsync(200)
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('publishes the worker result when the lookup rejects (AC2)', async () => {
      coordinator.startSession('s')
      // Create the rejection lazily (at call time) so the `.catch` in
      // flushCacheLookups attaches synchronously and no unhandled rejection is
      // emitted before the debounced mock is invoked.
      lookupAnalysisCacheMock.mockImplementationOnce(() => Promise.reject(new Error('network')))
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(id)
      await vi.advanceTimersByTimeAsync(200)
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('cache-first hit ignores a late worker result and keeps it indexed (AC4, G1)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4')]]))
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('e2e4')

      const lastBefore = coordinator.store.getState().lastAnalysis
      // Late worker result for the same (settled) request must NOT clobber.
      postWorker(id)
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('e2e4')
      expect(coordinator.store.getState().lastAnalysis).toBe(lastBefore)
    })

    it('resolved delta is identical whether the worker or the cache wins (AC4 anchor)', async () => {
      // This is the real, deferred cache/worker race that the ChessGame AC4
      // drill matrix composes on top of: the drill grades the settled result's
      // delta, so that delta must not depend on which side won. The cache row
      // and the worker carry the SAME delta; the winners differ (bestMove
      // 'd2d4' vs 'worker-best') but the drill-relevant delta is stable.
      // The played move (e2e4) is a genuine mistake whose best move differs, so
      // the exact-best promotion (g-move-best-icon) does NOT fire — playing the
      // trusted best move would instead be a coherent loss-0 'best'.
      const D = 30

      // Case A: trusted cache hit present; the worker finishes FIRST (buffered),
      // then the deferred lookup resolves → the cache wins.
      coordinator.startSession('sA')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))
      const idA = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(idA, { delta: D, bestEval: D, playedEval: 0 })
      vi.advanceTimersByTime(200)
      resolveLookup(new Map([[
        'fen-0::e2e4',
        trustedRow('e2e4', {
          best_move_uci: 'd2d4', best_move_san: 'd4', best_line_uci: ['d2d4', 'zzzz'],
          eval_delta: D, best_eval: D, played_eval: 0, classification: 'mistake',
        }),
      ]]))
      await vi.advanceTimersByTimeAsync(0)
      const cacheWon = coordinator.store.getState().analysisMap.get(0)
      expect(cacheWon?.bestMove).toBe('d2d4')
      expect(cacheWon?.delta).toBe(D)

      // Case B: cache MISSES (default mock); the worker result wins.
      coordinator.startSession('sB')
      const idB = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      postWorker(idB, { delta: D, bestEval: D, playedEval: 0 })
      await vi.advanceTimersByTimeAsync(200)
      const workerWon = coordinator.store.getState().analysisMap.get(0)
      expect(workerWon?.bestMove).toBe('worker-best')

      // Different winner, identical drill input.
      expect(workerWon?.delta).toBe(D)
      expect(workerWon?.delta).toBe(cacheWon?.delta)
    })

    it('inactivity watchdog rejects a silent worker (post-ready)', async () => {
      coordinator.startSession('s')
      postReady()
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow(/timed out/i)

      // Cache miss → released (no buffered worker), then silence for the window.
      await vi.advanceTimersByTimeAsync(200)
      await vi.advanceTimersByTimeAsync(8_000)
      await rejection
      expect((coordinator as any).resolutionState.size).toBe(0)
    })

    it('a progressing search survives past the window; only silence kills it', async () => {
      coordinator.startSession('s')
      postReady()
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)

      await vi.advanceTimersByTimeAsync(200) // cache miss → released

      // Progress every < window, total elapsed well past 2× the window: each
      // ping resets the watchdog, so a slow-but-progressing search never dies.
      for (let i = 0; i < 8; i++) {
        postProgress(id)
        await vi.advanceTimersByTimeAsync(6_000)
        expect((coordinator as any).resolutionState.has(0)).toBe(true)
        expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
      }

      postWorker(id)
      await expect(pending).resolves.toMatchObject({ id, bestMove: 'worker-best' })
    })

    it('a single long iteration survives: one info ping then heartbeat pings carry it well past the window (g-f2mg)', async () => {
      coordinator.startSession('s')
      postReady()
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)

      await vi.advanceTimersByTimeAsync(200) // cache miss → released

      postStarted(id)
      // The g-f2mg failure: depth 13 completes (one info-derived ping), then
      // Stockfish spends a long time inside a single iteration emitting no info
      // line. The worker's wall-clock heartbeat keeps posting analysis-progress on
      // its ~1s cadence, so the watchdog never sees 8s of silence — the request is
      // NOT failed as inactivity even though no info line arrives.
      //
      // Run for 30s — past the 8s inactivity window AND past any engine-silence
      // ceiling a (wrong) gated heartbeat might impose (~20s) plus the watchdog
      // window. The heartbeat is unconditional while a search is active, so the
      // request stays alive the whole time.
      postProgress(id) // the lone depth-13 info ping
      for (let i = 0; i < 30; i++) {
        await vi.advanceTimersByTimeAsync(1_000) // heartbeat cadence (< 8s window)
        postProgress(id)
        expect((coordinator as any).resolutionState.has(0)).toBe(true)
        expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
      }
      // 30s+ elapsed and still alive on heartbeat alone.
      expect((coordinator as any).resolutionState.has(0)).toBe(true)

      // The iteration finally completes and the worker resolves it.
      postWorker(id)
      await expect(pending).resolves.toMatchObject({ id, bestMove: 'worker-best' })
    })

    it('a queued request is not failed while the worker progresses another (serial liveness)', async () => {
      coordinator.startSession('s')
      postReady()
      const id0 = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const id1 = coordinator.analyzeMove('fen-1', 'd2d4', 'white', 1, 20)!
      const pending1 = coordinator.waitForAnalysis(1)

      await vi.advanceTimersByTimeAsync(200) // both cache miss → released

      // idx0 is the worker's serial focus; idx1 waits behind it. idx0's progress
      // proves the single engine is alive and draining toward idx1.
      postStarted(id0)
      for (let i = 0; i < 8; i++) {
        postProgress(id0)
        await vi.advanceTimersByTimeAsync(6_000)
        expect((coordinator as any).resolutionState.has(1)).toBe(true)
      }

      postWorker(id0) // resolves idx0
      expect(coordinator.store.getState().analysisMap.get(0)?.id).toBe(id0)

      // idx1 now becomes the focus and resolves on its own activity.
      postStarted(id1, 'd2d4')
      postProgress(id1)
      postWorker(id1, { move: 'd2d4' })
      await expect(pending1).resolves.toMatchObject({ id: id1 })
    })

    it('a started request that goes silent fails after one window', async () => {
      coordinator.startSession('s')
      postReady()
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow(/timed out/i)

      await vi.advanceTimersByTimeAsync(200) // cache miss → released
      postStarted(id)
      // The started request is the worker's focus; its own silence is a hang.
      await vi.advanceTimersByTimeAsync(8_000)
      await rejection
      expect((coordinator as any).resolutionState.has(0)).toBe(false)
    })

    it('stale progress does NOT extend a queued watchdog (self-guard)', async () => {
      coordinator.startSession('s')
      postReady()
      const idA = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      coordinator.analyzeMove('fen-1', 'd2d4', 'white', 1, 20)
      const pendingB = coordinator.waitForAnalysis(1)
      const rejectionB = expect(pendingB).rejects.toThrow(/timed out/i)

      await vi.advanceTimersByTimeAsync(200) // both cache miss → released

      // Supersede idx0 so idA is stale (its index is now owned by the replacement).
      const idA2 = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      expect(idA2).not.toBe(idA)

      // Just before B's ORIGINAL window: a stale ping for the superseded idA must
      // be inert (self-guard) and must NOT re-arm B via serial liveness.
      await vi.advanceTimersByTimeAsync(7_000)
      postProgress(idA)

      // Past B's original window with no LIVE activity → B fails at its window.
      await vi.advanceTimersByTimeAsync(1_500)
      await rejectionB
      expect((coordinator as any).resolutionState.has(1)).toBe(false)
    })

    it('a request scheduled before `ready` is not failed during a slow boot', async () => {
      coordinator.startSession('s') // booting; engine not ready
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)

      // No inactivity watchdog armed yet (pre-ready). Past the inactivity window
      // but within the boot window → still pending, not error.
      await vi.advanceTimersByTimeAsync(200) // cache miss → released
      await vi.advanceTimersByTimeAsync(10_000) // > 8s inactivity, < 20s boot
      expect((coordinator as any).resolutionState.has(0)).toBe(true)
      expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
      expect(coordinator.store.getState().status).not.toBe('error')

      // `ready` arms it; progress + result resolves.
      postReady()
      postStarted(id)
      postProgress(id)
      postWorker(id)
      await expect(pending).resolves.toMatchObject({ id })
    })

    it('a silent boot fails via the boot watchdog (no `ready`)', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow()

      // No `ready` ever arrives → the boot backstop fires, failing rather than
      // hanging so drill waitForAnalysis recovery still settles.
      await vi.advanceTimersByTimeAsync(200)
      await vi.advanceTimersByTimeAsync(20_000)
      await rejection
      expect(coordinator.store.getState().status).toBe('error')
    })

    it('a late analysis-started after watchdog failure does not revive the spinner (P2)', async () => {
      coordinator.startSession('s')
      postReady()
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow(/timed out/i)

      await vi.advanceTimersByTimeAsync(200) // cache miss → released
      postStarted(id)
      expect(coordinator.store.getState().isAnalyzing).toBe(true)

      // The started request goes silent → the watchdog fails it (entry removed,
      // but the id is still in latestRequestIds).
      await vi.advanceTimersByTimeAsync(8_000)
      await rejection
      expect(coordinator.store.getState().isAnalyzing).toBe(false)

      // A racey late analysis-started for the now-failed request must NOT pass the
      // start gate and revive the spinner — it requires a LIVE resolution entry.
      postStarted(id)
      expect(coordinator.store.getState().isAnalyzing).toBe(false)
    })

    it('timeout releases the worker; a late trusted hit is ignored (AC2, R3)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      vi.advanceTimersByTime(200) // dispatch lookup, start cache timer
      vi.advanceTimersByTime(2500) // cache-response timeout fires → released

      postWorker(id) // released → worker resolves immediately
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')

      // Late trusted hit must be ignored.
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4')]]))
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.store.getState().analysisMap.get(0)?.bestMove).toBe('worker-best')
    })

    it('recovers a worker error via a trusted cache hit (AC6a)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))

      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)

      // Scoped worker error while cache pending — does NOT set global error.
      ;(coordinator as any).handleWorkerMessage({ data: { type: 'error', id, error: 'boom' } })
      expect(coordinator.store.getState().status).not.toBe('error')

      vi.advanceTimersByTime(200)
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4')]]))
      await vi.advanceTimersByTimeAsync(0)

      await expect(pending).resolves.toMatchObject({ bestMove: 'e2e4' })
    })

    it('cache-miss-first then scoped worker error fails immediately (AC6b, 10e)', async () => {
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow(/boom/)

      await vi.advanceTimersByTimeAsync(200) // cache miss → released, no worker

      // Scoped worker error after release → fail immediately (not after 8s).
      ;(coordinator as any).handleWorkerMessage({ data: { type: 'error', id, error: 'boom' } })
      await rejection
      expect((coordinator as any).resolutionState.size).toBe(0)
    })

    it('an unscoped worker error sets global error and tears down state (AC; F1/G3)', async () => {
      coordinator.startSession('s')
      let resolveLookup!: (v: Map<string, unknown>) => void
      lookupAnalysisCacheMock.mockReturnValueOnce(new Promise((r) => { resolveLookup = r }))
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200)

      ;(coordinator as any).handleWorkerMessage({ data: { type: 'error', error: 'fatal' } })
      expect(coordinator.store.getState().status).toBe('error')
      expect((coordinator as any).resolutionState.size).toBe(0)

      // Late cache hit after fatal teardown must not write the store.
      resolveLookup(new Map([['fen-0::e2e4', trustedRow('e2e4')]]))
      await vi.advanceTimersByTimeAsync(0)
      expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
    })

    it('superseded waiter rejects and only the new request resolves (AC4, G2/F2)', async () => {
      coordinator.startSession('s')
      const firstId = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!
      const stale = coordinator.waitForAnalysis(0)
      const staleRejection = expect(stale).rejects.toThrow(/superseded/i)

      // Replay the same index — supersedes the first request immediately.
      const secondId = coordinator.analyzeMove('fen-new', 'd2d4', 'white', 0, 20)!
      await staleRejection

      const fresh = coordinator.waitForAnalysis(0)
      postWorker(secondId, { move: 'd2d4', bestMove: 'd2d4' })
      await vi.advanceTimersByTimeAsync(200)
      await expect(fresh).resolves.toMatchObject({ id: secondId })
      // The stale worker result must not settle the new request.
      postWorker(firstId)
      expect(coordinator.store.getState().analysisMap.get(0)?.id).toBe(secondId)
    })

    it('clearAnalysis drops a late worker result rather than repopulating lastAnalysis (Finding 1)', async () => {
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)!

      // Clear analysis while the worker is still alive (soft reset).
      coordinator.clearAnalysis()
      expect(coordinator.store.getState().lastAnalysis).toBeNull()

      // A late worker result for the discarded indexed request must be dropped,
      // not routed into the ad-hoc setLastAnalysis path.
      postWorker(id)
      expect(coordinator.store.getState().lastAnalysis).toBeNull()
      expect(coordinator.store.getState().analysisMap.has(0)).toBe(false)
    })

    it('restartAnalysisWorker rejects unresolved waiters (AC; R4)', async () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const pending = coordinator.waitForAnalysis(0)
      const rejection = expect(pending).rejects.toThrow(/restarted/i)
      coordinator.restartAnalysisWorker()
      await rejection
      expect((coordinator as any).resolutionState.size).toBe(0)
    })
  })

  // ---------------------------------------------------------------
  // g-hpw4: typed AnalysisOutcome channel
  // ---------------------------------------------------------------
  describe('AnalysisOutcome channel', () => {
    const collect = () => {
      const outcomes: any[] = []
      const unsub = coordinator.addAnalysisOutcomeListener((o) => outcomes.push(o))
      return { outcomes, unsub }
    }

    it('emits scheduled on analyzeMove and resolved on a trusted cache hit', async () => {
      coordinator.startSession('s')
      const { outcomes } = collect()

      lookupAnalysisCacheMock.mockResolvedValueOnce(
        new Map([
          ['fen-0::e2e4', {
            best_move_uci: 'd2d4', best_line_uci: ['d2d4', 'g8f6'], best_eval: 50,
            played_eval: -150, played_eval_mate: null, eval_delta: 200,
            classification: 'blunder', analysis_profile_id: 'p1',
            position_trusted: true,
          move_trusted: true,
          }],
        ]),
      )
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      const scheduled = outcomes.find((o) => o.status === 'scheduled')
      const resolved = outcomes.find((o) => o.status === 'resolved')
      expect(scheduled).toMatchObject({ moveIndex: 0, requestId: id, generation: expect.any(Number) })
      expect(resolved).toMatchObject({ moveIndex: 0, requestId: id, status: 'resolved' })
      expect(resolved.result.delta).toBe(200)
    })

    it('emits failed for each unresolved index on restart, preserving lineage', () => {
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const { outcomes } = collect()
      coordinator.restartAnalysisWorker()
      const failed = outcomes.find((o) => o.status === 'failed')
      expect(failed).toMatchObject({ moveIndex: 0, requestId: id, status: 'failed' })
      // Lineage preserved across same-generation cleanup → next schedule carries it.
      const { outcomes: o2 } = collect()
      const id2 = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const scheduled = o2.find((o) => o.status === 'scheduled')
      expect(scheduled).toMatchObject({ requestId: id2, previousRequestId: id })
    })

    it('markSkipped emits exactly one skipped outcome per requestId', () => {
      coordinator.startSession('s')
      const { outcomes } = collect()
      coordinator.markSkipped(3, 'synthetic-3')
      coordinator.markSkipped(3, 'synthetic-3')
      const skipped = outcomes.filter((o) => o.status === 'skipped')
      expect(skipped).toHaveLength(1)
      expect(skipped[0]).toMatchObject({ moveIndex: 3, requestId: 'synthetic-3' })
    })

    it('re-emits skipped for a replayed synthetic id after pruneFromMoveIndex (P2)', () => {
      coordinator.startSession('s')
      const { outcomes } = collect()
      // First skip of the deterministic synthetic id for index 2.
      coordinator.markSkipped(2, 'analysis-2-g1f3')
      // Revert prunes index 2 (and clears its skipped-dedup guard).
      coordinator.pruneFromMoveIndex(2)
      // Replaying the same move yields the same synthetic id — it must skip again.
      coordinator.markSkipped(2, 'analysis-2-g1f3')
      const skipped = outcomes.filter((o) => o.status === 'skipped')
      expect(skipped).toHaveLength(2)
    })

    it('re-emits skipped for a replayed synthetic id after skip -> scheduled -> prune (P2)', () => {
      coordinator.startSession('s')
      const { outcomes } = collect()
      // skip (synthetic) -> retry scheduled (real id overwrites lineage) -> prune.
      coordinator.markSkipped(2, 'analysis-2-g1f3')
      coordinator.analyzeMove('fen-2', 'g1f3', 'white', 2, 20)
      coordinator.pruneFromMoveIndex(2)
      // Replaying the original synthetic id must still skip (not be suppressed).
      coordinator.markSkipped(2, 'analysis-2-g1f3')
      const skipped = outcomes.filter((o) => o.status === 'skipped')
      expect(skipped).toHaveLength(2)
    })

    it('startSession emits a full reset (no fromMoveIndex) with the new epoch', () => {
      coordinator.startSession('s1')
      const resets: any[] = []
      coordinator.addAnalysisResetListener((i) => resets.push(i))
      const before = coordinator.getEpoch().generation
      coordinator.startSession('s2')
      expect(resets).toHaveLength(1)
      expect(resets[0].fromMoveIndex).toBeUndefined()
      expect(resets[0].generation).toBe(before + 1)
    })

    it('pruneFromMoveIndex tombstones pruned ids and emits a partial reset', () => {
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const id1 = coordinator.analyzeMove('fen-1', 'e7e5', 'black', 1, 20)
      const resets: any[] = []
      coordinator.addAnalysisResetListener((i) => resets.push(i))

      coordinator.pruneFromMoveIndex(1)

      expect(resets).toEqual([expect.objectContaining({ fromMoveIndex: 1 })])
      // A queued worker result for the pruned id is dropped (tombstone), not
      // treated as non-indexed (no lastAnalysis mutation).
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id: id1, move: 'e7e5', bestMove: 'd2d4',
          bestLine: null, bestEval: 0, playedEval: 0, playedEvalMate: null,
          delta: 0, classification: 'good',
        },
      })
      expect(coordinator.store.getState().lastAnalysis).toBeNull()
    })
  })

  // -----------------------------------------------------------------------
  // g-v21l: capability-gated publication, drill grading, and reuse
  // -----------------------------------------------------------------------
  describe('capability-gated publication and reuse (g-v21l)', () => {
    const reusable = (over: Record<string, unknown> = {}) => ({
      best_move_uci: 'c2c4',
      best_line_uci: ['c2c4', 'e7e5'],
      best_eval: 40,
      best_eval_mate: null,
      played_eval: 10,
      played_eval_mate: null,
      classification: 'inaccuracy',
      eval_delta: 30,
      interactive_analysis_reuse: true,
      game_analysis_reuse: true,
      ...over,
    })

    const settle = async (entry: Record<string, unknown>, move = 'e2e4') => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([[`fen-0::${move}`, entry]]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', move, 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
    }

    it('publishes from the atomic payload, ignoring contradictory generic fields', async () => {
      await settle({
        // Generic read fields describe a DIFFERENT, merely-readable row.
        best_move_uci: 'g1f3', best_line_uci: ['g1f3'], best_eval: -900,
        played_eval: -900, eval_delta: 999, classification: 'blunder',
        position_trusted: true, move_trusted: true,
        drill_best_move_uci: null, position_eval_loss_cp: null,
        publication_best: null,
        reusable_analysis: reusable(),
      })
      const result = coordinator.store.getState().analysisMap.get(0)
      expect(result).toBeTruthy()
      expect(result!.bestMove).toBe('c2c4')
      expect(result!.bestLine).toEqual(['c2c4', 'e7e5'])
      expect(result!.bestEval).toBe(40)
      expect(result!.playedEval).toBe(10)
      expect(result!.delta).toBe(30)
      expect(result!.classification).toBe('inaccuracy')
    })

    it('does NOT publish a tuple approved only for the interactive consumer', async () => {
      await settle({
        position_trusted: true, move_trusted: true,
        drill_best_move_uci: null, position_eval_loss_cp: null,
        publication_best: null,
        reusable_analysis: reusable({ game_analysis_reuse: false }),
      })
      // Interactive-only reuse cannot feed durable game outcomes: the worker owns
      // this index and nothing was published from the cache.
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })

    it('falls back to the worker for a null payload even when the row reads trusted', async () => {
      await settle({
        best_move_uci: 'c2c4', best_line_uci: ['c2c4', 'e7e5'], best_eval: 40,
        played_eval: 10, eval_delta: 30, classification: 'inaccuracy',
        position_trusted: true, move_trusted: true,
        drill_best_move_uci: null, position_eval_loss_cp: null,
        publication_best: null, reusable_analysis: null,
      })
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })

    it('falls back when the payload carries a non-finite delta', async () => {
      await settle({
        position_trusted: true, move_trusted: true,
        drill_best_move_uci: null, position_eval_loss_cp: null,
        publication_best: null,
        reusable_analysis: reusable({ eval_delta: null }),
      })
      expect(coordinator.store.getState().analysisMap.size).toBe(0)
    })

    it('reconciles only from publication_best.game_analysis_reuse', async () => {
      // A worker result that under-rates the played move, plus a publication_best
      // naming that same move as best -> promotion to the best-move star.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          position_trusted: true, move_trusted: false,
          drill_best_move_uci: null, position_eval_loss_cp: null,
          reusable_analysis: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: true,
            game_analysis_reuse: true,
          },
        }],
      ]))
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id, move: 'c2c4', bestMove: 'c2c4', bestLine: null,
          bestEval: 20, playedEval: 20, playedEvalMate: null, delta: 12,
          classification: 'excellent',
        },
      })
      const result = coordinator.store.getState().analysisMap.get(0)
      expect(result!.classification).toBe('best')
      expect(result!.delta).toBe(0)
    })

    it('performs NO reconciliation when publication_best is null but the row reads trusted', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          best_move_uci: 'c2c4', best_line_uci: ['c2c4', 'e7e5'],
          position_trusted: true, move_trusted: false,
          drill_best_move_uci: null, position_eval_loss_cp: null,
          reusable_analysis: null, publication_best: null,
        }],
      ]))
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id, move: 'c2c4', bestMove: 'c2c4', bestLine: null,
          bestEval: 20, playedEval: 20, playedEvalMate: null, delta: 12,
          classification: 'excellent',
        },
      })
      // The worker result reaches the store UNMODIFIED: a read grant must not
      // rewrite classification, delta, blunder, recordability or provenance.
      const result = coordinator.store.getState().analysisMap.get(0)!
      expect(result.classification).toBe('excellent')
      expect(result.delta).toBe(12)
      expect(result.blunder).toBe(false)
    })

    it('does NOT reconcile from the interactive flag alone', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          position_trusted: true, move_trusted: false,
          drill_best_move_uci: null, position_eval_loss_cp: null,
          reusable_analysis: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: true,
            game_analysis_reuse: false,
          },
        }],
      ]))
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id, move: 'c2c4', bestMove: 'c2c4', bestLine: null,
          bestEval: 20, playedEval: 20, playedEvalMate: null, delta: 12,
          classification: 'excellent',
        },
      })
      expect(coordinator.store.getState().analysisMap.get(0)!.classification).toBe('excellent')
    })

    it('reconciles from publication_best even with a null reusable_analysis', async () => {
      // The two surfaces are independent in BOTH directions: the canonical
      // position-only / mate cases keep working.
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          position_trusted: true, move_trusted: false,
          drill_best_move_uci: 'c2c4', position_eval_loss_cp: null,
          reusable_analysis: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: false,
            game_analysis_reuse: true,
          },
        }],
      ]))
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      ;(coordinator as any).handleWorkerMessage({
        data: {
          type: 'analysis', id, move: 'c2c4', bestMove: 'c2c4', bestLine: null,
          bestEval: 20, playedEval: 20, playedEvalMate: null, delta: 12,
          classification: 'excellent',
        },
      })
      expect(coordinator.store.getState().analysisMap.get(0)!.classification).toBe('best')
    })

    it('drill truth accepts ONLY the dedicated drill fields', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          // A readable, publishable row that holds NO drill grant: the generic
          // best move must not grade the drill.
          best_move_uci: 'c2c4', best_line_uci: ['c2c4', 'e7e5'], best_eval: 40,
          played_eval: 10, eval_delta: 30, classification: 'inaccuracy',
          position_trusted: true, move_trusted: true,
          drill_best_move_uci: null, position_eval_loss_cp: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: true,
            game_analysis_reuse: true,
          },
          reusable_analysis: reusable(),
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'c2c4', 0)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      // No drill grant -> the drill falls back to the worker channel, which
      // resolves from the published cache result via analysisMap.
      await expect(grade).resolves.toMatchObject({ source: 'worker' })
    })

    it('strictness-0 grades a mate position by exact UCI without awaiting the worker', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          move_san: null, best_move_uci: null, best_line_uci: null,
          best_eval: null, best_eval_mate: 3,
          played_eval: null, eval_delta: null, classification: null,
          position_trusted: false, move_trusted: false,
          // A canonical MATE position: a drill best move with a NULL loss.
          drill_best_move_uci: 'c2c4', position_eval_loss_cp: null,
          publication_best: null, reusable_analysis: null,
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'c2c4', 0)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      await expect(grade).resolves.toEqual({
        grade: 'pass', bestMove: 'c2c4', source: 'position', lossCp: null, evals: null,
      })
    })

    it('positive strictness still falls back when the drill loss is null', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::c2c4', {
          best_move_uci: 'c2c4', best_line_uci: ['c2c4', 'e7e5'], best_eval: 40,
          played_eval: 10, eval_delta: 30, classification: 'inaccuracy',
          position_trusted: true, move_trusted: true,
          drill_best_move_uci: 'c2c4', position_eval_loss_cp: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: true,
            game_analysis_reuse: true,
          },
          reusable_analysis: reusable(),
        }],
      ]))
      coordinator.startSession('s')
      coordinator.analyzeMove('fen-0', 'c2c4', 'white', 0, 20)
      const grade = coordinator.waitForDrillGrade(0, 'c2c4', 50)
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)
      await expect(grade).resolves.toMatchObject({ source: 'worker' })
    })

    it('a granted same-user browser hit publishes with no second worker request', async () => {
      lookupAnalysisCacheMock.mockResolvedValueOnce(new Map([
        ['fen-0::e2e4', {
          position_trusted: true, move_trusted: true,
          analysis_profile_id: 'browser-analysis-multipv-v2',
          drill_best_move_uci: null, position_eval_loss_cp: null,
          publication_best: {
            best_move_uci: 'c2c4',
            interactive_analysis_reuse: true,
            game_analysis_reuse: true,
          },
          reusable_analysis: reusable(),
        }],
      ]))
      coordinator.startSession('s')
      const id = coordinator.analyzeMove('fen-0', 'e2e4', 'white', 0, 20)
      const worker = (coordinator as any).worker as MockWorker
      worker.postMessage.mockClear()
      vi.advanceTimersByTime(200)
      await vi.advanceTimersByTimeAsync(0)

      expect(coordinator.store.getState().analysisMap.get(0)!.bestMove).toBe('c2c4')
      // The in-flight worker request is cancelled and no new one is dispatched.
      expect(worker.postMessage).toHaveBeenCalledWith({
        type: 'cancel-analysis', id,
      })
      expect(
        worker.postMessage.mock.calls.filter(
          ([m]: any[]) => m?.type === 'analyze-move',
        ),
      ).toHaveLength(0)
    })
  })
})
