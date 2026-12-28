import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const clearDrillMock = vi.fn()
vi.mock('../utils/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../utils/api')>()),
  clearDrill: (...args: unknown[]) => clearDrillMock(...args),
}))

import { ApiError, type DrillClearOutcome } from '../utils/api'
import { useDrillTallyStore } from '../stores/drillTallyStore'
import { useGameStore } from '../stores/useGameStore'
import { DRILL_CLEAR_SETTLE_MS, saveDrillClear, settleDrillClear } from './drillClear'

const request = { cleared_ply: 11 }
const later = { isFinish: false }
const outcome = (
  position_fen: string,
  extra: Partial<DrillClearOutcome> = {},
): DrillClearOutcome => ({
  position_fen,
  is_new: true,
  kind: 'first',
  elapsed_seconds: null,
  progress: { best_run: 3, clear_count: 1, missed_last_time: false },
  ...extra,
})
const tally = () => {
  const { cleared, firsts } = useDrillTallyStore.getState()
  return [cleared, firsts]
}
const status = () => useGameStore.getState().drillClearStatus
const never = () => new Promise(() => undefined)

describe('drillClear', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'error').mockImplementation(() => {})
    clearDrillMock.mockReset()
    useGameStore.getState().beginSession('s')
    useDrillTallyStore.setState({ cleared: 0, firsts: 0, counted: new Set() })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('reports a clear as saved only once the server has it', async () => {
    let respond!: (value: unknown) => void
    clearDrillMock.mockReturnValueOnce(new Promise((resolve) => (respond = resolve)))
    const saved = saveDrillClear('s', request, { isFinish: true })
    expect(status()).toBe('saving')
    respond({})
    await expect(saved).resolves.toEqual({})
    expect(status()).toBe('saved')
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
  })

  it('retries a lost clear once when the drill ends', async () => {
    clearDrillMock.mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce({})
    await expect(saveDrillClear('s', request, { isFinish: true })).resolves.toBeNull()
    expect(status()).toBe('failed')
    await settleDrillClear('s')
    expect(status()).toBe('saved')
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(2)
  })

  it('does not repeat a request the server refused', async () => {
    clearDrillMock.mockRejectedValueOnce(new ApiError('Not Found', { status: 404 }))
    await saveDrillClear('s', request, { isFinish: true })
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
    expect(status()).toBe('failed')
  })

  it('gives up waiting on a request that never answers', async () => {
    clearDrillMock.mockImplementation(never)
    void saveDrillClear('s', request, { isFinish: true })
    let settled = false
    const wait = settleDrillClear('s').then(() => (settled = true))
    await vi.advanceTimersByTimeAsync(2 * DRILL_CLEAR_SETTLE_MS - 1)
    expect(settled).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    await wait
    expect(clearDrillMock).toHaveBeenCalledTimes(2)
    expect(status()).toBe('failed')
  })

  it('leaves the next drill alone', async () => {
    clearDrillMock.mockRejectedValueOnce(new TypeError('offline'))
    const saved = saveDrillClear('s', request, { isFinish: true })
    useGameStore.setState({ sessionId: 'next', drillClearStatus: 'none' })
    await saved
    await settleDrillClear('next')
    expect(status()).toBe('none')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
  })

  it('counts one clear per variation and drill, however often it is reported', async () => {
    // The finishing move clears the target and a book reply at once.
    const response = { finish: outcome('target', { kind: 'repeat' }), variation: outcome('reply') }
    clearDrillMock.mockResolvedValue(response)
    await saveDrillClear('s', request, { isFinish: true })
    await saveDrillClear('s', request, { isFinish: true })
    expect(tally()).toEqual([1, 1])
    expect(useGameStore.getState().drillClears).toHaveLength(2)

    // A clear with no book reply counts too, and so does the same one in another drill.
    useGameStore.getState().beginSession('t')
    clearDrillMock.mockResolvedValue({ finish: outcome('reply', { kind: 'repeat' }), variation: null })
    await saveDrillClear('t', request, { isFinish: true })
    expect(tally()).toEqual([2, 1])
    expect(useGameStore.getState().drillClears).toHaveLength(1)
  })

  it('counts a clear that lands after its drill was replaced, without showing it', async () => {
    clearDrillMock.mockResolvedValue({ finish: null, variation: outcome('reply') })
    const saved = saveDrillClear('s', request, later)
    useGameStore.getState().beginSession('next')
    await saved
    expect(tally()).toEqual([1, 1])
    expect(useGameStore.getState().drillClears).toEqual([])
    expect(status()).toBe('none')
  })

  it('keeps a saved finish when a later clear is lost, and retries only the lost one', async () => {
    clearDrillMock
      .mockResolvedValueOnce({ finish: outcome('target') })
      .mockRejectedValueOnce(new TypeError('offline'))
      .mockResolvedValueOnce({ finish: null, variation: outcome('deeper') })
    await saveDrillClear('s', request, { isFinish: true })
    await saveDrillClear('s', { cleared_ply: 13 }, later)
    expect(status()).toBe('saved')
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(3)
    expect(clearDrillMock).toHaveBeenLastCalledWith('s', { cleared_ply: 13 })
    expect(useGameStore.getState().drillClears.map((c) => c.position_fen)).toEqual(['target', 'deeper'])
  })

  it('waits for every unsaved clear at once', async () => {
    clearDrillMock.mockImplementation(never)
    void saveDrillClear('s', request, { isFinish: true })
    void saveDrillClear('s', { cleared_ply: 13 }, later)
    const wait = settleDrillClear('s')
    await vi.advanceTimersByTimeAsync(2 * DRILL_CLEAR_SETTLE_MS)
    await wait
    expect(clearDrillMock).toHaveBeenCalledTimes(4)
    expect(status()).toBe('failed')
  })

  it('keeps a clear that lands before the loaded history', async () => {
    clearDrillMock.mockResolvedValue({ finish: null, variation: outcome('reply') })
    await saveDrillClear('s', request, later)
    const old = { best_run: 1, clear_count: 0, missed_last_time: true }
    useGameStore.getState().loadDrillVariations('gone', { reply: old })
    expect(useGameStore.getState().drillVariations).toBeNull()
    useGameStore.getState().loadDrillVariations('s', { reply: old, other: old })
    expect(useGameStore.getState().drillVariations).toEqual({
      reply: outcome('reply').progress,
      other: old,
    })
  })
})
