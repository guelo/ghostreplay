import { expect, test, type Page, type Request } from '@playwright/test'

/**
 * How long `POST /api/game/start` may take.
 *
 * It normally answers within a few seconds even with the whole suite running, but
 * it shares one backend process and one SQLite file with every other worker. A
 * single 15s wait used to cover both this request and the render after it, and
 * ran out once on a loaded machine without showing which of them was late
 * (g-e2e-2col-badge-flake). Waiting longer costs a passing run nothing.
 */
const GAME_START_TIMEOUT_MS = 30_000

/**
 * Shorter than the request's budget, which runs alongside it, so that a covered
 * button fails as a blocked click naming the element in the way rather than as a
 * response that never came.
 */
const CLICK_TIMEOUT_MS = 10_000

/**
 * Added to the calling test's limit. The waits below can use 75s between them,
 * past the usual 60s limit, and a slow start should not eat the time the test
 * needs for its moves.
 */
const EXTRA_TEST_TIME_MS = 60_000

const isGameStart = (request: Request): boolean =>
  request.method() === 'POST' &&
  new URL(request.url()).pathname === '/api/game/start'

/**
 * Start a game as White from a freshly loaded /game, and wait until it is live.
 *
 * The request and the render are waited for separately. The badge only appears
 * once the request succeeds, so a single wait on it reports a slow backend, a
 * dropped connection, a rejected start and a UI that never went live as the same
 * missing element.
 */
export const startNewGameAsWhite = async (page: Page): Promise<void> => {
  const testInfo = test.info()
  // 0 means no limit (--debug sets it), and adding to it would impose one.
  if (testInfo.timeout > 0) {
    testInfo.setTimeout(testInfo.timeout + EXTRA_TEST_TIME_MS)
  }

  // A fresh /game load opens the setup overlay by itself. It mounts together with
  // the "New game" banner and covers it, so wait for the overlay however long the
  // page takes; the banner is never the way in.
  const playWhiteButton = page.getByRole('button', { name: /play white/i })
  await expect(playWhiteButton).toBeVisible({ timeout: 30_000 })

  // Choosing a side starts the game directly; there is no separate submit.
  // A request that dies without a response only shows up as 'requestfailed'.
  const [outcome] = await Promise.all([
    Promise.race([
      page.waitForResponse((response) => isGameStart(response.request()), {
        timeout: GAME_START_TIMEOUT_MS,
      }),
      page.waitForEvent('requestfailed', {
        predicate: isGameStart,
        timeout: GAME_START_TIMEOUT_MS,
      }),
    ]),
    playWhiteButton.click({ timeout: CLICK_TIMEOUT_MS }),
  ])
  if ('failure' in outcome) {
    throw new Error(
      `POST /api/game/start got no response: ${outcome.failure()?.errorText}`,
    )
  }
  if (!outcome.ok()) {
    throw new Error(
      `POST /api/game/start returned ${outcome.status()}: ${await outcome.text()}`,
    )
  }

  await expect(page.locator('.game-status-badge--live')).toBeVisible()
  await expect(page.locator('.chessboard-board-area')).toBeVisible()
}
