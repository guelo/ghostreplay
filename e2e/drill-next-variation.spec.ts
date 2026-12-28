import { expect, test, type Page } from '@playwright/test'
import { startSicilianDrill } from './fixtures/drill'

/**
 * Scheduled replies against the real backend (g-acsr): the server picks a reply below the
 * chosen opening, the opponent plays it, and Next variation stays under that opening.
 *
 * /play registers a fresh anonymous account, because a real drill writes data.
 */

const board = (page: Page) => page.locator('.chessboard-square-measure')
const guide = (page: Page) => page.getByRole('group', { name: 'Moves to the drill' })
const moves = (page: Page) => page.locator('.move-list-grid .move-button, .h-move')

const play = async (page: Page, from: string, to: string) => {
  for (const square of [from, to]) {
    await board(page).locator(`[data-square="${square}"]`).click()
  }
}

const boardBox = (page: Page) =>
  board(page).evaluate((element) => {
    const { x, y, width, height } = element.getBoundingClientRect()
    return { x: x + window.scrollX, y: y + window.scrollY, width, height }
  })

for (const viewport of [
  { width: 390, height: 844 },
  { width: 1280, height: 800 },
]) {
  test(`Next variation drills another reply to the chosen opening (${viewport.width}px)`, async ({
    page,
  }) => {
    test.setTimeout(300_000)
    await page.setViewportSize(viewport)
    const starts: { opening_key: string; schedule?: unknown }[] = []
    page.on('request', (request) => {
      if (request.url().endsWith('/api/drills/start')) starts.push(request.postDataJSON())
    })
    await page.goto('/play')
    await page.waitForFunction(
      () => localStorage.getItem('ghost_replay_token_v2') !== null,
      undefined,
      { timeout: 60_000 },
    )
    await startSicilianDrill(page, 'Black', 'Lenient')

    // 1.e4 is played, and the guide names the move the drill needs, then the reply.
    await expect(moves(page)).toHaveCount(1, { timeout: 60_000 })
    await expect(guide(page)).toContainText(/1\.\.\.c5 2\.\S+$/)
    await play(page, 'a7', 'a6')
    await page.getByRole('button', { name: 'Next variation' }).click({ timeout: 60_000 })

    await expect(moves(page)).toHaveCount(1, { timeout: 60_000 })
    await expect(guide(page)).toContainText(/1\.\.\.c5 2\.\S+$/)
    const assigned = (await guide(page).innerText()).split('2.').pop()!.trim()
    const boxWithGuide = await boardBox(page)

    await play(page, 'c7', 'c5')
    await expect(moves(page)).toHaveCount(3, { timeout: 60_000 })
    await expect(moves(page).nth(2)).toContainText(assigned)
    await expect(page.locator('.chess-start-error')).toContainText('Drill is live', {
      timeout: 60_000,
    })
    // At the target it would give away the player's next move.
    await expect(guide(page)).toHaveCount(0)
    expect(await boardBox(page)).toEqual(boxWithGuide)

    expect(starts).toHaveLength(2)
    expect(starts[1].opening_key).toBe(starts[0].opening_key)
    expect(starts.map((start) => start.schedule)).toEqual([
      { kind: 'next', focus: null },
      { kind: 'next', focus: null },
    ])
  })
}
