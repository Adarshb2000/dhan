import api from './client.js'

export async function listAccounts({ includeInactive = false } = {}) {
  const { data } = await api.get('/accounts', { params: { include_inactive: includeInactive } })
  return data
}

export async function getAccount(accountId) {
  const { data } = await api.get(`/accounts/${accountId}`)
  return data
}

export async function createAccount(payload) {
  const { data } = await api.post('/accounts', payload)
  return data
}

export async function updateAccount(accountId, payload) {
  const { data } = await api.put(`/accounts/${accountId}`, payload)
  return data
}

export async function deleteAccount(accountId) {
  await api.delete(`/accounts/${accountId}`)
}
