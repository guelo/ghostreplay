import { expect, test } from '@playwright/test'

type WorkerMessage = { type: string; line?: string; error?: string; message?: string }

test('stockfish wrapper worker boots to ready in the browser', async ({ page }) => {
  await page.goto('/')
  await expect(page.locator('.home-hero')).toBeVisible()

  const boot = await page.evaluateHandle(() => {
    const messages: WorkerMessage[] = []
    const worker = new Worker('/src/workers/stockfishWorker.ts?worker_file&type=module', {
      type: 'module',
    })

    worker.addEventListener('message', (event: MessageEvent) => {
      const data = event.data as { type?: string; line?: string; error?: string }
      messages.push({
        type: data.type ?? 'unknown',
        line: data.line,
        error: data.error,
      })
    })
    worker.addEventListener('error', (event: ErrorEvent) => {
      messages.push({ type: 'error-event', message: event.message })
    })

    return { worker, messages }
  })

  // No budget of its own: compiling the WASM takes as long as a busy machine
  // makes it, and a worker that is still loading is not broken. `timeout: 0`
  // leaves the test timeout as the only ceiling, and a boot that never settles
  // fails with the messages received so far.
  await expect
    .poll(() => boot.evaluate(({ messages }) => messages), { timeout: 0 })
    .toContainEqual(
      expect.objectContaining({ type: expect.stringMatching(/^(ready|error|error-event)$/) }),
    )

  const messages = await boot.evaluate(({ worker, messages }) => {
    worker.terminate()
    return messages
  })

  expect(messages.some((message) => message.type === 'booted')).toBe(true)
  expect(messages.some((message) => message.type === 'ready')).toBe(true)
  expect(messages.some((message) => message.type === 'error')).toBe(false)
  expect(messages.some((message) => message.type === 'error-event')).toBe(false)
})
