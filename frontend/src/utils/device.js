// A random id this browser keeps, sent with every sign-in so the server can tell a new device from a known one
// (for the "new sign-in" email). It is not secret and identifies nothing about the person.
const KEY = 'paisa-device'

export function deviceId() {
  try {
    let id = localStorage.getItem(KEY)
    if (!id) {
      const bytes = crypto.getRandomValues(new Uint8Array(16))
      id = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
      localStorage.setItem(KEY, id)
    }
    return id
  } catch {
    return null
  }
}
