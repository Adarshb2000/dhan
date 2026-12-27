// WebAuthn in the browser, with no library: the native navigator.credentials API and base64url helpers.
// The PRF output (a secret) stays inside this tab: it is returned to the caller, never sent to the server, and the
// credential JSON that IS sent has empty clientExtensionResults.
import { setPasskeyWrap } from '../api/passkeys.js'
import { b64decode, PASSKEY_PRF_INPUT, passkeyKek, wrapForPasskey } from './mailCrypto.js'

export function passkeysSupported() {
  return Boolean(globalThis.PublicKeyCredential && navigator.credentials?.create && navigator.credentials?.get)
}

export async function conditionalSupported() {
  try {
    return Boolean(await globalThis.PublicKeyCredential?.isConditionalMediationAvailable?.())
  } catch {
    return false
  }
}

export function toB64url(buf) {
  const bytes = buf instanceof ArrayBuffer ? new Uint8Array(buf) : new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength)
  let bin = ''
  for (const b of bytes) bin += String.fromCharCode(b)
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export function fromB64url(text) {
  const padded = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4)
  return b64decode(padded)
}

function descriptor(d) {
  return { ...d, id: fromB64url(d.id) }
}

function prfOutput(credential) {
  const first = credential.getClientExtensionResults?.().prf?.results?.first
  return first ? new Uint8Array(first) : null
}

// Makes the passkey. Returns { credential (JSON for the server), prf (32 bytes or null) }. When the authenticator
// supports PRF but gave no output at creation, one extra touch (an assertion) fetches it.
export async function createPasskey(options) {
  const publicKey = {
    ...options,
    challenge: fromB64url(options.challenge),
    user: { ...options.user, id: fromB64url(options.user.id) },
    excludeCredentials: (options.excludeCredentials || []).map(descriptor),
    extensions: { prf: { eval: { first: PASSKEY_PRF_INPUT } } },
  }
  const cred = await navigator.credentials.create({ publicKey })
  const ext = cred.getClientExtensionResults?.().prf
  let prf = prfOutput(cred)
  if (!prf && ext?.enabled) {
    try {
      const got = await navigator.credentials.get({
        publicKey: {
          challenge: crypto.getRandomValues(new Uint8Array(32)),
          rpId: options.rp.id,
          allowCredentials: [{ type: 'public-key', id: cred.rawId }],
          userVerification: 'required',
          extensions: { prf: { eval: { first: PASSKEY_PRF_INPUT } } },
        },
      })
      prf = prfOutput(got)
    } catch {
      prf = null // the user declined: the passkey is made, for sign-in only
    }
  }
  return {
    prf,
    credential: {
      id: cred.id,
      rawId: toB64url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || undefined,
      response: {
        clientDataJSON: toB64url(cred.response.clientDataJSON),
        attestationObject: toB64url(cred.response.attestationObject),
        transports: cred.response.getTransports?.() || [],
      },
      clientExtensionResults: {},
    },
  }
}

// Asks for a sign-in (the options come from the server). `mediation: 'conditional'` waits behind the username field's
// autofill. Returns { credential (JSON for the server), prf (32 bytes or null) }.
export async function getPasskey(options, { signal, mediation } = {}) {
  const cred = await navigator.credentials.get({
    signal,
    ...(mediation ? { mediation } : {}),
    publicKey: {
      ...options,
      challenge: fromB64url(options.challenge),
      allowCredentials: (options.allowCredentials || []).map(descriptor),
      extensions: { prf: { eval: { first: PASSKEY_PRF_INPUT } } },
    },
  })
  return {
    prf: prfOutput(cred),
    credential: {
      id: cred.id,
      rawId: toB64url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || undefined,
      response: {
        clientDataJSON: toB64url(cred.response.clientDataJSON),
        authenticatorData: toB64url(cred.response.authenticatorData),
        signature: toB64url(cred.response.signature),
        userHandle: cred.response.userHandle ? toB64url(cred.response.userHandle) : undefined,
      },
      clientExtensionResults: {},
    },
  }
}

// The key made from the PRF output of the passkey this tab signed in with, kept in memory only (a CryptoKey that cannot
// be read out). It lets the Inbox's first password unlock also wrap the mail key for the passkey. Gone on reload or logout.
let held = null

export function holdPasskeyKek(passkeyId, prf, prfSalt) {
  held = { passkeyId, kek: passkeyKek(prf, prfSalt) }
  held.kek.catch(() => {})
}

export function forgetPasskeyKek() {
  held = null
}

// After a password unlock of the Inbox: wrap the mail key for the passkey this tab signed in with. Never throws.
export async function rewrapHeldPasskey(bundle, password) {
  const mine = held
  if (!mine) return
  try {
    const wrapped = await wrapForPasskey(await mine.kek, bundle, password)
    await setPasskeyWrap(mine.passkeyId, bundle.key_id, wrapped)
    if (held === mine) held = null
  } catch {
    // the passkey stays sign-in only; the next password unlock tries again
  }
}
