import { expect, test } from './fixtures/auth'
import { apiURL } from './env'

test('a logout in one tab clears History in another', async ({
  page,
  context,
  loginAs,
}) => {
  const registrations: string[] = []
  context.on('request', (request) => {
    if (request.url() === `${apiURL}/api/auth/register` && request.method() === 'POST') {
      registrations.push(request.url())
    }
  })
  // Hold the replacement account back, to see the time without a user.
  let release = () => {}
  const released = new Promise<void>((resolve) => {
    release = resolve
  })
  await context.route(`${apiURL}/api/auth/register`, async (route) => {
    if (route.request().method() === 'POST') await released
    await route.continue()
  })

  await loginAs(page, 'due')
  await page.goto('/history')
  const board = page.locator('.analysis-board')
  await expect(board).toBeVisible()

  // Signed in through the shared storage; only the first tab has the fixture's
  // script, which would put the old account back on a reload.
  const otherTab = await context.newPage()
  await otherTab.goto('/history')
  await otherTab.getByRole('button', { name: 'Log out' }).click()

  for (const tab of [otherTab, page]) {
    await expect(tab.getByText('Loading games...')).toBeVisible()
    await expect(tab.locator('.analysis-board')).toHaveCount(0)
    await expect(tab.getByRole('button', { name: 'Log out' })).toHaveCount(0)
  }

  release()
  for (const tab of [otherTab, page]) {
    await expect(tab.getByText('No games played yet')).toBeVisible()
    await expect(tab.getByRole('link', { name: 'Register' })).toBeVisible()
  }
  expect(registrations).toHaveLength(1)
})
