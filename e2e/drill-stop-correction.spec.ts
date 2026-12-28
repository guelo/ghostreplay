import { expect, test, type Page } from '@playwright/test'
import { startSicilianDrillAsWhite } from './fixtures/drill'

/**
 * The drill-stop correction in a real browser (g-pas3x). The arrow pulse selects
 * react-chessboard's arrows by their stroke, which jsdom cannot check.
 *
 * No seeded login: /play registers a fresh anonymous account. A real drill writes
 * data, and the seeded accounts are shared with other specs.
 */

const PLAYED_STROKE = 'rgba(248, 113, 113, 0.8)'
const SUGGESTION_STROKE = 'rgba(52, 211, 153, 0.8)'

type StartedAnimation = { name: string; stroke: string | null }

const recordAnimations = (page: Page) =>
  page.addInitScript(() => {
    const started: StartedAnimation[] = []
    Object.assign(window, { __startedAnimations: started })
    document.addEventListener('animationstart', (event) => {
      started.push({
        name: event.animationName,
        stroke: (event.target as Element).getAttribute('stroke'),
      })
    })
  })

const drillPulses = (page: Page): Promise<StartedAnimation[]> =>
  page.evaluate(() =>
    (
      window as unknown as { __startedAnimations: StartedAnimation[] }
    ).__startedAnimations.filter(({ name }) =>
      ['drill-stop-perimeter-pulse', 'drill-suggestion-pulse'].includes(name),
    ),
  )

const board = (page: Page) => page.locator('.chessboard-square-measure')
const arrows = (page: Page, stroke: string) =>
  board(page).locator(`path[stroke="${stroke}"]`)
const stopPanel = (page: Page) =>
  page.getByRole('region', { name: 'Drill stopped — choose next action' })

/**
 * Open /play and wait for its anonymous account. The Drill panel requests the
 * openings as soon as it opens and does not retry, so opening it before the
 * account's token exists leaves it on "Failed to load openings".
 */
const openPlayAsNewVisitor = async (page: Page) => {
  await page.goto('/play')
  await page.waitForFunction(
    () => localStorage.getItem('ghost_replay_token_v2') !== null,
    undefined,
    { timeout: 60_000 },
  )
}

/** The board's box in document coordinates, so scrolling does not move it. */
const boardBox = (page: Page) =>
  board(page).evaluate((element) => {
    const { x, y, width, height } = element.getBoundingClientRect()
    return { x: x + window.scrollX, y: y + window.scrollY, width, height }
  })

/**
 * Play 1.a3, which leaves the drill's only route. The real route check is held
 * until the board has been measured with the move on it, so the returned box
 * differs from a later one only if the stop itself changed the layout.
 */
const stopOffRoute = async (page: Page) => {
  let release = () => {}
  const released = new Promise<void>((resolve) => {
    release = resolve
  })
  await page.route('**/route-check', async (route) => {
    await released
    await route.continue()
  })

  for (const square of ['a2', 'a3']) {
    await board(page).locator(`[data-square="${square}"]`).click()
  }
  await expect(
    page.locator('.move-list-grid .move-button, .h-move').first(),
  ).toBeVisible()
  const boxBeforeStop = await boardBox(page)
  release()

  await expect(stopPanel(page)).toBeVisible({ timeout: 60_000 })
  return boxBeforeStop
}

const expectCorrection = async (page: Page) => {
  await expect(arrows(page, PLAYED_STROKE)).toHaveCount(1)
  await expect(arrows(page, SUGGESTION_STROKE)).toHaveCount(1)
  await expect(stopPanel(page)).toContainText('You played a3')
  await expect(stopPanel(page)).toContainText('Route move e4')
  await expect(page.locator('.end-game-fanfare')).toHaveCount(0)
}

test('a drill stop pulses the board edge and the green arrow without covering the board', async ({
  page,
}) => {
  test.setTimeout(300_000)
  await page.setViewportSize({ width: 390, height: 844 })
  await recordAnimations(page)
  await openPlayAsNewVisitor(page)
  await startSicilianDrillAsWhite(page, 'Standard')

  const boxBeforeStop = await stopOffRoute(page)
  await expectCorrection(page)

  await expect
    .poll(() => drillPulses(page))
    .toEqual([
      { name: 'drill-stop-perimeter-pulse', stroke: null },
      { name: 'drill-suggestion-pulse', stroke: SUGGESTION_STROKE },
    ])
  expect(await boardBox(page)).toEqual(boxBeforeStop)

  const banner = page.locator('.drill-stop-banner')
  await expect(banner).toBeInViewport({ ratio: 1 })
  const bannerTop = await banner.evaluate(
    (element) => element.getBoundingClientRect().top + window.scrollY,
  )
  expect(bannerTop).toBeGreaterThanOrEqual(
    boxBeforeStop.y + boxBeforeStop.height,
  )

  // The arrows outlast the pulses.
  await expect(page.locator('.drill-stop-perimeter')).toHaveCount(0)
  await expectCorrection(page)
})

test('a drill stop shows its correction without pulses under reduced motion', async ({
  page,
}) => {
  test.setTimeout(300_000)
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await recordAnimations(page)
  await openPlayAsNewVisitor(page)
  await startSicilianDrillAsWhite(page, 'Standard')

  const boxBeforeStop = await stopOffRoute(page)
  await expectCorrection(page)
  expect(await boardBox(page)).toEqual(boxBeforeStop)

  // Past the pulse window, so a late animation would have been recorded.
  await expect(page.locator('.drill-stop-perimeter')).toHaveCount(0)
  expect(await drillPulses(page)).toEqual([])
})
