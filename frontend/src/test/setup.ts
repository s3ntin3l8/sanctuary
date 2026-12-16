import '@testing-library/jest-dom/vitest'

import { cleanup, configure } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'

import { setDisplayTimeZone } from '../time'

// CI runners are slow and queries resolve through fetch + React Query.
configure({ asyncUtilTimeout: 4000 })

// Pages read dates in the workspace zone, which the shell sets in the app.
beforeEach(() => setDisplayTimeZone('UTC'))
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

// jsdom has no layout: stub the observers, scroll APIs and matchMedia (jsdom's own
// answers for a 1024px viewport) the reader uses.
class NoopObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords() {
    return []
  }
}
// Assigned directly (not vi.stubGlobal) so `unstubGlobals` keeps them across tests.
Object.assign(globalThis, { IntersectionObserver: NoopObserver, ResizeObserver: NoopObserver })
window.matchMedia = (query: string) => ({
  matches: true,
  media: query,
  onchange: null,
  addListener() {},
  removeListener() {},
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent: () => false,
})
Element.prototype.scrollIntoView ??= function scrollIntoView() {}
