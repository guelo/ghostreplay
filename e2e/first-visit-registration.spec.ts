import { expect, test } from '@playwright/test'

import { apiURL } from './env'

/**
 * Production serves the page without isolation headers, so the first visit runs
 * uncontrolled until coi-serviceworker.js activates and reloads it. The dev
 * server sends those headers itself, so they are removed here to get that visit.
 */
test('a first visit that the service worker reloads creates one account', async ({
  context,
  page,
}) => {
  const registrations: { first_touch_source?: string }[] = []
  context.on('request', (request) => {
    // The service worker re-sends the page's requests; count only the page's.
    if (
      request.serviceWorker() === null &&
      request.method() === 'POST' &&
      request.url() === `${apiURL}/api/auth/register`
    ) {
      registrations.push(request.postDataJSON())
    }
  })

  let documents = 0
  let markReloaded = () => {}
  const reloaded = new Promise<void>((resolve) => {
    markReloaded = resolve
  })
  page.on('domcontentloaded', () => {
    documents += 1
    if (documents === 2) markReloaded()
  })

  await page.route('/?utm_source=club', async (route) => {
    const response = await route.fetch()
    const headers = response.headers()
    delete headers['cross-origin-opener-policy']
    delete headers['cross-origin-embedder-policy']
    await route.fulfill({ response, headers })
  })
  // The unfavourable order, every time: the app is running before the worker is
  // registered, and a registration from the first load is answered too late.
  await page.addInitScript(() => {
    const { serviceWorker } = navigator
    const register = serviceWorker.register.bind(serviceWorker)
    serviceWorker.register = async (...args) => {
      while (!document.getElementById('root')?.hasChildNodes()) {
        await new Promise((resolve) => setTimeout(resolve, 10))
      }
      await new Promise((resolve) => setTimeout(resolve, 500))
      return register(...args)
    }
  })
  await page.route(`${apiURL}/api/auth/register`, async (route) => {
    await reloaded
    // The reload cancelled a request that the first load had sent.
    await route.continue().catch(() => {})
  })

  await page.goto('/?utm_source=club')
  await reloaded

  await page.waitForFunction(
    () => localStorage.getItem('ghost_replay_token_v2') !== null,
  )
  expect(
    await page.evaluate(() => ({
      isolated: window.crossOriginIsolated,
      controlled: navigator.serviceWorker.controller !== null,
    })),
  ).toEqual({ isolated: true, controlled: true })
  expect(registrations.map((body) => body.first_touch_source)).toEqual(['club'])
})
