import { expect, it } from 'vitest'

// A plain-object stand-in behaves differently from a browser's Storage, for example
// when a test spies on getItem. That once hid a CI failure on newer Node versions.
it.each(['localStorage', 'sessionStorage'] as const)('gives tests a real %s', (name) => {
  expect(window[name]).toBeInstanceOf(Storage)
  expect(globalThis[name]).toBe(window[name])
})
