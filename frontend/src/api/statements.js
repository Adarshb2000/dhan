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
