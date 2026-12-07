import api from './client.js'

export async function listSecrets() {
  const { data } = await api.get('/secrets')
  return data
}

export async function addSecret({ kind, label, value }) {
  const { data } = await api.post('/secrets', { kind, label, value })
  return data
}

export async function deleteSecret(id) {
  await api.delete(`/secrets/${id}`)
}
