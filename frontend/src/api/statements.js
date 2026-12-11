import api from './client.js'

// Multipart upload: the browser sets the boundary, so no explicit Content-Type.
export async function uploadStatement({ accountId, file, onProgress }) {
  const form = new FormData()
  form.append('account_id', accountId)
  form.append('file', file, file.name)
  const { data } = await api.post('/statements/imports', form, {
    timeout: 120000,
    onUploadProgress: (e) => {
      if (onProgress && e.total) onProgress(Math.round((e.loaded / e.total) * 100))
    },
  })
  return data
}

export async function listStatementImports() {
  const { data } = await api.get('/statements/imports')
  return data
}

export async function getStatementImport(id) {
  const { data } = await api.get(`/statements/imports/${id}`)
  return data
}

export async function saveMapping(id, mapping) {
  const { data } = await api.put(`/statements/imports/${id}/mapping`, mapping)
  return data
}

export async function applyStatement(id) {
  const { data } = await api.post(`/statements/imports/${id}/apply`, null, { timeout: 120000 })
  return data
}

export async function discardStatement(id) {
  const { data } = await api.post(`/statements/imports/${id}/discard`)
  return data
}

export async function approveAllStatement(id) {
  const { data } = await api.post(`/statements/imports/${id}/approve-all`, null, { timeout: 120000 })
  return data
}

// ---- Several statements at once (Phase 22). One request for the whole upload, so one progress figure; no timeout
// because 24 files of 10 MB can take a while on a phone connection.
export async function uploadStatementBatch({ accountId, files, onProgress }) {
  const form = new FormData()
  form.append('account_id', accountId)
  files.forEach((file) => form.append('files', file, file.name))
  const { data } = await api.post('/statements/batches', form, {
    timeout: 0,
    onUploadProgress: (e) => {
      if (onProgress && e.total) onProgress(Math.round((e.loaded / e.total) * 100))
    },
  })
  return data
}

export async function getStatementBatch(batchId) {
  const { data } = await api.get(`/statements/batches/${batchId}`)
  return data
}

// group: { signature } or { importId } of any file of the group.
export async function saveBatchMapping(batchId, group, mapping) {
  const body = group.signature ? { signature: group.signature, mapping } : { import_id: group.importId, mapping }
  const { data } = await api.put(`/statements/batches/${batchId}/mapping`, body, { timeout: 120000 })
  return data
}

export async function unlockStatementBatch(batchId, password, remember) {
  const { data } = await api.post(`/statements/batches/${batchId}/unlock`, { password, remember }, { timeout: 120000 })
  return data
}

export async function discardBatchFile(batchId, importId) {
  const { data } = await api.post(`/statements/batches/${batchId}/discard-file/${importId}`)
  return data
}

export async function applyStatementBatch(batchId) {
  const { data } = await api.post(`/statements/batches/${batchId}/apply`, null, { timeout: 600000 })
  return data
}

export async function approveAllStatementBatch(batchId) {
  const { data } = await api.post(`/statements/batches/${batchId}/approve-all`, null, { timeout: 120000 })
  return data
}
