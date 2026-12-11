import api from './client.js'

export async function listTrustedSenders({ signal } = {}) {
  const { data } = await api.get('/trusted-senders', { signal })
  return data
}

export async function stopTrusting(id) {
  const { data } = await api.post(`/trusted-senders/${id}/stop`)
  return data
}
