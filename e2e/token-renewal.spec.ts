import { expect, test } from './fixtures/auth'
import { apiURL } from './env'

const TOKEN_KEY = 'ghost_replay_token_v2'

test('a tab left open past token expiry keeps working without a reload', async ({
  page,
  loginAs,
}) => {
  await loginAs(page, 'due')
  await page.goto('/blunders')
  await expect(page.getByRole('option').first()).toBeVisible()

  // Stand in for the seven days: same account, already expired. The server
  // would refuse it, being unsigned as well.
  const expiredToken = await page.evaluate((key) => {
    const [header, body] = localStorage.getItem(key)!.split('.')
    const payload = JSON.parse(atob(body.replace(/-/g, '+').replace(/_/g, '/')))
    const token = `${header}.${btoa(JSON.stringify({ ...payload, exp: 1 }))}.unsigned`
    localStorage.setItem(key, token)
    return token
  }, TOKEN_KEY)

  const logins: string[] = []
  const unauthorized: string[] = []
  page.on('response', (response) => {
    if (!response.url().startsWith(`${apiURL}/api/`)) return
    if (response.status() === 401) unauthorized.push(response.url())
    if (response.url().endsWith('/api/auth/login') && response.request().method() === 'POST') {
      logins.push(response.url())
    }
  })
  const history = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === '/api/history' &&
      response.request().method() === 'GET',
  )

  // Inside the app: a reload would put the fixture's token back.
  await page.getByRole('link', { name: 'History', exact: true }).first().click()

  const response = await history
  expect(response.status()).toBe(200)
  expect((await response.json()).games.length).toBeGreaterThan(0)
  await expect(page.getByText('No games played yet')).toHaveCount(0)
  expect(logins).toHaveLength(1)
  expect(unauthorized).toEqual([])
  expect(await page.evaluate((key) => localStorage.getItem(key), TOKEN_KEY)).not.toBe(
    expiredToken,
  )
})

test('a page load recovers when the server refuses an unexpired token', async ({
  page,
  loginAs,
}) => {
  await loginAs(page, 'due')
  // Runs after the fixture's script: a token signed with a key the server no
  // longer uses.
  await page.addInitScript((key) => {
    const [header, body] = localStorage.getItem(key)!.split('.')
    localStorage.setItem(key, `${header}.${body}.${'A'.repeat(43)}`)
  }, TOKEN_KEY)

  const logins: string[] = []
  const refused: string[] = []
  page.on('response', (response) => {
    if (!response.url().startsWith(`${apiURL}/api/`)) return
    if (response.status() === 401) refused.push(response.url())
    if (response.url().endsWith('/api/auth/login') && response.request().method() === 'POST') {
      logins.push(response.url())
    }
  })

  await page.goto('/blunders')

  await expect(page.getByRole('option').first()).toBeVisible()
  expect(refused.length).toBeGreaterThan(0)
  expect(logins).toHaveLength(1)
  expect(
    await page.evaluate((key) => localStorage.getItem(key)!.split('.')[2], TOKEN_KEY),
  ).not.toBe('A'.repeat(43))
})
