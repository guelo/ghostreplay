(function initCOISW() {
  if (typeof window === 'undefined') {
    const addHeaders = (headers) => {
      headers.set('Cross-Origin-Embedder-Policy', 'require-corp')
      headers.set('Cross-Origin-Opener-Policy', 'same-origin')
      return headers
    }

    self.addEventListener('install', () => {
      self.skipWaiting()
    })

    self.addEventListener('activate', (event) => {
      event.waitUntil(self.clients.claim())
    })

    self.addEventListener('message', (event) => {
      if (event.data && event.data.type === 'claim-clients') {
        self.skipWaiting()
        void self.clients.claim()
      }
    })

    self.addEventListener('fetch', (event) => {
      const { request } = event

      if (request.cache === 'only-if-cached' && request.mode !== 'same-origin') {
        return
      }

      event.respondWith(
        (async () => {
          const response = await fetch(request)
          const newHeaders = addHeaders(new Headers(response.headers))

          return new Response(response.body, {
            status: response.status,
            statusText: response.statusText,
            headers: newHeaders,
          })
        })(),
      )
    })

    return
  }

  if (window.crossOriginIsolated || !('serviceWorker' in navigator)) {
    return
  }

  // Resolves once this page load is known to stay. It never resolves when the
  // page is about to reload, so work that must not run twice can wait for it
  // (src/utils/isolationReload.ts).
  let keepPage
  window.isolationReloadRuledOut = new Promise((resolve) => {
    keepPage = resolve
  })

  const register = async () => {
    try {
      const registration = await navigator.serviceWorker.register('/coi-serviceworker.js', {
        scope: '/',
        type: 'classic',
      })

      let needsReload = !navigator.serviceWorker.controller

      const activate = () => {
        if (needsReload) {
          window.location.reload()
        } else {
          keepPage()
        }
      }

      if (registration.installing) {
        registration.installing.addEventListener('statechange', (event) => {
          if (event.target?.state === 'activated') {
            activate()
          } else if (event.target?.state === 'redundant') {
            keepPage()
          }
        })
      } else if (registration.active) {
        registration.active.postMessage({ type: 'claim-clients' })
        activate()
      } else {
        keepPage()
      }
    } catch (error) {
      keepPage()
      console.warn('Unable to register COOP/COEP service worker', error)
    }
  }

  register()
})()
