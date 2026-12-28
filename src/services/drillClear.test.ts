import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const clearDrillMock = vi.fn()
vi.mock('../utils/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../utils/api')>()),
  clearDrill: (...args: unknown[]) => clearDrillMock(...args),
}))

import { ApiError } from '../utils/api'
import { useGameStore } from '../stores/useGameStore'
import { DRILL_CLEAR_SETTLE_MS, saveDrillClear, settleDrillClear } from './drillClear'

const request = { cleared_ply: 11 }
const status = () => useGameStore.getState().drillClearStatus
const never = () => new Promise(() => undefined)

describe('drillClear', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'error').mockImplementation(() => {})
    clearDrillMock.mockReset()
    useGameStore.setState({ sessionId: 's', drillClearStatus: 'none' })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('reports a clear as saved only once the server has it', async () => {
    let respond!: (value: unknown) => void
    clearDrillMock.mockReturnValueOnce(new Promise((resolve) => (respond = resolve)))
    const saved = saveDrillClear('s', request)
    expect(status()).toBe('saving')
    respond({})
    await expect(saved).resolves.toBe(true)
    expect(status()).toBe('saved')
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
  })

  it('retries a lost clear once when the drill ends', async () => {
    clearDrillMock.mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce({})
    await expect(saveDrillClear('s', request)).resolves.toBe(false)
    expect(status()).toBe('failed')
    await settleDrillClear('s')
    expect(status()).toBe('saved')
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(2)
  })

  it('does not repeat a request the server refused', async () => {
    clearDrillMock.mockRejectedValueOnce(new ApiError('Not Found', { status: 404 }))
    await saveDrillClear('s', request)
    await settleDrillClear('s')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
    expect(status()).toBe('failed')
  })

  it('gives up waiting on a request that never answers', async () => {
    clearDrillMock.mockImplementation(never)
    void saveDrillClear('s', request)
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
    const saved = saveDrillClear('s', request)
    useGameStore.setState({ sessionId: 'next', drillClearStatus: 'none' })
    await saved
    await settleDrillClear('next')
    expect(status()).toBe('none')
    expect(clearDrillMock).toHaveBeenCalledTimes(1)
  })
})
