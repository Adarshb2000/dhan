import api from './client.js'

export async function getMailAddress() {
  const { data } = await api.get('/mail/address')
  return data
}

// Read only: address is null when none exists yet (GET /mail/address would create one).
export async function getCurrentMailAddress() {
  const { data } = await api.get('/mail/address/current')
  return data
}

export async function rotateMailAddress() {
  const { data } = await api.post('/mail/address/rotate')
  return data
}

// The wrapped key bundle (with public_key) or null when the user has none yet.
export async function getMailKey() {
  const { data } = await api.get('/mail/key')
  return data
}

export async function listMailMessages(cursor) {
  const params = { limit: 30 }
  if (cursor) {
    params.before = cursor.before
    params.before_id = cursor.before_id
  }
  const { data } = await api.get('/mail/messages', { params })
  return data
}

// One message's list entry (outcome, summary, task_id, can_find_payment).
export async function getMailMessage(id) {
  const { data } = await api.get(`/mail/messages/${id}`)
  return data
}

// { raw_sealed, transport_tls }
export async function getMailRaw(id) {
  const { data } = await api.get(`/mail/messages/${id}/raw`)
  return data
}

export async function deleteMailMessage(id) {
  await api.delete(`/mail/messages/${id}`)
}

export async function deleteAllMail() {
  await api.delete('/mail/messages', { data: { confirm: 'delete all' } })
}

// Import old mail. The export is sent in chunks (a proxy in front of paisa limits one request to about 25 MB):
// declare the files, PUT each file in pieces, then complete. A piece that fails (network, 5xx) is tried again
// up to 3 times; a 409 says how many bytes the server really has, and the upload carries on from there.
export const CHUNK_BYTES = 8 * 1024 * 1024
const ATTEMPTS = 3

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// What one import may hold (max_bytes, max_messages, max_mbox_files, max_eml_files), from the server.
export async function getMailImportLimits() {
  const { data } = await api.get('/mail/imports/limits')
  return data
}

const lower = (f) => f.name.toLowerCase()
export const isMbox = (f) => lower(f) === 'mbox' || lower(f).endsWith('.mbox')
export const isZip = (f) => lower(f).endsWith('.zip')
export const isEml = (f) => lower(f).endsWith('.eml')

// 'mbox' | 'zip' | 'eml' when every file is of that kind, else null.
export function importKind(files) {
  if (files.length === 0) return null
  if (files.every(isMbox)) return 'mbox'
  if (files.every(isZip)) return 'zip'
  if (files.every(isEml)) return 'eml'
  return null
}

// From a picked folder tree (an Apple Mail export, or a folder of .eml files): every file named mbox or ending
// .mbox, else every .eml. Table of contents, Info.plist, dot files and anything else are left out.
export function filesFromFolder(files) {
  // An empty mailbox (Apple Mail writes one for a mailbox that only holds sub-mailboxes) has nothing to import.
  const usable = files.filter((f) => !lower(f).startsWith('.') && f.size > 0)
  const boxes = usable.filter(isMbox)
  return boxes.length > 0 ? boxes : usable.filter(isEml)
}

export async function startMailImport(files) {
  const { data } = await api.post('/mail/imports', {
    kind: importKind(files),
    files: files.map((f) => ({ size: f.size })),
    total_bytes: files.reduce((sum, f) => sum + f.size, 0),
  })
  return data
}

async function putChunk(id, n, offset, blob, signal, onSent) {
  let lastError
  for (let attempt = 0; attempt < ATTEMPTS; attempt++) {
    try {
      const { data } = await api.put(`/mail/imports/${id}/files/${n}`, blob, {
        params: { offset },
        headers: { 'Content-Type': 'application/octet-stream' },
        timeout: 120000,
        signal,
        onUploadProgress: (e) => onSent?.(Math.min(e.loaded, blob.size)),
      })
      return data.size
    } catch (err) {
      if (signal?.aborted) throw err
      const status = err.response?.status
      // The server already has more (or less) than we thought: carry on from what it has.
      if (status === 409 && typeof err.response?.data?.size === 'number') return { resumeAt: err.response.data.size }
      if (status && status < 500) throw err // a refusal, not a glitch
      lastError = err
      await sleep(500 * 2 ** attempt)
    }
  }
  throw lastError
}

// Sends every missing byte of `files` for import `id`. `have` is the bytes already stored per file (from
// startMailImport or GET /mail/imports). onProgress gets 0-100 over the total.
export async function sendMailImportFiles({ id, files, have, onProgress, signal }) {
  const total = files.reduce((sum, f) => sum + f.size, 0) || 1
  const stored = files.map((_, n) => have?.[n] || 0)
  const report = (extra = 0) => onProgress?.(Math.min(100, Math.round(((stored.reduce((a, b) => a + b, 0) + extra) / total) * 100)))
  report()
  for (let n = 0; n < files.length; n++) {
    while (stored[n] < files[n].size) {
      const blob = files[n].slice(stored[n], stored[n] + CHUNK_BYTES)
      const result = await putChunk(id, n, stored[n], blob, signal, (sent) => report(sent))
      if (typeof result === 'object') stored[n] = result.resumeAt
      else stored[n] = result
      report()
    }
  }
  const { data } = await api.post(`/mail/imports/${id}/complete`)
  return data
}

export async function listMailImports({ signal } = {}) {
  const { data } = await api.get('/mail/imports', { signal })
  return data
}

export async function cancelMailImport(id) {
  const { data } = await api.post(`/mail/imports/${id}/cancel`)
  return data
}
