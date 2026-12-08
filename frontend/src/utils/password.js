const ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'

// Random temporary password (no look-alike characters) for the admin to hand to a user.
export function generatePassword(length = 16) {
  const limit = 256 - (256 % ALPHABET.length) // reject values that would bias the pick
  const out = []
  while (out.length < length) {
    const bytes = crypto.getRandomValues(new Uint8Array(length))
    for (const b of bytes) {
      if (b < limit && out.length < length) out.push(ALPHABET[b % ALPHABET.length])
    }
  }
  return out.join('')
}
