// Keeps the unwrapped, non-extractable mail key in IndexedDB so it survives reloads.
// The browser stores the CryptoKey object itself; its bytes can never be read back out.
// The password is never stored. Logging out deletes the whole database.
import { b64decode, unwrapPrivateKey } from './mailCrypto.js'

const DB_NAME = 'paisa-keys'
const STORE = 'keys'

let pending = Promise.resolve()
// The unlocked keys of this tab, so a browser that refuses IndexedDB (private windows, strict privacy
// settings) does not ask for the password again on every Inbox page. Gone on reload or logout.
const memory = new Map()
// Bumped on logout. A background unwrap that started earlier must not write a key after the logout.
let generation = 0

function openDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1)
    req.onupgradeneeded = () => req.result.createObjectStore(STORE)
    req.onsuccess = () => resolve(req.result)
    req.onerror = () => reject(req.error)
  })
}

function request(mode, run) {
  return openDb().then(
    (db) =>
      new Promise((resolve, reject) => {
        const tx = db.transaction(STORE, mode)
        const req = run(tx.objectStore(STORE))
        tx.oncomplete = () => {
          db.close()
          resolve(req?.result)
        }
        tx.onerror = () => {
          db.close()
          reject(tx.error)
        }
      }),
  )
}

const slot = (userId, keyId) => `${userId}:${keyId}`

// Returns { key, publicKey } (CryptoKey and 32 raw public key bytes) or null.
export async function loadMailKey(userId, keyId) {
  const held = memory.get(slot(userId, keyId))
  if (held) return held
  try {
    const found = await request('readonly', (s) => s.get(slot(userId, keyId)))
    return found ? { key: found.key, publicKey: found.publicKey } : null
  } catch {
    return null
  }
}

function dropDatabase() {
  return new Promise((resolve) => {
    try {
      const req = indexedDB.deleteDatabase(DB_NAME)
      req.onsuccess = req.onerror = req.onblocked = () => resolve()
    } catch {
      resolve()
    }
  })
}

// Unwraps the bundle (as the API returns it, with public_key) and stores the result.
// Throws WrongKeyPassword for a wrong password. If IndexedDB is unavailable the key is still returned,
// so the caller can keep it in memory for the session.
export async function unwrapAndStore(userId, bundle, password, gen = generation) {
  const key = await unwrapPrivateKey(bundle, password)
  return keep(userId, bundle.key_id, key, b64decode(bundle.public_key), gen)
}

// Stores a key that was already opened (a passkey's wrap) in memory and IndexedDB.
async function keep(userId, keyId, key, publicKey, gen) {
  if (gen === generation) {
    memory.set(slot(userId, keyId), { key, publicKey })
    try {
      await request('readwrite', (s) => s.put({ key, publicKey }, slot(userId, keyId)))
    } catch {
      // keep the key in memory only
    }
    // Logged out while this was running: remove what was just written.
    if (gen !== generation) {
      memory.clear()
      await dropDatabase()
    }
  }
  return { key, publicKey }
}

// Passkey sign-in: `open()` resolves to the non-extractable key from the passkey's wrap. Like storeMailKeyInBackground,
// never throws and never blocks; a failure leaves the Inbox to ask for the password.
export function storePasskeyKeyInBackground(userId, keyId, publicKeyB64, open) {
  if (!keyId || !publicKeyB64) return
  const gen = generation
  pending = pending
    .then(async () => {
      if (gen !== generation) return
      await keep(userId, keyId, await open(), b64decode(publicKeyB64), gen)
    })
    .catch(() => {})
}

// Login hook. Never throws and never blocks the caller; failures leave the Inbox to ask for the password.
// With `onlyIfNeeded` (after a password change) a stored key for the same key_id is kept.
export function storeMailKeyInBackground(userId, bundle, password, { onlyIfNeeded = false } = {}) {
  if (!bundle || !bundle.public_key || !password) return
  const gen = generation
  pending = pending
    .then(async () => {
      if (gen !== generation) return
      if (onlyIfNeeded && (await loadMailKey(userId, bundle.key_id))) return
      await unwrapAndStore(userId, bundle, password, gen)
    })
    .catch(() => {})
}

// Resolves once any background unwrap has finished, so the Inbox does not ask for a password too early.
export function mailKeySettled() {
  return pending
}

export async function deleteMailKeys() {
  generation += 1
  pending = Promise.resolve()
  memory.clear()
  await dropDatabase()
}
