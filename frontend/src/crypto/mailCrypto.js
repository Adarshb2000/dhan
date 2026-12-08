// Mail encryption, format v1 (see backend/app/mail/crypto.py, the reference implementation).
//
// Plain ES module with no React: it runs in browsers and in Node 22 (globalThis.crypto).
// The password and the unwrapped key bytes are never stored or logged. The imported private
// key is non-extractable, so it can be kept in IndexedDB but never read back out.

const enc = new TextEncoder()

const KEY_AAD_PREFIX = 'paisa-key-v1|'
const MAIL_INFO = 'paisa-mail-v1'
const NONCE_LEN = 12
const EPH_LEN = 32
const TAG_LEN = 16
const SEAL_VERSION = 0x01

export class WrongKeyPassword extends Error {
  constructor() {
    super('Wrong password for the mail key')
    this.name = 'WrongKeyPassword'
  }
}

export class UnsupportedBrowser extends Error {
  constructor() {
    super('This browser cannot open sealed mail')
    this.name = 'UnsupportedBrowser'
  }
}

export class SealedMailError extends Error {
  constructor() {
    super('Cannot open this sealed message')
    this.name = 'SealedMailError'
  }
}

function subtle() {
  return globalThis.crypto.subtle
}

let supportCheck = null

// True when WebCrypto can do X25519 (recent browsers). Checked once.
export function mailCryptoSupported() {
  // Browsers expose crypto.subtle only on secure origins (HTTPS or localhost); a plain-HTTP LAN
  // address has none, so report "unsupported" instead of throwing.
  if (!globalThis.crypto?.subtle) return Promise.resolve(false)
  supportCheck ??= subtle()
    .generateKey({ name: 'X25519' }, false, ['deriveBits'])
    .then(() => true, () => false)
  return supportCheck
}

export function b64decode(text) {
  const bin = atob(text)
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i)
  return out
}

export function b64encode(bytes) {
  let bin = ''
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(bin)
}

function uuidBytes(id) {
  const hex = String(id).replace(/-/g, '')
  if (!/^[0-9a-fA-F]{32}$/.test(hex)) throw new Error('Invalid UUID')
  const out = new Uint8Array(16)
  for (let i = 0; i < 16; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16)
  return out
}

function concat(...parts) {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0))
  let at = 0
  for (const p of parts) {
    out.set(p, at)
    at += p.length
  }
  return out
}

// bundle: { key_id, wrapped, salt, iterations } with base64 strings, as the API returns it.
// Returns a non-extractable X25519 CryptoKey (usage deriveBits). A wrong password throws WrongKeyPassword.
export async function unwrapPrivateKey(bundle, password) {
  if (!(await mailCryptoSupported())) throw new UnsupportedBrowser()
  const wrapped = b64decode(bundle.wrapped)
  if (wrapped.length <= NONCE_LEN) throw new WrongKeyPassword()
  const base = await subtle().importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveKey'])
  const kek = await subtle().deriveKey(
    { name: 'PBKDF2', hash: 'SHA-256', salt: b64decode(bundle.salt), iterations: bundle.iterations },
    base,
    { name: 'AES-GCM', length: 256 },
    false,
    ['decrypt'],
  )
  let pkcs8
  try {
    pkcs8 = await subtle().decrypt(
      {
        name: 'AES-GCM',
        iv: wrapped.subarray(0, NONCE_LEN),
        additionalData: concat(enc.encode(KEY_AAD_PREFIX), uuidBytes(bundle.key_id)),
      },
      kek,
      wrapped.subarray(NONCE_LEN),
    )
  } catch {
    throw new WrongKeyPassword()
  }
  try {
    return await subtle().importKey('pkcs8', pkcs8, { name: 'X25519' }, false, ['deriveBits'])
  } catch {
    throw new WrongKeyPassword()
  }
}

// privateKey: CryptoKey from unwrapPrivateKey. publicKeyRaw: the user's 32 raw public key bytes
// (needed for the HKDF salt). partName: 'meta' or 'raw'. sealed: Uint8Array. Returns plaintext bytes.
export async function openSealed(privateKey, publicKeyRaw, messageId, partName, sealed) {
  if (sealed.length < 1 + EPH_LEN + NONCE_LEN + TAG_LEN || sealed[0] !== SEAL_VERSION) throw new SealedMailError()
  const ephPub = sealed.subarray(1, 1 + EPH_LEN)
  const nonce = sealed.subarray(1 + EPH_LEN, 1 + EPH_LEN + NONCE_LEN)
  const ciphertext = sealed.subarray(1 + EPH_LEN + NONCE_LEN)
  try {
    const peer = await subtle().importKey('raw', ephPub, { name: 'X25519' }, true, [])
    const shared = await subtle().deriveBits({ name: 'X25519', public: peer }, privateKey, 256)
    const hkdfKey = await subtle().importKey('raw', shared, 'HKDF', false, ['deriveKey'])
    const aesKey = await subtle().deriveKey(
      { name: 'HKDF', hash: 'SHA-256', salt: concat(ephPub, publicKeyRaw), info: enc.encode(MAIL_INFO) },
      hkdfKey,
      { name: 'AES-GCM', length: 256 },
      false,
      ['decrypt'],
    )
    const aad = concat(enc.encode(`${MAIL_INFO}|`), uuidBytes(messageId), enc.encode(`|${partName}`))
    return new Uint8Array(await subtle().decrypt({ name: 'AES-GCM', iv: nonce, additionalData: aad }, aesKey, ciphertext))
  } catch {
    throw new SealedMailError()
  }
}

export async function gunzip(bytes) {
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))
  return new Uint8Array(await new Response(stream).arrayBuffer())
}
