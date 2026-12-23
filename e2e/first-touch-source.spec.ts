import { expect, test } from '@playwright/test'

test('a tracked link reaches registration with Do Not Track on', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'doNotTrack', { get: () => '1' })
  })
  const registration = page.waitForResponse(
    (response) =>
      response.url().endsWith('/api/auth/register') &&
      response.request().method() === 'POST',
  )

  await page.goto('/?utm_source=club')

  const response = await registration
  expect(response.status()).toBe(201)
  expect(response.request().postDataJSON().first_touch_source).toBe('club')
})
