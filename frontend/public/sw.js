/* Paisa service worker.

   - The app shell and hashed static assets are precached and served
     cache-first. The precache list and cache name are injected at build time
     by the `paisa-sw` Vite plugin (vite.config.js); in dev this file is never
     registered.
   - /api/* is NETWORK-ONLY and is never written to Cache Storage:
     authenticated financial data must not persist across logout or users on a
     shared device. The worker simply does not intercept those requests.
   - Navigations are network-first and fall back to the cached index.html.
*/

const BUILD = '__BUILD_HASH__'
const PRECACHE = [] /*__PRECACHE__*/
const CACHE_PREFIX = 'paisa-'
const CACHE_NAME = `${CACHE_PREFIX}shell-${BUILD}`

async function precache() {
  const cache = await caches.open(CACHE_NAME)
  await cache.addAll(PRECACHE)
}

self.addEventListener('install', (event) => {
  event.waitUntil(precache())
  self.skipWaiting()
})

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k.startsWith(CACHE_PREFIX) && k !== CACHE_NAME).map((k) => caches.delete(k))),
      )
      .then(() => self.clients.claim()),
  )
})

// The page asks for a rebuild of the (public) shell after logout cleared the caches.
self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'PRECACHE') event.waitUntil(precache())
})

self.addEventListener('fetch', (event) => {
  const { request } = event
  if (request.method !== 'GET') return
  const url = new URL(request.url)
  if (url.origin !== self.location.origin) return
  // API: network-only, no interception, nothing cached.
  if (url.pathname.startsWith('/api/')) return

  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(async () => (await caches.match('/index.html', { cacheName: CACHE_NAME })) || Response.error()),
    )
    return
  }

  // Static assets: cache-first from the precache. Misses go to the network
  // and are NOT stored (only the build-time list is ever cached).
  event.respondWith(
    caches.match(request, { cacheName: CACHE_NAME }).then((cached) => cached || fetch(request)),
  )
})
