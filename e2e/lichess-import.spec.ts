import { expect, test, type Page } from '@playwright/test'

/**
 * Lichess itself is always mocked: it answers the export with 404 for HeadlessChrome.
 * The games are made up. Each test signs in as the new anonymous account of its page.
 */
const DAY_MS = 24 * 3600 * 1000

/** White's 3.h3 is judged a mistake, so the game creates a target. */
const lichessGame = (index: number) => {
  const ended = Date.now() - (index + 1) * DAY_MS
  const moves = 'e4 e5 Nf3 Nc6 h3 a6 Bb5 Nf6 d3 d6'
  const analysis: object[] = moves.split(' ').map(() => ({ eval: 20 }))
  analysis[4] = {
    eval: -120,
    best: 'f1b5',
    variation: 'Bb5 a6 Ba4 Nf6',
    judgment: { name: 'Mistake', comment: 'Mistake. Bb5 was best.' },
  }
  return {
    id: `e2egam${String(index).padStart(2, '0')}`,
    rated: true,
    variant: 'standard',
    speed: 'blitz',
    perf: 'blitz',
    status: 'resign',
    winner: 'white',
    createdAt: ended - 9 * 60_000,
    lastMoveAt: ended,
    players: {
      white: { user: { name: 'Player_1', id: 'player_1' }, rating: 1650 },
      black: {
        user: { name: 'an_opponent_with_a_long_name', id: 'an_opponent_with_a_long_name' },
        rating: 1702,
      },
    },
    moves,
    analysis,
  }
}

const mockLichess = async (page: Page, games: object[]): Promise<void> => {
  const headers = { 'access-control-allow-origin': '*' }
  await page.route('https://lichess.org/**', async (route) => {
    const { pathname } = new URL(route.request().url())
    if (pathname === '/api/user/player_1' || pathname === '/api/user/Player_1') {
      await route.fulfill({
        headers,
        json: {
          id: 'player_1',
          username: 'Player_1',
          perfs: { blitz: { rating: 1650 }, rapid: { rating: 1720 } },
          count: { all: 321 },
          createdAt: Date.UTC(2019, 5, 1),
        },
      })
    } else if (pathname === '/api/games/user/Player_1') {
      await route.fulfill({
        headers,
        contentType: 'application/x-ndjson',
        body: games.map((game) => `${JSON.stringify(game)}\n`).join(''),
      })
    } else {
      await route.fulfill({ headers, status: 404, json: { error: 'Not found' } })
    }
  })
}

const importButton = (page: Page) =>
  page.getByRole('button', { name: 'Import from Lichess' })

test('a new player imports games and sees them in History', async ({ page }) => {
  await mockLichess(page, Array.from({ length: 12 }, (_, index) => lichessGame(index)))
  await page.goto('/history')
  await importButton(page).click()

  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Lichess username').fill('player_1')
  await dialog.getByRole('button', { name: 'Continue' }).click()
  await expect(dialog.getByText('Import games of Player_1?')).toBeVisible()
  await dialog.getByRole('button', { name: 'Import', exact: true }).click()

  const count = (label: string) =>
    dialog
      .locator('dl > div')
      .filter({ has: page.getByText(label, { exact: true }) })
      .locator('dd')
  await expect(dialog.getByText(/^Your Elo is \d+\.$/)).toBeVisible()
  await expect(count('Imported')).toHaveText('12')
  // The games share the position of the mistake.
  await expect(count('New ghost targets')).toHaveText('1')
  await dialog.getByRole('button', { name: 'Done' }).click()

  await expect(page.locator('.analysis-board')).toBeVisible()
  await expect(page.getByRole('link', { name: 'View this game on Lichess' })).toBeVisible()

  // Again: the account is known, and so is every game.
  await importButton(page).click()
  await expect(dialog.getByLabel('Lichess username')).toHaveValue('Player_1')
  await dialog.getByRole('button', { name: 'Continue' }).click()
  await expect(dialog.getByText('There are no new games to import.')).toBeVisible()
  await expect(count('Already imported')).toHaveText('12')
})

test('imported games can be removed, and imported again', async ({ page }) => {
  await mockLichess(page, [lichessGame(0), lichessGame(1)])
  await page.goto('/history')
  const dialog = page.getByRole('dialog')
  const importGames = async () => {
    await importButton(page).click()
    await dialog.getByLabel('Lichess username').fill('player_1')
    await dialog.getByRole('button', { name: 'Continue' }).click()
    await dialog.getByRole('button', { name: 'Import', exact: true }).click()
    await expect(dialog.getByText(/^Your Elo is \d+\.$/)).toBeVisible()
    await dialog.getByRole('button', { name: 'Done' }).click()
    await expect(page.locator('.analysis-board')).toBeVisible()
  }
  await importGames()

  await importButton(page).click()
  await expect(dialog.getByText('Imported so far: 2 games from Player_1.')).toBeVisible()
  await dialog.getByRole('button', { name: 'Remove imported games' }).click()
  await dialog.getByRole('button', { name: 'Remove 2 games' }).click()

  await expect(page.getByText(/^Removed 2 games and 1 ghost target\./)).toBeVisible()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('No games played yet')).toBeVisible()

  await importGames()
  await expect(page.getByText(/^Removed 2 games/)).toHaveCount(0)
})

test('the import button fits beside the selector, or into its popup', async ({ page }) => {
  await mockLichess(page, [lichessGame(0)])
  await page.goto('/history')
  await importButton(page).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Lichess username').fill('player_1')
  await dialog.getByRole('button', { name: 'Continue' }).click()
  await dialog.getByRole('button', { name: 'Import', exact: true }).click()
  await dialog.getByRole('button', { name: 'Done' }).click()
  await expect(page.locator('.analysis-board')).toBeVisible()

  const row = page.locator('.game-selector-row')
  const overflow = () =>
    page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    )
  for (const [width, height] of [[721, 900], [1100, 800], [1440, 900]]) {
    await page.setViewportSize({ width, height })
    await expect(importButton(page)).toBeVisible()
    expect(await overflow(), `overflow at ${width}`).toBe(0)
    const selector = await page.locator('.custom-dropdown__trigger').boundingBox()
    // Nothing in the row may take height from the board.
    expect((await row.boundingBox())!.height).toBeCloseTo(selector!.height, 0)
  }
  for (const [width, height] of [[320, 568], [390, 844]]) {
    await page.setViewportSize({ width, height })
    await expect(importButton(page)).toHaveCount(0)
    await page.locator('.custom-dropdown__trigger').click()
    await importButton(page).click()
    const box = (await dialog.boundingBox())!
    expect(box.x).toBeGreaterThanOrEqual(0)
    expect(box.x + box.width).toBeLessThanOrEqual(width)
    expect(await overflow(), `overflow at ${width}`).toBe(0)
    await dialog.getByRole('button', { name: 'Cancel' }).click()
  }
})
