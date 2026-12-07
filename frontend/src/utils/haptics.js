// Thin navigator.vibrate wrapper. Feature-detected; silent no-op where
// unsupported (iOS Safari). Fire only on swipe-action commit and settle.
export function haptic(pattern = 12) {
  try {
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      navigator.vibrate(pattern)
    }
  } catch {
    // ignore: haptics are best-effort
  }
}
