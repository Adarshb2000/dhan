// Cache Storage hygiene. The service worker only ever caches the public app
// shell (never API responses), but logout still clears every cache the app
// created, then asks the worker to rebuild the shell so offline start keeps
// working for the next sign-in.
const CACHE_PREFIX = 'paisa-'

export async function clearAppCaches() {
  try {
    if (typeof caches === 'undefined') return
    const keys = await caches.keys()
    await Promise.all(keys.filter((k) => k.startsWith(CACHE_PREFIX)).map((k) => caches.delete(k)))
    const reg = await navigator.serviceWorker?.getRegistration()
    reg?.active?.postMessage({ type: 'PRECACHE' })
  } catch {
    // best-effort
  }
}

export function isIos() {
  const ua = navigator.userAgent || ''
  const iPadOs = navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1
  return /iPad|iPhone|iPod/.test(ua) || iPadOs
}

export function isStandalone() {
  return window.matchMedia?.('(display-mode: standalone)').matches || window.navigator.standalone === true
}

export function prefersReducedMotion() {
  return window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
}
