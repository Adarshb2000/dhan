import api from './client.js'

export async function listLockedDocuments() {
  const { data } = await api.get('/documents/locked')
  return data
}

export async function unlockDocument(kind, id, { password, remember }) {
  const { data } = await api.post(`/documents/locked/${kind}/${id}/unlock`, { password, remember })
  return data
}

export async function discardDocument(kind, id) {
  const { data } = await api.post(`/documents/locked/${kind}/${id}/discard`)
  return data
}
