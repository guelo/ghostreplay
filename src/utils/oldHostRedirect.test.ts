import { describe, expect, it, vi } from 'vitest'
import { redirectFromOldHost } from './oldHostRedirect'

const locationAt = (url: string) => {
  const { hostname, pathname, search, hash } = new URL(url)
  return { hostname, pathname, search, hash, replace: vi.fn() }
}

describe('redirectFromOldHost', () => {
  it('sends the old address to the same page on chessghosts.com', () => {
    const location = locationAt('https://ghostreplay.vercel.app/history?game=7#move-3')

    expect(redirectFromOldHost(location)).toBe(true)
    expect(location.replace).toHaveBeenCalledExactlyOnceWith(
      'https://chessghosts.com/history?game=7#move-3',
    )
  })

  it.each([
    'https://chessghosts.com/history',
    'https://ghostreplay-git-branch-team.vercel.app/history',
    'http://localhost:5173/history',
  ])('stays on %s', (url) => {
    const location = locationAt(url)

    expect(redirectFromOldHost(location)).toBe(false)
    expect(location.replace).not.toHaveBeenCalled()
  })
})
